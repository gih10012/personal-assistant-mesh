import hmac
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, urlsplit

from .allocations import Allocations
from .channel import Channel, ChannelLoopLifecycle, ILink
from .config import read_secret
from .ingress import Ingress, validate_config as validate_ingress_config, validate_peer as validate_ingress_peer
from .ingress_results import IngressResults
from .resources import Registry
from .routing import Routing
from .routing_context import RoutingContext
from .networking import Network, digest
from .remote_notifications import PROTOCOL as NOTIFY_PROTOCOL, RemoteNotifications
from .store import Conflict, Store


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


class API:
    def __init__(self, config):
        self.config = config
        self.activated_ledger_guard = None
        if 'activated_ledger_guard' in config:
            from .business_writer_http import ActivatedLedgerGuards
            self.peers = [(read_secret(peer['token_file']), peer) for peer in config['peers']]
            if len({secret for secret, _ in self.peers}) != len(self.peers):
                raise ValueError('ambiguous_activated_ledger_credential')
            self.activated_ledger_guard = ActivatedLedgerGuards(config)
            if 'activated_ledger_replica' in config:
                from .business_writer_replica import ActivatedReplica
                self.activated_ledger_replica = ActivatedReplica(config)
            return
        from .channel_authority import validate_config as validate_carrier_config, validate_peer as validate_carrier_peer
        carrier_config = validate_carrier_config(config['channel_carrier']) if 'channel_carrier' in config else None
        if carrier_config is not None and (not config.get('node_id') or not config.get('ilink_account')):
            raise ValueError('channel_carrier_requires_original_authority_account')
        ingress_config = validate_ingress_config(config['ingress']) if 'ingress' in config else None
        if ingress_config is not None and not config.get('node_id'):
            raise ValueError('ingress_requires_authority_identity')
        for peer in config['peers']:
            if peer.get('role') == 'native_maintenance':
                from .native_partial_continuation import maintainer
                maintainer(peer)
            if peer.get('role') == 'channel_carrier':
                if carrier_config is None:
                    raise ValueError('channel_carrier_not_configured')
                validate_carrier_peer(peer, carrier_config['owner_ref'], config['node_id'])
            if peer.get('role') == 'ingress':
                if ingress_config is None:
                    raise ValueError('ingress_not_configured')
                validate_ingress_peer(peer, ingress_config['owner_id'])
        self.peers = [(read_secret(peer['token_file']), peer) for peer in config['peers']]
        for index, (secret, peer) in enumerate(self.peers):
            for previous_secret, previous_peer in self.peers[:index]:
                if (('rescue' in config or 'rescue_file_exports' in peer or 'rescue_file_exports' in previous_peer)
                        and hmac.compare_digest(secret, previous_secret)):
                    raise ValueError('ambiguous_rescue_credential')
                if ('native_maintenance' in (peer.get('role'), previous_peer.get('role'))
                        and hmac.compare_digest(secret, previous_secret)):
                    raise ValueError('ambiguous_native_maintenance_credential')
                if ('channel_carrier' in (peer.get('role'), previous_peer.get('role'))
                        and hmac.compare_digest(secret, previous_secret)):
                    raise ValueError('ambiguous_channel_carrier_credential')
                if ('ingress' in (peer.get('role'), previous_peer.get('role'))
                        and hmac.compare_digest(secret, previous_secret)):
                    # Ambiguous role/source/subject mappings are never resolved
                    # by peer order. Reject before opening the business ledger.
                    raise ValueError('ambiguous_ingress_credential')
        from .business_writer_http import reject_unfenced_database
        reject_unfenced_database(config['database'])
        self.store = Store(config['database'],
                           notification_policy=config.get('notification_policy'),
                           node_id=config.get('node_id'))
        if any('model_recovery' in peer for _, peer in self.peers):
            from .quota_recovery import QuotaRecovery
            self.store._quota_recovery = QuotaRecovery(self.peers)
        self.rescue = None
        if 'rescue' in config:
            from .rescue_members import RescueMembers
            rescue = config['rescue']
            if (not isinstance(rescue, dict) or set(rescue) != {'mesh_id', 'owner_binding'}
                    or not config.get('node_id')):
                raise ValueError('invalid_rescue_config')
            from .rescue_local import installed_shell_path
            from .rescue_file_routes import installed_file_paths
            self.rescue = RescueMembers(
                self.store, authority_id=config['node_id'],
                shell_path=lambda row, cap: installed_shell_path(config, row, cap),
                file_paths=lambda row, cap: installed_file_paths(config, row, cap), **rescue)
        self.ingress = Ingress(self.store, config['node_id'], ingress_config) if ingress_config is not None else None
        self.ingress_results = IngressResults(self.store, config['node_id'], ingress_config) if ingress_config is not None else None
        self.session_nodes = None
        if config.get('session_nodes') is not None:
            self.install_session_nodes(config['session_nodes'])
        resource_config = config.get('resources', {})
        self.resources = Registry(self.store, owner_principal='operator',
                                  trusted_verifiers=resource_config.get('trusted_verifiers', ()))
        self.allocations = Allocations(self.store, self.resources)
        self.network = Network(self.store, config['node_id']) if config.get('node_id') else None
        if self.rescue is not None:
            from .rescue_runtime import RescueRuntime
            from .rescue_operations import RescueOperations
            self.rescue_calls = RescueOperations(self.network, self.rescue, config.get('rescue_routes', {}))
            self.rescue_runtime = RescueRuntime(self.rescue, config.get('rescue_observers', {}),
                                                config.get('rescue_enrollments', {}), self.rescue_calls.paths)
        federation = config.get('federation', {})
        if (not isinstance(federation, dict) or set(federation) - {'export_enabled', 'projection_enabled'}
                or any(type(value) is not bool for value in federation.values())):
            raise ValueError('invalid_federation_server_config')
        self.federation_source, self.federation_projection = None, None
        if federation.get('export_enabled'):
            if not self.network:
                raise ValueError('federation_requires_authority_identity')
            from .federation_source import FederationSource
            self.federation_source = FederationSource(self.resources, config['node_id'])
        if federation.get('projection_enabled'):
            from .federation_projection import Projection
            self.federation_projection = Projection(self.store)
        self.routing = Routing(self.store, config['node_id']) if self.network else None
        self.routing_context = (RoutingContext(self.store, config['node_id'], self.resources,
            self.allocations, self.federation_projection) if self.network else None)
        self.ilink = None
        account_binding = None
        if config.get('ilink_account') and self.store.notification_policy.get('mode', 'channel') == 'channel':
            # ILink initialization validates only the configured private file.
            # Keep this exact account snapshot for sending; a later disk edit
            # cannot retarget messages between readiness proof and channel use.
            self.ilink = ILink(config['ilink_account'])
            account_binding = digest([NOTIFY_PROTOCOL, self.ilink.base,
                                      self.ilink.account['ilink_user_id'], self.ilink.account['ilink_bot_id']])
        self.notifications = (RemoteNotifications(self.store, config['node_id'], route_id=account_binding)
                              if config.get('node_id') else None)
        self.channel_authority = None
        if carrier_config is not None:
            if self.ilink is None:
                raise ValueError('channel_carrier_requires_channel_notification_route')
            for _, peer in self.peers:
                if peer.get('role') == 'channel_carrier' and peer['channel']['account_binding'] != account_binding:
                    raise ValueError('channel_carrier_account_binding_changed')
            from .channel_authority import ChannelAuthority
            self.channel_authority = ChannelAuthority(self.store, carrier_config,
                config['node_id'], self.ilink, account_binding)
        if self.network:
            from .remote import Remote
            self.remote = Remote(self.store, self.network)
        if self.store.get('activate_after_ms') is None:
            self.store.set('activate_after_ms', int(time.time() * 1000))

    def install_session_nodes(self, config):
        """Owner-only installation over this API's original ingress and ledger."""
        from .session_node_authority import install
        return install(self, config)

    def principal(self, authorization):
        if not authorization.startswith('Bearer '):
            return None
        supplied = authorization[7:]
        return next((p for secret, p in self.peers if hmac.compare_digest(secret, supplied)), None)

    def dispatch(self, method, path, payload, peer):
        guard = getattr(self, 'activated_ledger_guard', None)
        if guard is not None:
            replica = getattr(self, 'activated_ledger_replica', None)
            if replica is not None and replica.handles(path, peer):
                return replica.dispatch(method, path, payload, peer)
            return guard.dispatch(method, path, payload, peer)
        role, node = peer.get('role'), peer.get('node')
        from .native_partial_continuation import dispatch as partial_dispatch
        partial = partial_dispatch(self, method, path, payload, peer)
        if partial is not NotImplemented:
            return partial
        worker = role == 'worker' and bool(node)
        parsed = urlsplit(path)
        query = parse_qs(parsed.query, keep_blank_values=True)
        if role == 'channel_carrier' or parsed.path.startswith('/channel-carrier/'):
            # Isolate before even global status/catalogue routes. A carrier's
            # node field never confers worker/operator/ingress privileges.
            if (role != 'channel_carrier' or self.channel_authority is None
                    or method != 'POST' or parsed.query or parsed.fragment
                    or not parsed.path.startswith('/channel-carrier/')):
                raise PermissionError('channel_carrier_route_not_authorized')
            binding = peer['channel']
            if (binding['account_binding'] != self.channel_authority.binding
                    or binding['owner_ref'] != self.channel_authority.owner_ref
                    or binding['canonical_authority'] != self.channel_authority.authority):
                raise PermissionError('channel_carrier_binding_changed')
            return self.channel_authority.dispatch(node, parsed.path[len('/channel-carrier/'):], payload)
        from .session_node_authority import dispatch as session_dispatch
        session_result = session_dispatch(self, method, path, payload, peer)
        if session_result is not NotImplemented:
            return session_result
        if role == 'ingress' or parsed.path.startswith('/v1/ingress/'):
            # Scoped entrypoints must not fall through to existing global
            # status/discovery/operator/worker routes, even with a node field.
            if role != 'ingress' or self.ingress is None:
                raise PermissionError('ingress_not_authorized')
            if method != 'POST' or query:
                raise PermissionError('ingress_route_not_authorized')
            if parsed.path == '/v1/ingress/tasks':
                return self.ingress.submit(peer, payload)
            if parsed.path == '/v1/ingress/task/status':
                return self.ingress.status(peer, payload)
            if parsed.path == '/v1/ingress/task/result':
                return self.ingress_results.read(peer, payload)
            raise PermissionError('ingress_route_not_authorized')
        if parsed.path == '/v1/ingress-result/publish':
            # Owner approval is an independent private route. A scoped ingress
            # cannot become its own publisher by supplying reviewed=true.
            if role != 'operator' or self.ingress_results is None or method != 'POST' or query:
                raise PermissionError('ingress_result_publish_not_authorized')
            return self.ingress_results.publish(peer, payload)
        if parsed.path == '/v1/task/continue':
            if role != 'operator' or method != 'POST' or query or parsed.fragment:
                raise PermissionError('task_continuation_not_authorized')
            return self.store.continue_task(payload)
        can_discover = role in ('operator', 'viewer') or bool(node)
        mesh_member = role in ('operator', 'viewer') or (role in ('worker', 'agent_peer') and bool(node))
        if parsed.path in ('/v1/routing/action', '/v1/routing/decisions'):
            return self.routing_dispatch(method, parsed.path, query, payload, peer)
        if parsed.path in ('/v1/mesh/notify', '/v1/mesh/notify/status'):
            return self.notification_dispatch(method, parsed.path, query, payload, peer)
        if self.network and parsed.path.startswith('/v1/mesh/'):
            return self.mesh_dispatch(method, parsed.path, query, payload, peer, mesh_member)
        if method == 'GET' and path == '/v1/status':
            result = self.store.status()
            result['channel_error'] = self.store.get('channel_error')
            return result
        if method == 'GET' and parsed.path == '/v1/projects' and role in ('operator', 'viewer'):
            from .observability import projects
            return projects(self.store, int(query.get('limit', ['50'])[0]), int(query.get('after', ['0'])[0]))
        if method == 'GET' and parsed.path == '/v1/resources' and can_discover:
            return self.resources.discover(query.get('kind', [None])[0], query.get('principal', [None])[0],
                                           self._query_flag(query, 'include_unavailable'),
                                           int(query.get('limit', ['100'])[0]))
        if method == 'GET' and parsed.path == '/v1/resource/graph' and can_discover:
            return self.resources.graph(self._query_flag(query, 'include_unavailable'),
                                        int(query.get('limit', ['200'])[0]))
        if method == 'GET' and parsed.path == '/v1/resource' and can_discover:
            if len(query.get('id', [])) != 1:
                raise ValueError('resource_id_required')
            include = self._query_flag(query, 'include_unavailable') if 'include_unavailable' in query else True
            return self.resources.describe(query['id'][0], include)
        if method == 'GET' and parsed.path == '/v1/capability-events' and can_discover:
            return self.capability_events(query)
        if method == 'POST' and path == '/v1/resource/action':
            return self.resource_action(payload, peer)
        if method == 'POST' and path == '/v1/allocation/action':
            return self.allocation_action(payload, peer)
        if method == 'POST' and path == '/v1/heartbeat' and worker:
            configured = peer.get('capabilities', [])
            offered = payload.get('capabilities', configured)
            if not isinstance(offered, list) or not set(offered) <= set(configured):
                raise ValueError('capability_not_authorized')
            reply = self.store.heartbeat(node, offered, peer.get('score', 0), payload.get('details'))
            recovery = getattr(self.store, '_quota_recovery', None)
            if recovery and node in recovery.settings:
                checks = recovery.heartbeat(self.store, node, offered)
                if checks:
                    reply['model_checks'] = checks
            return reply
        if method == 'POST' and path == '/v1/model/ready' and worker:
            recovery = getattr(self.store, '_quota_recovery', None)
            if not recovery or node not in recovery.settings or set(payload) != {'answers'}:
                raise PermissionError('model_recovery_worker_required')
            return recovery.ready(self.store, node, payload['answers'])
        if method == 'POST' and path == '/v1/claim' and worker:
            return {'task': self.store.claim(node)}
        if method == 'POST' and path == '/v1/recovery/claim' and worker and 'native.wechat.refresh' in peer.get('capabilities', []):
            return {'renewal': self.store.claim_renewal(node)}
        if method == 'POST' and path == '/v1/task/update' and worker:
            return self.store.update_task(payload['id'], node, payload['epoch'], payload.get('checkpoint'), payload.get('result'), payload.get('status'))
        if method == 'POST' and path == '/v1/tasks' and role == 'operator':
            if 'operation_id' in payload:
                raise ValueError('business_writer_activated_guard_required')
            return {'id': self.store.create_task(payload['input'], payload.get('required'), payload.get('parent_id'), payload.get('id'), payload.get('context'))}
        if method == 'POST' and path == '/v1/task/control' and role == 'operator':
            if 'operation_id' in payload:
                raise ValueError('business_writer_activated_guard_required')
            return self.store.control_task(payload['id'], payload['command'])
        if method == 'POST' and path == '/v1/agent/action' and worker:
            grants = peer.get('capabilities', [])
            if (payload.get('action') == 'notify'
                    and self.store.notification_policy.get('owner_relay')
                    and (not isinstance(grants, list) or 'owner.notify' not in grants)):
                raise PermissionError('owner_notification_not_authorized')
            return self.store.agent_action(payload['task_id'], node, payload['epoch'], payload['call_id'], payload['action'], payload.get('arguments', {}))
        if method == 'POST' and path == '/v1/session' and worker:
            return self.store.session_action(payload['task_id'], node, payload['epoch'], payload['action'], payload.get('payload', {}))
        if method == 'POST' and path == '/v1/interaction' and worker:
            return self.store.interaction(payload['task_id'], node, payload['epoch'], payload['id'], payload.get('kind'), payload.get('params'))
        if method == 'POST' and path == '/v1/interaction/resolve' and role == 'operator':
            return self.store.resolve_interaction(payload['id'], payload['answer'])
        if method == 'POST' and path == '/v1/task/steer' and role == 'operator':
            return self.store.steer(payload['id'], payload['text'], payload['request_id'])
        if method == 'POST' and path == '/v1/steering' and worker:
            return self.store.poll_steering(payload['task_id'], node, payload['epoch'], payload.get('id'), payload.get('state'))
        if method == 'POST' and path == '/v1/notify' and role == 'operator':
            return {'id': self.store.enqueue(payload['request_id'], payload['text'])}
        if method == 'POST' and path == '/v1/notify/media' and role == 'operator':
            return {'id': self.store.enqueue_media(payload['request_id'], payload['items'])}
        if method == 'POST' and path == '/v1/notify/status' and role == 'operator':
            return self.store.send_status(payload['request_id'])
        if method == 'POST' and path == '/v1/task/status' and role in ('operator', 'viewer'):
            if 'operation_id' in payload:
                raise ValueError('business_writer_activated_guard_required')
            return self.store.task_status(payload['id'])
        if method == 'POST' and path == '/v1/tasks/retry-waiting' and role == 'operator':
            return self.store.retry_waiting()
        if method == 'POST' and path == '/v1/inbox' and role == 'operator':
            return self.store.inbox(payload.get('after', 0), payload.get('limit', 20))
        if method == 'POST' and path == '/v1/budget/reserve' and role == 'operator':
            return self.store.budget_reserve(payload['id'], payload['amount'], self.config.get('budget', {}))
        raise PermissionError('route_not_authorized')

    def routing_dispatch(self, method, path, query, payload, peer):
        # Only this additional Mesh surface is fenced. Native Shell, networking
        # and tools do not pass through here. Authority is deployment-bound.
        if self.routing is None:
            raise PermissionError('routing_authority_unavailable')
        if path == '/v1/routing/decisions':
            if method != 'GET' or peer.get('role') not in ('operator', 'viewer'):
                raise PermissionError('routing_history_not_authorized')
            if (payload or set(query) - {'decision_id', 'task_id', 'limit'}
                    or any(len(values) != 1 for values in query.values())):
                raise ValueError('invalid_routing_history_query')
            return self.routing.owner_read(query.get('decision_id', [None])[0],
                query.get('task_id', [None])[0], int(query.get('limit', ['20'])[0]))
        if method != 'POST' or peer.get('role') != 'worker' or not peer.get('node'):
            raise PermissionError('routing_task_not_authorized')
        if (query or not isinstance(payload, dict) or set(payload) != {'task_id', 'epoch', 'action', 'arguments'}
                or not isinstance(payload['arguments'], dict)):
            raise ValueError('invalid_routing_request')
        methods = {'context': (self.routing_context.read, {'kind', 'issuer', 'include_unavailable', 'limit', 'observation_max_age_seconds'}),
                   'propose': (self.routing.propose, {'decision'}),
                   'inspect': (self.routing.inspect, {'decision_id'}),
                   'list': (self.routing.list, {'limit'}),
                   'link': (self.routing.link, {'decision_id', 'kind', 'reference_id'})}
        action = payload['action']
        if not isinstance(action, str) or action not in methods:
            raise ValueError('unknown_routing_action')
        function, fields = methods[action]
        args = payload['arguments']
        required = {'propose': {'decision'}, 'inspect': {'decision_id'},
                    'link': {'decision_id', 'kind', 'reference_id'}}.get(action, set())
        if set(args) - fields or not required <= set(args):
            raise ValueError('invalid_routing_arguments')
        return function(payload['task_id'], peer['node'], payload['epoch'], **args)

    def notification_dispatch(self, method, path, query, payload, peer):
        # Deployment credentials bind both source identity and this one finite
        # permission. Operators/viewers cannot supply a node to elevate roles.
        grants = peer.get('capabilities', [])
        if (method != 'POST' or query or peer.get('role') not in ('worker', 'agent_peer')
                or not peer.get('node') or not isinstance(grants, list)
                or 'owner.notify' not in grants):
            raise PermissionError('owner_notification_not_authorized')
        # A private/no-channel node must reject even a query before touching its
        # receipt ledger. It cannot become a second iLink receiver by accident.
        if (not self.notifications or self.ilink is None
                or self.store.notification_policy.get('mode', 'channel') != 'channel'):
            raise PermissionError('owner_notification_channel_unavailable')
        if path == '/v1/mesh/notify':
            return self.notifications.receive(peer['node'], payload)
        return self.notifications.status(peer['node'], payload)

    def mesh_dispatch(self, method, path, query, payload, peer, member):
        role, node = peer.get('role'), peer.get('node')
        grants = peer.get('capabilities', [])
        if path == '/v1/mesh/rescue':
            if self.rescue is None or method != 'POST' or query:
                raise PermissionError('rescue_not_enabled')
            if (not isinstance(payload, dict) or set(payload) not in
                    ({'action', 'arguments'}, {'action', 'arguments', 'task_id', 'epoch'})):
                raise ValueError('invalid_rescue_command')
            from .rescue_operations import ACTIONS
            if payload['action'] in ('discover', 'enroll', 'registration', 'prepare', 'join', 'overview'):
                return self.rescue_runtime.dispatch(peer=peer, **payload)
            if isinstance(payload['action'], str) and payload['action'] in ACTIONS:
                return self.rescue_calls.dispatch(peer=peer, **payload)
            return self.rescue.dispatch(peer=peer, **payload)
        if path == '/v1/mesh/rescue-file':
            if method != 'POST' or query or role != 'agent_peer' or not peer.get('rescue_file_exports'):
                raise PermissionError('rescue_file_original_route_required')
            from .rescue_file_rpc import file_read_rpc
            return file_read_rpc(self.network, payload, peer)
        if path == '/v1/mesh/device-query':
            if method != 'POST' or query:
                raise PermissionError('device_query_original_route_required')
            from .device_query import device_query_rpc
            return device_query_rpc(self.network, payload, peer)
        if method == 'GET' and member and path == '/v1/mesh/hello':
            return self.network.hello()
        if method == 'GET' and member and path == '/v1/mesh/links':
            return self.network.links()
        if path == '/v1/mesh/capability-export':
            permitted = (role in ('operator', 'viewer') or
                         (role in ('worker', 'agent_peer') and node and
                          isinstance(grants, list) and 'capability.catalog' in grants))
            if method != 'GET' or not permitted or self.federation_source is None:
                raise PermissionError('capability_export_not_authorized')
            if payload or set(query) - {'after', 'limit'} or any(len(v) != 1 for v in query.values()):
                raise ValueError('invalid_capability_export_query')
            return self.federation_source.export(int(query.get('after', ['0'])[0]),
                                                  int(query.get('limit', ['100'])[0]))
        if path == '/v1/mesh/capability-projection':
            if method != 'GET' or not member or self.federation_projection is None:
                raise PermissionError('capability_projection_not_authorized')
            if (payload or set(query) - {'issuer', 'kind', 'include_unavailable', 'limit'}
                    or any(len(v) != 1 for v in query.values())):
                raise ValueError('invalid_capability_projection_query')
            return self.federation_projection.discover(query.get('issuer', [None])[0],
                query.get('kind', [None])[0], self._query_flag(query, 'include_unavailable'),
                int(query.get('limit', ['100'])[0]))
        if method == 'GET' and role in ('worker', 'agent_peer') and node and path == '/v1/mesh/task':
            if len(query.get('id', [])) != 1:
                raise ValueError('message_id_required')
            return self.network.task_for_sender(node, query['id'][0])
        if method == 'POST' and role in ('worker', 'agent_peer') and node and path == '/v1/mesh/send' and 'a2a.delegate' in grants:
            if set(payload) != {'message'}:
                raise ValueError('invalid_agent_message_request')
            return self.network.receive(node, payload['message'])
        if method == 'POST' and role in ('worker', 'agent_peer') and node and path == '/v1/mesh/report' and 'a2a.report' in grants:
            if set(payload) != {'id', 'body'}:
                raise ValueError('invalid_agent_report_request')
            return self.network.report(node, payload['id'], payload['body'])
        if method == 'POST' and role == 'worker' and node and path == '/v1/mesh/delegate' and 'a2a.send' in grants:
            if set(payload) != {'task_id', 'epoch', 'call_id', 'peer', 'arguments'}:
                raise ValueError('invalid_remote_delegate_request')
            known = self.config.get('network_peers', {})
            if payload['peer'] not in known or not known[payload['peer']].get('send_allowed'):
                raise PermissionError('peer_delegation_not_authorized')
            return self.remote.delegate(payload['task_id'], node, payload['epoch'], payload['call_id'], payload['peer'], payload['arguments'])
        if method == 'POST' and role == 'operator' and path == '/v1/mesh/local':
            if set(payload) != {'message'}:
                raise ValueError('invalid_agent_message_request')
            return self.network.receive('operator', payload['message'])
        if method == 'POST' and path == '/v1/mesh/queue' and role == 'operator':
            if set(payload) != {'peer', 'message'}:
                raise ValueError('invalid_agent_message_request')
            known = self.config.get('network_peers', {})
            if payload['peer'] not in known or not known[payload['peer']].get('send_allowed'):
                raise PermissionError('peer_delegation_not_authorized')
            return self.network.enqueue(payload['peer'], payload['message'])
        raise PermissionError('route_not_authorized')

    @staticmethod
    def _query_flag(query, key):
        value = query.get(key, ['0'])[0]
        if value not in ('0', '1', 'false', 'true'):
            raise ValueError('invalid_query_flag')
        return value in ('1', 'true')

    def capability_events(self, query):
        limit = int(query.get('limit', ['100'])[0])
        if not 1 <= limit <= 1000:
            raise ValueError('invalid_limit')
        principal = query.get('principal', [None])[0]
        # Recent by default. Explicit after=0 asks for oldest-first backfill.
        with self.store.transaction() as db:
            where, values = (' WHERE actor=?', [principal]) if principal is not None else ('', [])
            maximum = db.execute('SELECT COALESCE(MAX(sequence),0) FROM capability_audit' + where, values).fetchone()[0]
            latest = db.execute('SELECT sequence FROM capability_audit' + where + ' ORDER BY sequence DESC LIMIT ?',
                                values + [limit]).fetchall()
        recent = 'after' not in query
        after = (latest[-1]['sequence'] - 1 if latest else 0) if recent else int(query['after'][0])
        result = self.resources.audit(after, limit, principal)
        result['page'] = {'mode': 'recent' if recent else 'after', 'after': after,
                          'limit': limit, 'next_cursor': result['next'],
                          'has_more': result['next'] < maximum}
        return result

    def resource_action(self, payload, peer):
        """A finite HTTP API, never the native model's tool/command allowlist.

        Identity and verifier authority come from authentication/deployment, not
        prompts, metadata, or JSON arguments. Viewer credentials remain read-only.
        """
        if not isinstance(payload, dict):
            raise ValueError('invalid_resource_request')
        if any(key in payload for key in ('actor', 'principal', 'owner', 'node', 'role', 'trusted_verifiers')):
            raise PermissionError('resource_identity_is_peer_bound')
        if set(payload) - {'action', 'arguments'}:
            raise ValueError('invalid_resource_request')
        role, node = peer.get('role'), peer.get('node')
        if role == 'operator':
            actor = 'operator'
        elif role == 'worker' and node:
            actor = 'node:' + node
        else:
            raise PermissionError('route_not_authorized')
        action, arguments = payload.get('action'), payload.get('arguments', {})
        if not isinstance(action, str) or not isinstance(arguments, dict):
            raise ValueError('invalid_resource_request')
        if any(key in arguments for key in ('actor', 'owner', 'role', 'node', 'trusted_verifiers')):
            raise PermissionError('resource_identity_is_peer_bound')
        reads = {'discover', 'describe', 'graph', 'audit'}
        provider = {'advertise', 'renew', 'observe', 'link', 'revoke', 'request_grant', 'authorize'}
        approvals = {'grant', 'revoke_grant'}
        if action not in reads | provider | approvals:
            raise ValueError('resource_action_not_implemented')
        if action in approvals and role != 'operator':
            raise PermissionError('owner_approval_required')
        arguments = dict(arguments)
        # Read principal is a search filter, not impersonation. A write cannot
        # select a provider or grantee other than its authenticated actor.
        if 'principal' in arguments and action not in reads:
            if arguments.pop('principal') != actor:
                raise PermissionError('resource_identity_is_peer_bound')
        method = getattr(self.resources, action)
        if action in reads:
            return method(**arguments)
        return method(actor, **arguments)

    def allocation_action(self, payload, peer):
        """Authenticated managed-capacity journal, not a native-tool gate.

        Reserving or accepting a dispatch neither starts a provider process nor
        proves execution. Providers must connect the journal to their own actual
        effect ledger. Identity is fixed by the authenticated peer, including
        when recording unknown outcomes or settlement after a task lease loss.
        """
        identity_fields = {'actor', 'principal', 'owner', 'node', 'role',
                           'provider', 'trusted_verifiers'}
        if not isinstance(payload, dict):
            raise ValueError('invalid_allocation_request')
        if identity_fields & set(payload):
            raise PermissionError('allocation_identity_is_peer_bound')
        if set(payload) - {'action', 'arguments'}:
            raise ValueError('invalid_allocation_request')
        role, node = peer.get('role'), peer.get('node')
        if role == 'operator':
            actor = 'operator'
        elif role == 'worker' and node:
            actor = 'node:' + node
        else:
            # As with resource/action, viewers use dedicated metadata routes;
            # an optional node field does not turn a viewer into a provider.
            raise PermissionError('route_not_authorized')
        action, arguments = payload.get('action'), payload.get('arguments', {})
        if not isinstance(action, str) or not isinstance(arguments, dict):
            raise ValueError('invalid_allocation_request')
        if identity_fields & set(arguments):
            raise PermissionError('allocation_identity_is_peer_bound')
        reads = {'pools', 'bindings', 'inspect', 'pending'}
        approvals = {'define_pool', 'renew_pool', 'revoke_pool', 'bind_pool', 'expire'}
        managed = {'reserve', 'accept', 'start', 'unknown', 'settle', 'decline', 'cancel'}
        if action not in reads | approvals | managed:
            raise ValueError('allocation_action_not_implemented')
        if action in approvals and role != 'operator':
            raise PermissionError('owner_approval_required')
        if action == 'reserve' and role != 'worker':
            # A task reservation must name the node holding its live task lease,
            # never an operator-supplied node or an unbound caller assertion.
            raise PermissionError('allocation_task_principal_mismatch')
        return getattr(self.allocations, action)(actor, **dict(arguments))


