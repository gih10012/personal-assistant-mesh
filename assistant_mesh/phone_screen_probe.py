"""One original, owner-granted screen-start diagnostic on a short callback window.

This Source seam does not start capture or attest WorkScheduler/native results.
The phone must still persist attempted under a cross-process executor lock before
using execute_once. Ordinary GUI discovery/presence is never renewed here.
"""
import base64
import hashlib
import json
import math
from urllib.parse import urlsplit

from .ingress import _identifier
from .phone_control import KIND, canonical, spec
from .store import Conflict


FORMAT = 'amita-phone-screen-start-probe/1'
PURPOSE = 'screen_capture_start_probe'
WINDOW_ACTION = 'mesh_screen_probe_window'
PENDING_ACTION = 'mesh_screen_probe_pending'
REQUEST_ROUTE = '/v1/phone/screen-probe/request'
STATUS_ROUTE = '/v1/phone/screen-probe/status'
POOL_BIND_ROUTE = '/v1/phone/screen-probe/pool-bind'
VERIFIER = 'source:phone-screen-probe'
METRIC = 'phone.screen-probe.reachable'
WINDOW_SECONDS = 30
WORKLOAD = {'format': FORMAT, 'command': PURPOSE, 'timeout_ms': 10000}


def probe_workload(body):
    return body.get('format') == FORMAT or body.get('command') == PURPOSE


def probe_selection(selection):
    return isinstance(selection.get('scope'), dict) and selection['scope'].get('purpose') == PURPOSE


def scope_for(task_id, task_epoch, operation_id, session_id, input_sha256):
    return {'task_id': task_id, 'task_epoch': task_epoch, 'operation_id': operation_id,
            'session_id': session_id, 'purpose': PURPOSE, 'input_sha256': input_sha256}


def selection_for(task_id, task_epoch, operation_id, session_id, capability_id, capability_epoch, grant_id=None):
    raw = canonical(WORKLOAD).encode()
    digest = hashlib.sha256(raw).hexdigest()
    selection = {'capability_id': capability_id, 'epoch': capability_epoch, 'action': 'inspect',
            'scope': scope_for(task_id, task_epoch, operation_id, session_id, digest),
            'workload': {'input': {'bytes': len(raw), 'sha256': digest,
                                   'base64': base64.b64encode(raw).decode('ascii')}}}
    if grant_id is not None:
        selection['grant_id'] = grant_id
    return selection


def validate_selection(node, selection, body, *, db, registry, actor, task_id, task_epoch):
    """Reserve both markers, including on the foreground generic parser."""
    adapter, scope = node['installed_control_adapter'], selection.get('scope')
    if (body != WORKLOAD or type(body.get('timeout_ms')) is not int or selection.get('action') != 'inspect'
            or not adapter.get('screen_share_enabled') or 'inspect' not in adapter['actions']
            or not isinstance(scope, dict) or db is None or type(task_epoch) is not int):
        raise PermissionError('phone_screen_probe_exact_read_only_workload_required')
    operation = _identifier(scope.get('operation_id'), 'phone_screen_probe_operation')
    if canonical(scope) != canonical(scope_for(task_id, task_epoch, operation, node['session_id'],
                                               selection['workload']['input']['sha256'])):
        raise PermissionError('phone_screen_probe_original_scope_required')
    grant = db.execute('''SELECT deadline FROM capability_grants WHERE id=? AND principal=? AND
        capability_id=? AND capability_epoch=? AND action='inspect' AND scope=? AND approved_by=?
        AND revoked=0 AND deadline>?''', (selection.get('grant_id'), actor, adapter['capability_id'],
        adapter['epoch'], canonical(scope), registry.owner_principal, registry.store.clock())).fetchone()
    if grant is None:
        raise PermissionError('phone_screen_probe_exact_owner_grant_required')
    return grant['deadline']


