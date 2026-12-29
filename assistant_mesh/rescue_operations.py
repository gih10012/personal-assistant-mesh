"""Managed rescue calls using the original authority, task and execution journals.

Network adapters are installed by the owner. A tool request never contains an
address, credential, SSH command, role, or caller-supplied proof of reachability.
"""
import asyncio
from http.client import HTTPException
import ipaddress
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from .config import private_json
from .device_query import OPERATION_ID, QUERIES, query_request, transmit_query
from .networking import Network, SSHExecution, digest, identifier
from .rescue_paths import KINDS, RescuePaths
from .store import Conflict, Store


ACTIONS = frozenset(('reconnect', 'paths', 'probe', 'probe_window', 'release', 'query', 'handoff', 'operation'))
_TRANSPORT_ERRORS = (ValueError, OSError, KeyError, TypeError, HTTPException,
                     asyncio.IncompleteReadError, asyncio.TimeoutError)


def _key(node, op):
    return 'rescue:operation:' + digest([node, op])


def _latest_key(node, generation, task_id, query):
    return 'rescue:query:latest:' + digest([node, generation, task_id, query])


def _same_task(origin, actor):
    """Only the original Worker or a later lease of its exact task."""
    return (origin.get('role') == actor['role'] == 'worker'
            and origin.get('task_id') == actor['task_id']
            and (origin == actor or (type(origin.get('epoch')) is int and 0 < origin['epoch'] < actor['epoch'])))


def _shape(args, required, optional=()):
    if (not isinstance(args, dict) or not set(required) <= set(args)
            or set(args) - set(required) - set(optional)):
        raise ValueError('invalid_rescue_operation')


