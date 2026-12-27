"""Managed rescue calls using the original authority, task and execution journals.

Network adapters are installed by the owner. A tool request never contains an
address, credential, SSH command, role, or caller-supplied proof of reachability.
"""
import asyncio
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


ACTIONS = frozenset(('reconnect', 'paths', 'probe', 'probe_window', 'release', 'query', 'operation'))
_TRANSPORT_ERRORS = (ValueError, OSError, KeyError, TypeError, asyncio.IncompleteReadError)


def _key(node, op):
    return 'rescue:operation:' + digest([node, op])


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
        self.paths = RescuePaths(self.store, members.guard)
        self.routes = routes

    def _configured(self, node, generation):
        entry = self.routes.get(node)
        if (not isinstance(entry, dict) or type(entry.get('generation')) is not int
                or entry['generation'] != generation or not isinstance(entry.get('paths'), dict)):
            raise PermissionError('rescue_original_device_binding_required')
        return entry['paths']

    def _query_routes(self, node, generation):
        # Other trusted adapters (e.g. local SSH) own their observations.
        return {name: route for name, route in self._configured(node, generation).items()
                if isinstance(route, dict) and set(route) in ({'kind', 'control'}, {'kind', 'near'})
                and isinstance(route.get('kind'), str) and route['kind'] in KINDS}

    @staticmethod
    def _destination(route):
        """Reject two aliases to the same configured endpoint. No DNS or network I/O."""
        if 'near' in route:
            from .near_link import DEFAULT_PORT
            near = route['near']
            return near['address'].lower(), near.get('port', DEFAULT_PORT)
        if not isinstance(route['control'], str) or not Path(route['control']).is_absolute():
            raise ValueError('rescue_query_adapter_required')
        config = private_json(route['control'])
        if config.get('unix_socket'):
            return 'local', str(Path(config['unix_socket']).resolve())
        url = urlsplit(config['control_url'])
        if not url.hostname:
            raise ValueError('rescue_query_adapter_required')
        return url.hostname, url.port or (443 if url.scheme == 'https' else 80)

    def _send(self, node, generation, path, request):
        route = self._query_routes(node, generation).get(path['path_id'])
        if route is None or route['kind'] != path['kind']:
            raise PermissionError('rescue_path_not_configured')
        link = 'near' if 'near' in route else 'control'
        return transmit_query(request, link, route[link], timeout=4)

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

            def read(path, capability, key):
                request = query_request(self.network.node_id, node, key, original['action'], True)
                return self._send(node, gen, path, request)
            return RescuePaths(self.store, authorize).release(
                node, gen, first, other, 'device.query', op, read_receipt=read)
        return self.paths.status(node, gen)

    @staticmethod
    def _read(db, node, op):
        meta = Store._meta(db, _key(node, op))
        if meta is None:
            return None
        if meta['node_id'] != node or meta['operation_id'] != op:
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

    def _finish(self, node, op, value):
        # Record the original completion even if an owner withdrew the grant
        # while I/O was in flight. This cannot reactivate membership.
        with self.store.transaction() as db:
            record = self._read(db, node, op)
            if not record:
                raise Conflict('rescue_original_record_missing')
            if record['state'] == 'finished':
                if record['result'] != value:
                    raise Conflict('rescue_receipt_changed')
                return record
            self.network._finish_execution(node, op, value, db=db)
            self.members.settled(db, node, op)
            return dict(record, state='finished', result=value)

    def query(self, node_id, generation, operation_id, query, *, peer, task_id=None,
              epoch=None, status_only=False, path_id=None):
        """Once reserved, the only permitted network action on another path is status."""
        node, gen, op = node_id, generation, operation_id
        if (type(status_only) is not bool or not isinstance(op, str)
                or not OPERATION_ID.fullmatch(op) or not isinstance(query, str) or query not in QUERIES):
            raise ValueError('invalid_rescue_device_query')
        with self.store.transaction() as db:
            actor = self._actor(db, peer, task_id, epoch, node)
            self.members.require(db, node, gen, 'device.query', query, settling=op if status_only else None)
            original = self._read(db, node, op)
            if original:
                if (original['generation'] != gen or original['action'] != query
                        or original['capability_id'] != 'device.query'
                        or (original['actor'] != actor and not (status_only and actor['role'] == 'operator'))):
                    raise Conflict('rescue_operation_changed')
                if original['state'] == 'finished' or not status_only:
                    return original
            elif status_only:
                return dict(node_id=node, operation_id=op, state='missing', automatic_retry=False)
            paths = self.paths
            if status_only:
                # Only an already-admitted operation can pass the drain fence.
                paths = RescuePaths(self.store, lambda conn, target, generation:
                                    self.members.guard(conn, target, generation, settling=op))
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
        try:
            receipt = self._send(node, gen, path, request)
        except _TRANSPORT_ERRORS:
            try:
                self.paths.failed(node, gen, path['path_id'], revision=path['revision'])
            except (PermissionError, ValueError):
                # A later observation or membership decision takes precedence.
                pass
            return dict(original, observation='unavailable')
        if receipt['state'] != 'finished':
            # Even a definitive rejection of the status read says nothing
            # about an earlier lost reply.
            return dict(original, observation=receipt['state'])
        record = self._finish(node, op, receipt)
        if not status_only:
            try:
                self.paths.record_receipt(node, gen, path['path_id'], 'device.query', op, receipt,
                                          revision=path['revision'])
            except (PermissionError, ValueError):
                # A late result remains durable, but cannot authorize releasing another path.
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