class PhoneScreenProbe:
    def __init__(self, authority):
        self.authority, self.store = authority, authority.store
        with self.store.transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS phone_screen_probes(
                operation_id TEXT PRIMARY KEY,node_id TEXT NOT NULL,request TEXT NOT NULL,
                fingerprint TEXT NOT NULL,expires_at REAL NOT NULL,window_id TEXT,sampled REAL,window_expires REAL,
                closed_at REAL,observation TEXT)''')
            self.close_windows(db, self.store.clock())
        authority.api.resources.trusted_verifiers = frozenset(authority.api.resources.trusted_verifiers) | {VERIFIER}
        from .phone_screen_probe_handoff import PhoneScreenProbeHandoffs
        self.handoff = PhoneScreenProbeHandoffs(self)

    @staticmethod
    def close_windows(db, now):
        # A Source restart/reload cannot turn retained callback data into a new
        # execution window. Keep the IDs for receipt reconciliation.
        db.execute('UPDATE phone_screen_probes SET closed_at=? WHERE window_id IS NOT NULL AND closed_at IS NULL', (now,))

    @staticmethod
    def get(db, operation):
        row = db.execute('SELECT * FROM phone_screen_probes WHERE operation_id=?', (operation,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result['request'] = json.loads(result['request'])
        result['observation'] = json.loads(result['observation']) if result['observation'] else None
        return result

    def _installed(self, db, row):
        request = row['request']
        node = self.authority.screen_share._current_node(row['node_id'])
        adapter = node.get('installed_control_adapter', {})
        if (not adapter.get('enabled') or not adapter.get('screen_share_enabled')
                or adapter.get('screen_share_standing_allowed') is not True or 'inspect' not in adapter['actions']
                or 'phone:node' not in node['scope']
                or node.get('control_session_id') != request['session_id'] or node['session_id'] != request['primary_session_id']):
            raise PermissionError('phone_screen_probe_original_adapter_required')
        selection = request['selection']
        cap = self.authority.api.resources._find(db, selection['capability_id'])
        if (cap['id'] != adapter['capability_id'] or cap['epoch'] != selection['epoch'] or cap['epoch'] != adapter['epoch']
                or cap['principal'] != 'node:' + row['node_id'] or cap['kind'] != KIND
                or json.loads(cap['spec']) != spec(adapter) or cap['revoked'] or cap['health'] == 'failed'):
            raise PermissionError('phone_screen_probe_original_capability_required')
        return node, cap

    def _live_request(self, db, row, now):
        request = row['request']
        if request['expires_at'] <= now:
            raise Conflict('phone_screen_probe_request_expired')
        node, cap = self._installed(db, row)
        selection = self.handoff.selection(row)
        control = self.authority.control.select(node, request['session_id'])
        body = self.authority.control.validate_selection(control, selection, db=db, actor=request['actor'],
                    task_id=request['task_id'], task_epoch=request['task_epoch'])
        grant_deadline = validate_selection(control, selection, body, db=db, registry=self.authority.api.resources,
                    actor=request['actor'], task_id=request['task_id'], task_epoch=request['task_epoch'])
        allocations = self.authority.api.allocations
        if self.handoff.durable(row):
            _, task_deadline, _ = self.handoff.fence(db, row, now, dispatched=True)
        else:
            _, task_deadline, _ = allocations._task(db, request['actor'], request['task_id'], request['task_epoch'], now)
        deadline = min(request['expires_at'], grant_deadline, task_deadline)
        bindings = db.execute('SELECT * FROM capability_pool_bindings WHERE capability_id=?', (cap['id'],)).fetchall()
        if not bindings:
            raise Conflict('capability_pool_binding_required')
        for binding in bindings:
            pool = allocations._pool(db, binding['pool_id'])
            allocations._pool_live(pool, now)
            dimension = json.loads(pool['dimensions']).get(binding['dimension'])
            if (binding['capability_epoch'] != cap['epoch'] or binding['pool_epoch'] != pool['epoch']
                    or binding['new_spend_minor'] != 0 or not dimension or dimension['unit'] != binding['unit']):
                raise Conflict('phone_screen_probe_pool_contract_changed')
            deadline = min(deadline, pool['deadline'])
        return cap, deadline

    def register(self, actor, payload):
        if (not actor.startswith('node:') or not isinstance(payload, dict)
                or set(payload) != {'operation_id', 'task_id', 'task_epoch', 'selection', 'expires_at'}):
            raise PermissionError('phone_screen_probe_original_worker_required')
        for key in ('operation_id', 'task_id'):
            _identifier(payload[key], 'phone_screen_probe_' + key)
        selection = payload['selection']
        if (type(payload['task_epoch']) is not int or payload['task_epoch'] < 1 or not isinstance(selection, dict)
                or set(selection) != {'capability_id', 'epoch', 'action', 'scope', 'workload', 'grant_id'}
                or type(selection['epoch']) is not int or selection['epoch'] < 1
                or not isinstance(selection['scope'], dict) or not probe_selection(selection)
                or selection['scope'].get('operation_id') != payload['operation_id']):
            raise ValueError('phone_screen_probe_original_selection_required')
        for key in ('capability_id', 'grant_id'):
            _identifier(selection[key], 'phone_screen_probe_' + key)
        fingerprint = hashlib.sha256(canonical([actor, payload]).encode()).hexdigest()
        with self.authority.lock, self.store.transaction() as db:
            now, operation = self.store.clock(), payload['operation_id']
            prior = self.get(db, operation)
            if prior is not None:
                self._caller(prior, actor)
                if prior['fingerprint'] != fingerprint:
                    raise Conflict('phone_screen_probe_operation_content_changed')
                return self._view(db, prior, now)
            if (type(payload['expires_at']) not in (int, float) or not math.isfinite(payload['expires_at'])
                    or not now < payload['expires_at'] <= now + 120):
                raise ValueError('phone_screen_probe_bounded_expiry_required')
            if (db.execute('SELECT 1 FROM managed_allocations WHERE operation_id=?', (operation,)).fetchone()
                    or self.authority.api.allocations._handoff_bound(db, operation)):
                raise Conflict('phone_screen_probe_operation_already_bound')
            cap = self.authority.api.resources._find(db, selection['capability_id'])
            if not cap['principal'].startswith('node:'):
                raise PermissionError('phone_screen_probe_original_adapter_required')
            node = self.authority.screen_share._current_node(cap['principal'][5:])
            request = dict(payload, actor=actor, session_id=node.get('control_session_id'), primary_session_id=node['session_id'])
            row = {'node_id': node['node_id'], 'operation_id': operation, 'request': request,
                   'window_id': None, 'window_expires': None, 'closed_at': None, 'observation': None}
            _, deadline = self._live_request(db, row, now)
            request['expires_at'] = deadline
            if db.execute('''SELECT COUNT(*) FROM phone_screen_probes WHERE node_id=? AND window_id IS NULL
                    AND expires_at>?''', (node['node_id'], now)).fetchone()[0] >= 32:
                raise Conflict('phone_screen_probe_request_queue_full')
            db.execute('INSERT INTO phone_screen_probes(operation_id,node_id,request,fingerprint,expires_at) VALUES(?,?,?,?,?)',
                       (operation, node['node_id'], canonical(request), fingerprint, deadline))
            return self._view(db, row, now)

    @staticmethod
    def _caller(row, actor):
        if row is None or row['request']['actor'] != actor:
            raise PermissionError('phone_screen_probe_original_worker_required')

    def _view(self, db, row, now):
        request = row['request']
        active = row['window_id'] is not None and row['closed_at'] is None and row['window_expires'] > now
        view = {'format': FORMAT, 'operation_id': row['operation_id'], 'task_id': request['task_id'],
                'task_epoch': request['task_epoch'], 'session_id': request['session_id'],
                'capability_id': request['selection']['capability_id'], 'expires_at': request['expires_at'],
                'window_id': row['window_id'], 'window_expires_at': row['window_expires'], 'window_open': active,
                'observation': row['observation'], 'execution_authorized': False, 'capture_verified': False,
                'callback_verification': 'phone_reported'}
        if self.handoff.durable(row):
            view.update(self.handoff.view(db, row, now))
        return view

    def status(self, actor, payload):
        if not isinstance(payload, dict) or set(payload) != {'operation_id'}:
            raise ValueError('phone_screen_probe_operation_required')
        operation = _identifier(payload['operation_id'], 'phone_screen_probe_operation')
        with self.store.transaction() as db:
            row = self.get(db, operation)
            self._caller(row, actor)
            return self._view(db, row, self.store.clock())

    def bind_pool(self, payload):
        """Bind existing owner capacity without announcing a live phone."""
        required = {'node_id', 'pool_epoch'}
        if (not isinstance(payload, dict) or not required <= set(payload) <= required | {'binding_epoch'}
                or type(payload['pool_epoch']) is not int or payload['pool_epoch'] < 1
                or ('binding_epoch' in payload
                    and (type(payload['binding_epoch']) is not int or payload['binding_epoch'] < 1))):
            raise ValueError('phone_screen_probe_exact_pool_required')
        node_id = _identifier(payload['node_id'], 'phone_screen_probe_node')
        capability = node_id + ':ui-control-v1'
        dimension = 'screen.read.concurrent'
        with self.authority.lock:
            node = self.authority.screen_share._current_node(node_id)
            adapter = node.get('installed_control_adapter', {})
            if (not adapter.get('enabled') or not adapter.get('screen_share_enabled')
                    or adapter.get('screen_share_standing_allowed') is not True or 'inspect' not in adapter['actions']
                    or adapter.get('capability_id') != capability or 'phone:node' not in node['scope']
                    or not node.get('control_session_id')):
                raise PermissionError('phone_screen_probe_original_adapter_required')

            def check(_db, cap, pool):
                if (cap['principal'] != 'node:' + node_id or cap['kind'] != KIND or cap['health'] == 'failed'
                        or json.loads(cap['spec']) != spec(adapter)
                        or json.loads(pool['dimensions']) != {dimension: {'capacity': 1, 'unit': 'session'}}):
                    raise PermissionError('phone_screen_probe_exact_pool_required')

            return self.authority.api.allocations.bind_pool(
                'operator', capability, adapter['epoch'], capability + ':foreground', payload['pool_epoch'],
                dimension, 1, 'session', expected_epoch=payload.get('binding_epoch'),
                installed_capability_check=check)

    def pending(self, node, value):
        if value != {'session_id': node['session_id']} or not node.get('_control_service'):
            raise PermissionError('phone_screen_probe_original_session_required')
        with self.store.transaction() as db:
            now, eligible = self.store.clock(), []
            rows = db.execute('''SELECT operation_id FROM phone_screen_probes WHERE node_id=? AND window_id IS NULL
                AND expires_at>? ORDER BY expires_at,operation_id LIMIT 32''', (node['node_id'], now)).fetchall()
            for saved in rows:
                row = self.get(db, saved['operation_id'])
                self._phone(row, node)
                try:
                    if self.handoff.durable(row):
                        self.handoff.fence(db, row, now)
                    else:
                        self._live_request(db, row, now)
                except (Conflict, PermissionError, ValueError):
                    continue
                eligible.append(self._view(db, row, now))
                break  # One exact callback candidate; not a general GUI queue.
            return {'format': 'mesh-interactive-node/1', 'mesh_id': self.authority.sessions.mesh_id,
                    'probes': eligible, 'execution_authorized': False}

    def window(self, node, value):
        if (not isinstance(value, dict) or set(value) != {'session_id', 'operation_id', 'window_id', 'event'}
                or value['session_id'] != node['session_id'] or value['event'] not in ('onWorkStart', 'onWorkStop')):
            raise ValueError('phone_screen_probe_original_callback_required')
        for key in ('operation_id', 'window_id'):
            _identifier(value[key], 'phone_screen_probe_' + key)
        with self.store.transaction() as db:
            now, row = self.store.clock(), self.get(db, value['operation_id'])
            self._phone(row, node)
            if row['window_id'] is not None and row['window_id'] != value['window_id']:
                raise Conflict('phone_screen_probe_original_window_required')
            if value['event'] == 'onWorkStop':
                # Even a delayed start packet cannot reopen a callback that the
                # OS already stopped. The original ID remains a tombstone.
                db.execute('UPDATE phone_screen_probes SET window_id=?,closed_at=COALESCE(closed_at,?) WHERE operation_id=?',
                           (value['window_id'], now, value['operation_id']))
            elif row['window_id'] is None:
                if self.handoff.durable(row):
                    self.handoff.materialize(db, row, value['window_id'], now)
                    return {'format': 'mesh-interactive-node/1', 'mesh_id': self.authority.sessions.mesh_id,
                            'probe': self._view(db, self.get(db, value['operation_id']), now)}
                cap, deadline = self._live_request(db, row, now)
                if db.execute('SELECT 1 FROM managed_allocations WHERE operation_id=?', (value['operation_id'],)).fetchone():
                    raise Conflict('phone_screen_probe_operation_already_bound')
                expires = min(now + WINDOW_SECONDS, deadline)
                db.execute('UPDATE phone_screen_probes SET window_id=?,sampled=?,window_expires=? WHERE operation_id=?',
                           (value['window_id'], now, expires, value['operation_id']))
                registry, selection = self.authority.api.resources, row['request']['selection']
                metric = registry._observe_in_db(db, VERIFIER, cap['id'], METRIC, 1, 'observed',
                    'authenticated original phone callback transport only', sample_time=now,
                    evidence={'scope': selection['scope'], 'workload': selection['workload'], 'capture_verified': False},
                    verification='verified', epoch=cap['epoch'],
                    admission_check=lambda unused_db, unused_cap: expires)
                observation = {'observation_id': metric['id'], 'metric': METRIC, 'unit': 'observed',
                               'max_age_seconds': WINDOW_SECONDS}
                db.execute('UPDATE phone_screen_probes SET observation=? WHERE operation_id=?',
                           (canonical(observation), value['operation_id']))
                request = row['request']
                plan = {'target': cap['id'], 'selections': [dict(selection, observations=[observation])], 'route': []}
                self.authority.api.allocations._reserve_in_db(
                    db, request['actor'], value['operation_id'], request['task_id'], request['task_epoch'],
                    plan, WINDOW_SECONDS)
            return {'format': 'mesh-interactive-node/1', 'mesh_id': self.authority.sessions.mesh_id,
                    'probe': self._view(db, self.get(db, value['operation_id']), now)}

    @staticmethod
    def _phone(row, node):
        if (row is None or row['node_id'] != node['node_id'] or not node.get('_control_service')
                or row['request']['session_id'] != node['session_id']):
            raise PermissionError('phone_screen_probe_original_session_required')

    def select(self, node, context):
        if not isinstance(context, dict) or set(context) != {'operation_id', 'window_id'}:
            raise ValueError('phone_screen_probe_original_window_required')
        for key in ('operation_id', 'window_id'):
            _identifier(context[key], 'phone_screen_probe_' + key)
        with self.store.transaction() as db:
            row = self.get(db, context['operation_id'])
            self._phone(row, node)
            if row['window_id'] is None or context['window_id'] != row['window_id']:
                raise PermissionError('phone_screen_probe_original_window_required')
        return dict(node, _background_probe=dict(context))

    def presence(self, db, node, *, live=False, capability=None):
        context = node['_background_probe']
        row = self.get(db, context['operation_id'])
        self._phone(row, node)
        if context['window_id'] != row['window_id'] or capability not in (None, row['request']['selection']['capability_id']):
            raise PermissionError('phone_screen_probe_original_window_required')
        if live:
            self._live_request(db, row, self.store.clock())
            if row['closed_at'] is not None or row['window_expires'] is None or row['window_expires'] <= self.store.clock():
                raise Conflict('phone_screen_probe_window_closed')
        return row

    def resolve_deadline(self, db, actor, operation, task_id, task_epoch, plan, cap, now):
        row = self.get(db, operation)
        if row is None:
            if any(probe_selection(selection) for selection in plan['selections']):
                raise PermissionError('phone_screen_probe_original_request_required')
            return None
        request, selections = row['request'], plan['selections']
        selection = self.handoff.selection(row)
        if (actor != request['actor'] or task_id != request['task_id'] or task_epoch != request['task_epoch']
                or len(selections) != 1 or plan['route'] or plan['target'] != request['selection']['capability_id']
                or canonical({k: v for k, v in selections[0].items() if k != 'observations'}) != canonical(selection)
                or selections[0]['observations'] != [row['observation']] or cap['id'] != request['selection']['capability_id']):
            raise PermissionError('phone_screen_probe_original_allocation_required')
        _, deadline = self._live_request(db, row, now)
        if (row['window_id'] is None or row['closed_at'] is not None or row['window_expires'] <= now
                or row['observation'] is None):
            raise Conflict('phone_screen_probe_window_closed')
        return min(deadline, row['window_expires'])

    def report_scope(self, db, node, args):
        row = self.presence(db, node)
        if (args.get('operation_id') != row['operation_id']
                or args.get('capability_id') != row['request']['selection']['capability_id']):
            raise PermissionError('phone_screen_probe_original_allocation_required')

    def validate_dispatch(self, db, node, allocation, *, admit=False):
        self.report_scope(db, node, {'operation_id': allocation['operation_id'], 'capability_id': node['capabilities'][0]})
        if admit:
            self.presence(db, node, live=True)
            self.authority.api.allocations._admission(db, allocation, self.store.clock(), admission_check=lambda unused: None)

    @staticmethod
    def validate_result(result):
        try:
            if (not isinstance(result, dict) or set(result) != {'bytes', 'sha256', 'base64'}
                    or type(result['bytes']) is not int or not 1 <= result['bytes'] <= 1024):
                raise ValueError()
            raw = base64.b64decode(result['base64'], validate=True)
            body = json.loads(raw.decode('utf8'))
            if (len(raw) != result['bytes'] or hashlib.sha256(raw).hexdigest() != result['sha256']
                    or not isinstance(body, dict) or set(body) != {'format', 'state', 'start_code', 'state_code', 'stop_code', 'release_code'}
                    or body['format'] != FORMAT or body['state'] not in ('started', 'canceled', 'error', 'timeout', 'stopped_before_start')
                    or any(value is not None and (type(value) is not int or not -(2 ** 31) <= value < 2 ** 31)
                           for value in (body[key] for key in ('start_code', 'state_code', 'stop_code', 'release_code')))):
                raise ValueError()
        except (ValueError, TypeError, UnicodeError, RecursionError):
            raise ValueError('phone_screen_probe_state_only_result_required') from None


def install_dispatch(api, service):
    if (service.api is not api or service.store is not api.store
            or getattr(api, '_phone_screen_probe_installed', False)):
        raise ValueError('phone_screen_probe_original_authority_required')
    previous = api.dispatch
    from .phone_screen_probe_handoff import CANCEL_ROUTE, HANDOFF_ROUTE

    def dispatch(method, path, payload, peer):
        parsed = urlsplit(path)
        if not parsed.path.startswith('/v1/phone/screen-probe'):
            return previous(method, path, payload, peer)
        if parsed.path == POOL_BIND_ROUTE and method == 'POST' and not parsed.query and not parsed.fragment:
            if not isinstance(peer, dict) or peer.get('role') != 'operator':
                raise PermissionError('phone_screen_probe_owner_required')
            return service.screen_probe.bind_pool(payload)
        if (method != 'POST' or parsed.query or parsed.fragment
                or parsed.path not in (REQUEST_ROUTE, STATUS_ROUTE, HANDOFF_ROUTE, CANCEL_ROUTE)
                or not isinstance(peer, dict)
                or peer.get('role') not in (('worker', 'operator') if parsed.path == CANCEL_ROUTE else ('worker',))):
            raise PermissionError('phone_screen_probe_original_worker_required')
        from .phone_screen_share_reader import _actor
        routes = {REQUEST_ROUTE: service.screen_probe.register, STATUS_ROUTE: service.screen_probe.status,
                  HANDOFF_ROUTE: service.screen_probe.handoff.assign, CANCEL_ROUTE: service.screen_probe.handoff.cancel}
        return routes[parsed.path](_actor(peer), payload)

    api.dispatch = dispatch
    api._phone_screen_probe_installed = True