class RescueOperations:
    def __init__(self, network, members, routes):
        self.network, self.members, self.store = network, members, network.store
        if (members.store is not self.store or members.binding['authority_id'] != network.node_id
                or not isinstance(routes, dict)):
            raise ValueError('rescue_authority_binding_required')
        self.routes = routes
        self.paths = RescuePaths(self.store, members.guard, query_binding=self._query_binding)

    def _configured(self, node, generation):
        if node not in self.routes:
            return {}
        entry = self.routes[node]
        if (not isinstance(entry, dict) or type(entry.get('generation')) is not int
                or entry['generation'] != generation or not isinstance(entry.get('paths'), dict)):
            raise PermissionError('rescue_original_device_binding_required')
        return entry['paths']

    @staticmethod
    def _is_query_route(route):
        return (isinstance(route, dict) and set(route) in ({'kind', 'control'}, {'kind', 'near'})
                and isinstance(route.get('kind'), str) and route['kind'] in KINDS)

    def _query_routes(self, node, generation):
        # Other trusted adapters (e.g. local SSH) own their observations.
        return {name: route for name, route in self._configured(node, generation).items()
                if self._is_query_route(route)}

    @staticmethod
    def _file_version(path):
        # Detect material changes without reading or persisting a private key.
        value = Path(path).expanduser().stat()
        return [str(path), value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns]

    @staticmethod
    def _near_endpoint(near):
        from .near_link import DEFAULT_PORT, _endpoint
        if (not isinstance(near, dict) or not isinstance(near.get('config'), str)
                or not isinstance(near.get('address'), str) or set(near) - {'config', 'address', 'port'}
                or not Path(near['config']).is_absolute()):
            raise ValueError('rescue_near_config_required')
        _, endpoint = _endpoint(near['address'], near.get('port', DEFAULT_PORT))
        return endpoint[:2]

    def _stamp(self, node, gen, route, loaded=None):
        mesh = self.members.binding['mesh_id']
        if 'near' in route:
            from .near_link import NearIdentity
            near = route['near']
            self._near_endpoint(near)
            identity = loaded if loaded is not None else NearIdentity.load(near['config'])
            if identity.mesh_id != mesh or identity.node_id != self.network.node_id or node not in identity.peers:
                raise PermissionError('rescue_near_member_mismatch')
            material = [identity.peers[node], identity.allow_no_alpn, self._file_version(identity.certificate),
                        self._file_version(identity.ca_certificate), self._file_version(identity.private_key)]
        else:
            if not isinstance(route['control'], str) or not Path(route['control']).is_absolute():
                raise ValueError('rescue_query_adapter_required')
            config = loaded if loaded is not None else private_json(route['control'])
            if (not isinstance(config, dict) or not isinstance(config.get('control_url'), str)
                    or config.get('mesh_id', mesh) != mesh):
                raise PermissionError('rescue_control_binding_mismatch')
            material = [config['control_url'], config.get('unix_socket'), self._file_version(config['token_file'])]
        return digest([mesh, self.network.node_id, node, gen, route, material])

    def _query_binding(self, node, generation, alias, kind):
        try:
            route = self._configured(node, generation).get(alias)
        except PermissionError:
            return None  # No adapters for this generation.
        if not self._is_query_route(route):
            return None  # Not managed by this adapter.
        try:
            return self._stamp(node, generation, route) if route['kind'] == kind else ''
        except _TRANSPORT_ERRORS:
            # Even an unversioned legacy route loses evidence on invalid config.
            return ''

    @classmethod
    def _destination(cls, route):
        """Reject two aliases to the same configured endpoint. No DNS or network I/O."""
        if 'near' in route:
            host, port = cls._near_endpoint(route['near'])
        else:
            if not isinstance(route['control'], str) or not Path(route['control']).is_absolute():
                raise ValueError('rescue_query_adapter_required')
            config = private_json(route['control'])
            if not isinstance(config, dict) or not isinstance(config.get('control_url'), str):
                raise ValueError('rescue_query_adapter_required')
            if config.get('unix_socket'):
                return 'local', str(Path(config['unix_socket']).resolve())
            url = urlsplit(config['control_url'])
            if not url.hostname:
                raise ValueError('rescue_query_adapter_required')
            host, port = url.hostname.lower().rstrip('.'), url.port or (443 if url.scheme == 'https' else 80)
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return host, port
        address = getattr(address, 'ipv4_mapped', None) or address
        return ('localhost' if address.is_loopback else str(address)), port

    def _send(self, node, generation, path, request, *, paths=None):
        route = self._query_routes(node, generation).get(path['path_id'])
        if route is None or route['kind'] != path['kind']:
            raise PermissionError('rescue_path_not_configured')
        link = 'near' if 'near' in route else 'control'
        if link == 'near' and isinstance(route[link], dict):
            # The transport must use the same address as the pre-send check.
            route = dict(route, near=dict(route[link]))

        def check(loaded):
            stamp = self._stamp(node, generation, route, loaded)
            (paths or self.paths).check_binding(node, generation, path, stamp)
        return transmit_query(request, link, route[link], timeout=4, check_binding=check)

    def probe(self, node, generation, *, returned_path=None):
        """One due status-only round trip. Never sample a disk or create a target task."""
        configured = self._query_routes(node, generation)
        status = self.paths.status(node, generation)
        known = {path['path_id']: path['kind'] for path in status['paths']}
        eligible = set()
        for alias, route in configured.items():
            if alias not in known:
                self.paths.discover(node, generation, alias, route['kind'])
            elif known[alias] != route['kind']:
                continue
            eligible.add(alias)

        def verify(path):
            start = time.monotonic()
            request = query_request(self.network.node_id, node, uuid4().hex, 'disk', True)
            try:
                reply = self._send(node, generation, path, request)
                if reply['state'] != 'missing':
                    raise ValueError('rescue_probe_unconfirmed')
            except _TRANSPORT_ERRORS:
                raise OSError('rescue_probe_failed') from None
            return dict(authenticated_node=node, capabilities=['device.query'],
                        latency_ms=(time.monotonic() - start) * 1000)
        return self.paths.probe_once(node, generation, verify, allowed_paths=eligible, returned_path=returned_path)

    def _reconnect(self, peer):
        # Authenticated inbound traffic is a hint only. Its sender supplies
        # neither the probe destination nor evidence of outbound capability.
        if (peer.get('role') != 'agent_peer' or not isinstance(peer.get('capabilities'), list)
                or 'rescue.return' not in peer['capabilities']
                or type(peer.get('rescue_generation')) is not int):
            raise PermissionError('rescue_return_not_authorized')
        node, gen = identifier(peer.get('node')), peer['rescue_generation']
        path = identifier(peer.get('rescue_path'))
        if path not in self._query_routes(node, gen):
            raise PermissionError('rescue_return_path_required')
        result = self.probe(node, gen, returned_path=path)
        state = 'deferred' if result is None else ('verified' if result['authenticated'] else 'unconfirmed')
        return dict(state=state, automatic_replay=False, managed_use_authorized=False)

    def supervise(self, stop):
        """Optional Node companion. No network access for paused or retired devices."""
        while not stop.is_set():
            for node, binding in self.routes.items():
                if stop.is_set():
                    return
                try:
                    self.probe(node, binding['generation'])
                except (_TRANSPORT_ERRORS + (sqlite3.OperationalError,)):
                    # Unregistered, inactive, malformed or stale local binding.
                    # A transport failure is already recorded by probe_once.
                    continue
            stop.wait(2)

    def _actor(self, db, peer, task_id, epoch, node):
        if peer.get('role') == 'operator' and task_id is None and epoch is None:
            return {'role': 'operator'}
        if (peer.get('role') != 'worker' or not peer.get('node')
                or not isinstance(peer.get('capabilities'), list)
                or 'rescue.use' not in peer['capabilities']
                or not isinstance(peer.get('rescue_nodes'), list) or node not in peer['rescue_nodes']):
            raise PermissionError('rescue_query_not_authorized')
        task = db.execute('SELECT * FROM tasks WHERE id=?', (identifier(task_id),)).fetchone()
        if not self.store._task_is_live(db, task, peer['node'], epoch):
            raise PermissionError('rescue_original_lease_required')
        return dict(role='worker', node=peer['node'], task_id=task_id, epoch=epoch)

    def dispatch(self, action, arguments, *, peer, task_id=None, epoch=None):
        if action not in ACTIONS or not isinstance(arguments, dict):
            raise ValueError('invalid_rescue_operation')
        if action == 'reconnect':
            if arguments or task_id is not None or epoch is not None:
                raise ValueError('rescue_return_takes_no_arguments')
            return self._reconnect(peer)
        node = identifier(arguments.get('node_id'))
        if action == 'query':
            _shape(arguments, ('node_id', 'generation', 'query', 'operation_id'), ('path_id', 'status_only'))
            return self.query(**arguments, peer=peer, task_id=task_id, epoch=epoch)
        if action == 'handoff':
            _shape(arguments, ('node_id', 'generation', 'query'))
            return self.handoff(node, arguments['generation'], arguments['query'],
                                peer=peer, task_id=task_id, epoch=epoch)
        if peer.get('role') != 'operator' or task_id is not None or epoch is not None:
            raise PermissionError('rescue_operator_required')
        if action == 'operation':
            _shape(arguments, ('node_id', 'operation_id'))
            record = self.operation(node, identifier(arguments['operation_id']))
            if record.get('capability_id') == 'shell' and record.get('result') is not None:
                # Operator status may cross a network boundary. Shell stdout
                # and stderr are retained only in the original local ledger.
                result = record['result']
                record = dict(record, result={k: result[k] for k in ('exit_code', 'truncated')})
            return record
        extra = {'probe_window': ('seconds',), 'release': ('path_id', 'replacement', 'operation_id')}
        _shape(arguments, ('node_id', 'generation') + extra.get(action, ()))
        gen = arguments['generation']
        if action == 'probe':
            self.probe(node, gen)
        elif action == 'probe_window':
            self.paths.set_probe_window(node, gen, arguments['seconds'])
        elif action == 'release':
            op = identifier(arguments['operation_id'])
            with self.store.transaction() as db:
                original = self.store._meta(db, _key(node, op))
                if (not original or original['capability_id'] != 'device.query'
                        or original['path_id'] != arguments['replacement'] or original['generation'] != gen):
                    raise Conflict('rescue_replacement_operation_required')
                self.members.require(db, node, gen, 'device.query', original['action'])

            routes = self._query_routes(node, gen)
            first, other = identifier(arguments['path_id']), identifier(arguments['replacement'])
            if first not in routes or other not in routes:
                raise PermissionError('rescue_path_not_configured')
            if self._destination(routes[first]) == self._destination(routes[other]):
                raise Conflict('independent_rescue_path_required')

            def authorize(db, target, generation):
                return self.members.require(db, target, generation, 'device.query', original['action'])

            paths = RescuePaths(self.store, authorize, query_binding=self._query_binding)

            def read(path, capability, key):
                request = query_request(self.network.node_id, node, key, original['action'], True)
                return self._send(node, gen, path, request, paths=paths)
            return paths.release(
                node, gen, first, other, 'device.query', op, read_receipt=read)
        return self.paths.status(node, gen)

    @staticmethod
    def _read(db, node, op):
        meta = Store._meta(db, _key(node, op))
        if meta is None:
            return None
        if meta['node_id'] != node or meta['operation_id'] != op:
            raise Conflict('rescue_original_record_mismatch')
        if (meta['capability_id'] == 'device.query' and meta['fingerprint'] != digest(
                ['rescue.query', meta['actor'], meta['generation'], meta['action']])):
            raise Conflict('rescue_original_record_mismatch')
        record = Network.read_execution(db, node, op, meta['fingerprint'])
        if record['state'] == 'missing':
            raise Conflict('rescue_original_record_missing')
        return dict(meta, state=record['state'], result=record['result'], automatic_retry=False)

    def operation(self, node_id, operation_id):
        """Local owner read, including after exit. Never opens a connection."""
        with self.store.transaction() as db:
            record = self._read(db, node_id, operation_id)
            if record is None:
                return dict(node_id=node_id, operation_id=operation_id, state='missing', automatic_retry=False)
            return record

    def _pending(self, db, member, actor, query, *, previous=False):
        """Filter the member's in-flight IDs before reading any result."""
        node = member['node_id']
        operations = member.get('previous_in_flight', ()) if previous else member['in_flight']
        pending = []
        for op in operations:
            meta = self.store._meta(db, _key(node, op))
            if (meta and meta['capability_id'] == 'device.query' and meta['action'] == query
                    and _same_task(meta['actor'], actor)):
                if ((not previous and meta['generation'] != member['generation'])
                        or self._read(db, node, op)['state'] != 'unknown'):
                    raise Conflict('rescue_original_record_mismatch')
                pending.append(op)
        return pending

    def handoff(self, node, generation, query, *, peer, task_id, epoch):
        """Local, task-scoped hints if a Worker lost the original submission ACK."""
        if not isinstance(query, str) or query not in QUERIES:
            raise ValueError('invalid_rescue_device_query')
        with self.store.transaction() as db:
            actor = self._actor(db, peer, task_id, epoch, node)
            if actor['role'] != 'worker':
                raise PermissionError('rescue_original_lease_required')
            member = self.members._get(db, node)
            if member['state'] not in ('active', 'draining'):
                raise PermissionError('rescue_inactive_or_stale')
            pending = self._pending(db, member, actor, query)
            # Draining permits only this task's outstanding status reads.
            self.members.require(db, node, generation, 'device.query', query,
                                 settling=pending[0] if pending else None)
            latest = None
            if member['state'] == 'active':
                latest = self.store._meta(db, _latest_key(node, generation, task_id, query))
                if latest:
                    original = self._read(db, node, latest)
                    if (not original or original['state'] != 'finished' or original['generation'] != generation
                            or original['capability_id'] != 'device.query' or original['action'] != query
                            or not _same_task(original['actor'], actor)):
                        raise Conflict('rescue_original_record_mismatch')
            return dict(node_id=node, generation=generation, query=query, pending=pending,
                        latest_finished=latest, automatic_retry=False)

    def _start(self, db, node, generation, op, capability, action, actor, path, fingerprint):
        admitted = self.network._execution_record(node, op, fingerprint, reserve=True, db=db)
        if not admitted['new']:
            raise Conflict('rescue_original_record_required')
        self.members.started(db, node, generation, op, capability, action)
        meta = dict(node_id=node, generation=generation, operation_id=op, actor=actor,
                    capability_id=capability, action=action, path_id=path['path_id'],
                    fingerprint=fingerprint)
        self.store._set(db, _key(node, op), meta)
        return dict(meta, state='unknown', result=None, automatic_retry=False)

    def _finish(self, node, op, value, *, authorize=None):
        # Record the original completion even if an owner withdrew the grant
        # while I/O was in flight. This cannot reactivate membership.
        with self.store.transaction() as db:
            record = self._read(db, node, op)
            if not record:
                raise Conflict('rescue_original_record_missing')
            allowed = True
            if authorize is not None:
                try:
                    # Check while a final draining ticket is still outstanding.
                    authorize(db, node, record['generation'])
                except PermissionError:
                    allowed = False
            if record['state'] == 'finished':
                if record['result'] != value:
                    raise Conflict('rescue_receipt_changed')
            else:
                self.network._finish_execution(node, op, value, db=db)
                self.members.settled(db, node, op)
                if record['capability_id'] == 'device.query' and record['actor']['role'] == 'worker':
                    key = _latest_key(node, record['generation'], record['actor']['task_id'], record['action'])
                    self.store._set(db, key, op)
                record = dict(record, state='finished', result=value)
        # Denying a stale reader must never roll back the authenticated completion.
        if not allowed:
            raise PermissionError('rescue_response_not_authorized')
        return record

    def query(self, node_id, generation, operation_id, query, *, peer, task_id=None,
              epoch=None, status_only=False, path_id=None):
        """Once reserved, the only permitted network action on another path is status."""
        node, gen, op = node_id, generation, operation_id
        if (type(status_only) is not bool or not isinstance(op, str)
                or not OPERATION_ID.fullmatch(op) or not isinstance(query, str) or query not in QUERIES):
            raise ValueError('invalid_rescue_device_query')
        with self.store.transaction() as db:
            actor = self._actor(db, peer, task_id, epoch, node)
            member = self.members.require(db, node, gen, 'device.query', query, settling=op if status_only else None)
            original = self._read(db, node, op)
            if original:
                can_reconcile = status_only and (actor['role'] == 'operator' or _same_task(original['actor'], actor))
                if (original['generation'] != gen or original['action'] != query
                        or original['capability_id'] != 'device.query'
                        or (original['actor'] != actor and not can_reconcile)):
                    raise Conflict('rescue_operation_changed')
                if original['state'] == 'finished' or not status_only:
                    return original
            elif status_only:
                return dict(node_id=node, operation_id=op, state='missing', automatic_retry=False)
            elif actor['role'] == 'worker':
                # Serialize admission against the original reservation, including
                # while a disconnected predecessor is still waiting for its reply.
                if self._pending(db, member, actor, query):
                    return dict(node_id=node, operation_id=op, state='not_submitted',
                                reason='rescue_original_query_pending', automatic_retry=False)
                if self._pending(db, member, actor, query, previous=True):
                    return dict(node_id=node, operation_id=op, state='not_submitted',
                                reason='rescue_previous_generation_pending', automatic_retry=False)

            def authorize(conn, target, generation):
                self._actor(conn, peer, task_id, epoch, target)
                return self.members.require(conn, target, generation, 'device.query', query,
                                            settling=op if status_only else None)

            paths = RescuePaths(self.store, authorize, query_binding=self._query_binding)
            routes = self._query_routes(node, gen)
            if path_id is None:
                path = paths.select(node, gen, 'device.query', db=db, allowed_paths=routes)
            else:
                path = paths.require(db, node, gen, path_id, 'device.query')
            if not path:
                return original or dict(node_id=node, operation_id=op, state='not_submitted', automatic_retry=False)
            if routes.get(path['path_id'], {}).get('kind') != path['kind']:
                raise PermissionError('rescue_path_not_configured')
            if not original:
                fingerprint = digest(['rescue.query', actor, gen, query])
                original = self._start(db, node, gen, op, 'device.query', query, actor, path, fingerprint)
        request = query_request(self.network.node_id, node, op, query, status_only)

        def unknown(observation):
            if actor['role'] == 'worker':
                with self.store.transaction() as db:
                    try:
                        authorize(db, node, gen)
                    except PermissionError:
                        return dict(node_id=node, operation_id=op, state='unknown', automatic_retry=False)
            return dict(original, observation=observation)

        try:
            receipt = self._send(node, gen, path, request, paths=paths)
        except (PermissionError, Conflict):
            # A revoked lease or superseded selection is not a transport failure.
            return unknown('unavailable')
        except _TRANSPORT_ERRORS:
            try:
                paths.failed(node, gen, path['path_id'], revision=path['revision'])
            except (PermissionError, ValueError):
                # A later observation or membership decision takes precedence.
                pass
            return unknown('unavailable')
        if receipt['state'] != 'finished':
            # Even a definitive rejection of the status read says nothing
            # about an earlier lost reply.
            return unknown(receipt['state'])
        record = self._finish(node, op, receipt, authorize=authorize if actor['role'] == 'worker' else None)
        if not status_only:
            try:
                paths.record_receipt(node, gen, path['path_id'], 'device.query', op, receipt,
                                     revision=path['revision'])
            except (PermissionError, ValueError):
                # A late result remains durable, but cannot authorize releasing another path.
                if actor['role'] == 'worker':
                    with self.store.transaction() as db:
                        authorize(db, node, gen)
                return dict(record, release_evidence=False)
        return record

    def shell(self, node_id, generation, path_id, operation_id, action, *, policy, check_binding=None):
        """Local trusted adapter only. Neither argv nor policy is accepted by dispatch."""
        alias = policy['ssh_alias']
        if (policy.get('node_id') != node_id or policy.get('generation') != generation
                or policy.get('path_id') != path_id or action not in policy['commands']):
            raise PermissionError('rescue_shell_binding_required')
        argv = policy['commands'][action]
        scope = dict(node_id=node_id, action=action, generation=generation)
        if check_binding is not None:
            # A competing admission cannot substitute a different SSH policy.
            scope['path_id'] = path_id
        peers = {node_id: dict(ssh_alias=alias, execution_allowed=policy.get('enabled') is True,
                               execution_scope=scope)}
        controller = self

        class Journal:
            # SSHExecution performs its original scope, alias and timeout checks.
            def begin_execution(self, peer, request_id, args, actual_scope):
                fingerprint = digest([args, actual_scope])
                with controller.store.transaction() as db:
                    member = controller.members.require(db, peer, generation, 'shell', action)
                    previous = controller._read(db, peer, request_id)
                    if previous:
                        if previous['fingerprint'] != fingerprint:
                            raise Conflict('rescue_operation_changed')
                        return dict(previous, new=False)
                    path = controller.paths.require(db, peer, generation, path_id, 'shell')
                    if check_binding is not None:
                        check_binding(member, path)
                    controller._start(db, peer, generation, request_id, 'shell', action,
                                      {'role': 'operator'}, path, fingerprint)
                    return {'new': True}

            def finish_execution(self, peer, request_id, result):
                return controller._finish(peer, request_id, result)

        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and '\0' not in a for a in argv):
            raise ValueError('invalid_rescue_shell_arguments')
        executor = SSHExecution(Journal(), peers, ssh_config=policy.get('ssh_config'))
        return executor.execute(node_id, operation_id, argv, scope)