def _start_channel(api, config):
    """Start one explicit transport group; never enroll/grant/steal a holder."""
    channel, supervisor = None, None
    if api.channel_authority is not None:
        carrier = api.channel_authority.config
        if carrier['transport_mode'] == 'fenced':
            from .channel_carrier import CarrierFence
            term = api.channel_authority.witness.inspect(api.channel_authority.binding)
            if term['holder'] != config['node_id'] or term['frozen']:
                raise ValueError('channel_carrier_local_term_not_granted')
            fence = CarrierFence(api.channel_authority.bound_client(config['node_id']), term)
            channel = Channel(api.channel_authority.state, api.ilink, fence)
            if 'supervisor' in carrier:
                from .channel_supervisor import ChannelSupervisor
                supervisor = ChannelSupervisor(channel, **carrier['supervisor']).start()
    elif api.ilink is not None:
        channel = Channel(api.store, api.ilink)
    if channel is not None and supervisor is None:
        # Retain actual legacy callback/Thread handles for an owner-controlled
        # carrier-only stop. No witness, lease, proof or second receiver is
        # created; the return shape and optional fenced supervisor are unchanged.
        ChannelLoopLifecycle(channel).start()
    return channel, supervisor


def serve(config, ready=None):
    api = API(config)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # no tokens, message bodies or personal identifiers in journal

        def send_json(self, status, value):
            # Match bounded catalogue budgets; adding default JSON whitespace
            # can make an otherwise valid 8 MiB page impossible to consume.
            data = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def handle_api(self):
            if self.command == 'GET' and self.path == '/healthz':
                return self.send_json(200, {'ok': True, 'service': 'assistant-mesh'})
            peer = api.principal(self.headers.get('Authorization', ''))
            if not peer:
                return self.send_json(401, {'error': 'authentication_required'})
            try:
                size = int(self.headers.get('Content-Length', '0'))
                # Only authenticated carrier outcome writes may carry a full
                # bounded iLink batch. Other API budgets are unchanged.
                large_channel = (peer.get('role') == 'channel_carrier' and self.command == 'POST'
                    and self.path in ('/channel-carrier/state/record_result', '/channel-carrier/state/commit_poll'))
                maximum = 8 * 1024 * 1024 + 65536 if large_channel else 128 * 1024
                if size < 0 or size > maximum:
                    return self.send_json(413, {'error': 'body_too_large'})
                payload = json.loads(self.rfile.read(size)) if size else {}
                if not isinstance(payload, dict):
                    raise ValueError('invalid_body')
                return self.send_json(200, api.dispatch(self.command, self.path, payload, peer))
            except Conflict as exc:
                return self.send_json(409, {'error': str(exc)})
            except PermissionError:
                return self.send_json(403, {'error': 'route_not_authorized'})
            except (ValueError, KeyError, TypeError):
                return self.send_json(400, {'error': 'invalid_request'})
            except Exception:
                return self.send_json(500, {'error': 'internal_error'})

        do_GET = handle_api
        do_POST = handle_api

    # Private RPC only. Use SSH forwarding or a TLS/auth proxy for remote nodes.
    server = ThreadingHTTPServer(('127.0.0.1', config.get('port', 17680)), Handler)
    server.daemon_threads = True
    channel, supervisor = None, None
    try:
        if api.activated_ledger_guard is None:
            channel, supervisor = _start_channel(api, config)
        if ready:
            ready(server, api, channel)
        server.serve_forever(poll_interval=0.5)
    finally:
        replica = getattr(api, 'activated_ledger_replica', None)
        if replica is not None:
            replica.close()
        if supervisor is not None:
            # Bounded local cleanup is not remote iLink quiescence proof.
            supervisor.stop()
        elif channel:
            # A blocked transport remains unclosed when the bounded join ends.
            # It is never killed/replayed or treated as a migration permission.
            channel.loop_lifecycle.stop()
        server.server_close()
