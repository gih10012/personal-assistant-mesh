"""Exact, state-only probe waits; no worker lease or GUI presence is renewed."""
import hashlib
import json
from pathlib import Path

from . import operation_isolation
from .config import private_json
from .ingress import _identifier
from .phone_control import canonical
from .phone_screen_probe import METRIC, VERIFIER, WINDOW_SECONDS, selection_for
from .phone_workspace import ASSIGNMENT_KEY
from .phone_workspace_handoff import PhoneWorkspaceHandoffs
from .store import Conflict, PHONE_WORKSPACE_WAIT, Store


HANDOFF_FORMAT = 'amita-phone-screen-probe-handoff/1'
HANDOFF_ROUTE = '/v1/phone/screen-probe/handoff'
CANCEL_ROUTE = '/v1/phone/screen-probe/cancel'
MAX_WAIT_SECONDS = 86400


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


class PhoneScreenProbeHandoffs:
    def __init__(self, probe):
        self.probe, self.authority, self.store = probe, probe.authority, probe.store
        self.path = Path(self.authority.config_path).with_name('screen-probe-handoff-owner.json')
        self.supported = (getattr(self.store, '_phone_screen_probe_wait_version', None) == 1
            and getattr(self.authority.api.resources, '_phone_screen_probe_grant_window_version', None) == 1
            and getattr(self.authority.api.allocations, '_phone_screen_probe_wait_version', None) == 1)

    @staticmethod
    def durable(row):
        return row is not None and row['request'].get('mode') == 'durable'

    @staticmethod
    def selection(row):
        request = row['request']
        dispatch = request.get('dispatch')
        return dispatch['selection'] if dispatch else request['selection']

    def _save(self, db, row):
        db.execute('UPDATE phone_screen_probes SET request=? WHERE operation_id=?',
                   (canonical(row['request']), row['operation_id']))

    def _rule(self, row, node, now):
        try:
            policy = private_json(self.path)
        except (OSError, ValueError) as error:
            raise PermissionError('phone_screen_probe_owner_policy_required') from error
        if (not isinstance(policy, dict) or set(policy) != {'format', 'node_id', 'session_id', 'operations'}
                or policy['format'] != HANDOFF_FORMAT or policy['node_id'] != node['node_id']
                or policy['session_id'] != row['request']['session_id']
                or not isinstance(policy['operations'], list) or len(policy['operations']) > 32):
            raise PermissionError('phone_screen_probe_owner_policy_required')
        request = row['request']
        expected = {key: request[key] for key in ('operation_id', 'task_id', 'task_epoch', 'actor')}
        expected['selection_sha256'] = digest(request['selection'])
        rules = [rule for rule in policy['operations'] if isinstance(rule, dict)
                 and rule.get('operation_id') == row['operation_id']]
        if (len(rules) != 1 or set(rules[0]) != set(expected) | {'expires_at'}
                or canonical({key: rules[0][key] for key in expected}) != canonical(expected)
                or type(rules[0]['expires_at']) is not int
                or not now < rules[0]['expires_at'] <= now + MAX_WAIT_SECONDS):
            raise PermissionError('phone_screen_probe_owner_policy_required')
        return rules[0]

    def _current_rule(self, db, row, now):
        node, cap = self.probe._installed(db, row)
        rule = self._rule(row, node, now)
        if digest(rule) != row['request']['owner_policy_sha256']:
            raise PermissionError('phone_screen_probe_owner_policy_changed')
        return node, cap

    def _pools(self, db, selection, expires):
        allocations = self.authority.api.allocations
        bindings = db.execute('''SELECT * FROM capability_pool_bindings WHERE capability_id=?
            ORDER BY pool_id,dimension''', (selection['capability_id'],)).fetchall()
        if not bindings:
            raise Conflict('capability_pool_binding_required')
        contract = []
        for binding in bindings:
            pool = allocations._pool(db, binding['pool_id'])
            allocations._pool_live(pool, self.store.clock())
            dimensions = json.loads(pool['dimensions'])
            dimension = dimensions.get(binding['dimension'])
            if (binding['capability_epoch'] != selection['epoch'] or binding['pool_epoch'] != pool['epoch']
                    or pool['deadline'] < expires or binding['new_spend_minor'] != 0
                    or not dimension or dimension['unit'] != binding['unit']):
                raise Conflict('phone_screen_probe_handoff_pool_contract_required')
            contract.append({'binding': dict(binding), 'dimensions': dimensions})
        return digest(contract)

    @staticmethod
    def _quiescent(checkpoint):
        # Consume the worker's existing final lifecycle contract. Merely
        # clearing an effect flag, an empty checkpoint or timeout cannot park.
        lifecycle = checkpoint.get('native_lifecycle')
        intent, goal = checkpoint.get('native_execution_intent') or {}, checkpoint.get('goal')
        return (checkpoint.get('side_effect_started') is False
            and not operation_isolation.native_work_unsettled(checkpoint)
            and (not intent or intent.get('settled') is True)
            and isinstance(lifecycle, dict) and lifecycle.get('settled') is True
            and lifecycle.get('quiescent') is True
            and (lifecycle.get('runtime_closed') is True or lifecycle.get('thread_unloaded') is True)
            and isinstance(checkpoint.get('thread_id'), str) and bool(checkpoint['thread_id'])
            and lifecycle.get('thread_id') == checkpoint['thread_id']
            and lifecycle.get('goal') == goal
            and (goal is None or isinstance(goal, dict) and goal.get('status') == 'complete'
                 and goal.get('threadId') == checkpoint['thread_id']))

    @staticmethod
    def _manual_unstarted(db, task, actor, original_epoch, checkpoint):
        # The owner's exact rule also covers manually claimed diagnostics.
        # Verify an untouched first claim in the isolated acceptance scope.
        return (original_epoch == 1 and task['attempts'] == 1 and task['parent_id'] is None
                and task['id'].startswith('phone-acceptance-')
                and task['scope'] == 'manual:' + task['id']
                and json.loads(task['required']) == ['mesh.node:' + actor[5:]]
                and checkpoint == {'wait_children_requested': False}
                and operation_isolation._raw(db, task['id']) is None
                and not db.execute('SELECT 1 FROM native_sessions WHERE scope=? LIMIT 1',
                                   (task['scope'],)).fetchone())

    def assign(self, actor, payload):
        if not self.supported:
            raise Conflict('phone_screen_probe_handoff_receiver_upgrade_required')
        if (not actor.startswith('node:') or not isinstance(payload, dict)
                or set(payload) != {'operation_id', 'task_id', 'task_epoch', 'selection'}):
            raise PermissionError('phone_screen_probe_original_worker_required')
        for key in ('operation_id', 'task_id'):
            _identifier(payload[key], 'phone_screen_probe_' + key)
        selection = payload['selection']
        if (type(payload['task_epoch']) is not int or payload['task_epoch'] < 1
                or not isinstance(selection, dict) or type(selection.get('epoch')) is not int
                or selection['epoch'] < 1):
            raise ValueError('phone_screen_probe_original_selection_required')
        _identifier(selection.get('capability_id'), 'phone_screen_probe_capability_id')
        submitted = dict(payload, actor=actor)
        fingerprint = digest(submitted)
        with self.authority.lock, self.store.transaction() as db:
            now, operation = self.store.clock(), payload['operation_id']
            prior = self.probe.get(db, operation)
            if prior is not None:
                self.probe._caller(prior, actor)
                if not self.durable(prior) or prior['fingerprint'] != fingerprint:
                    raise Conflict('phone_screen_probe_operation_content_changed')
                return self.probe._view(db, prior, now)
            allocations = self.authority.api.allocations
            if (db.execute('SELECT 1 FROM managed_allocations WHERE operation_id=?', (operation,)).fetchone()
                    or allocations._handoff_bound(db, operation)
                    or self.store._meta(db, ASSIGNMENT_KEY + operation) is not None):
                raise Conflict('phone_screen_probe_operation_already_bound')
            task, _, _ = allocations._task(db, actor, payload['task_id'], payload['task_epoch'], now)
            if (self.store._phone_workspace_handoff_operation(db, task['id']) is not None
                    or Store._phone_screen_probe_handoff_operation(db, task['id']) is not None):
                raise Conflict('phone_screen_probe_task_already_bound')
            if json.loads(task['context']).get('remote_proxy'):
                raise Conflict('remote_proxy_requires_remote_control_protocol')
            cap = self.authority.api.resources._find(db, selection['capability_id'])
            if not cap['principal'].startswith('node:'):
                raise PermissionError('phone_screen_probe_original_adapter_required')
            node = self.authority.screen_share._current_node(cap['principal'][5:])
            expected = selection_for(payload['task_id'], payload['task_epoch'], operation,
                                     node.get('control_session_id'), cap['id'], selection['epoch'])
            if canonical(selection) != canonical(expected):
                raise PermissionError('phone_screen_probe_exact_read_only_workload_required')
            request = dict(submitted, mode='durable', session_id=node.get('control_session_id'),
                primary_session_id=node['session_id'], source_leader_epoch=task['leader_epoch'],
                created_at=now, parked_at=None, cancelled_at=None, settled_at=None, dispatch=None)
            row = dict(operation_id=operation, node_id=node['node_id'], request=request,
                       window_id=None, window_expires=None, closed_at=None, observation=None)
            self.probe._installed(db, row)
            rule = self._rule(row, node, now)
            request.update(expires_at=rule['expires_at'], owner_policy_sha256=digest(rule),
                           pools_sha256=self._pools(db, selection, rule['expires_at']))
            if db.execute('''SELECT COUNT(*) FROM phone_screen_probes WHERE node_id=?
                AND window_id IS NULL AND expires_at>?''', (node['node_id'], now)).fetchone()[0] >= 32:
                raise Conflict('phone_screen_probe_request_queue_full')
            db.execute('INSERT INTO phone_screen_probes(operation_id,node_id,request,fingerprint,expires_at) VALUES(?,?,?,?,?)',
                       (operation, node['node_id'], canonical(request), fingerprint, request['expires_at']))
            # The still-running worker must finish its own runtime before the
            # already-fenced Store update can transfer this exact task.
            return self.probe._view(db, row, now)

    def park_finished_worker(self, db, task, checkpoint, now):
        operation = Store._phone_screen_probe_handoff_operation(db, task['id'])
        if operation is None:
            return False
        row = self.probe.get(db, operation)
        request = row['request']
        if (request['parked_at'] is not None or request['actor'] != 'node:' + task['node']
                or request['task_epoch'] != task['epoch'] or request['source_leader_epoch'] != task['leader_epoch']):
            return False
        self._current_rule(db, row, now)
        manual = self._manual_unstarted(db, task, request['actor'], request['task_epoch'], checkpoint)
        if (row['window_id'] is not None or not (manual or self._quiescent(checkpoint))
                or not PhoneWorkspaceHandoffs._can_park(db, task)
                or self._pools(db, request['selection'], request['expires_at']) != request['pools_sha256']):
            raise Conflict('phone_screen_probe_quiescent_worker_checkpoint_required')
        request['parked_at'] = now
        request['manual_unstarted'] = manual
        checkpoint = dict(checkpoint, phone_screen_probe_handoff={
            'operation_id': operation, 'task_epoch': request['task_epoch'],
            'capability_id': request['selection']['capability_id'], 'state': 'waiting'})
        self._save(db, row)
        db.execute('UPDATE tasks SET status=?,node=NULL,deadline=NULL,checkpoint=? WHERE id=?',
                   (PHONE_WORKSPACE_WAIT, canonical(checkpoint), task['id']))
        return True

    def fence(self, db, row, now, *, dispatched=False):
        request = row['request']
        task = db.execute('SELECT * FROM tasks WHERE id=?', (request['task_id'],)).fetchone()
        checkpoint = json.loads(task['checkpoint']) if task else {}
        marker = checkpoint.pop('phone_screen_probe_handoff', {})
        quiescent = (self._manual_unstarted(db, task, request['actor'], request['task_epoch'], checkpoint)
                     if task and request.get('manual_unstarted') else self._quiescent(checkpoint))
        if (not self.supported or request['cancelled_at'] is not None or request['settled_at'] is not None
                or request['expires_at'] <= now or request['parked_at'] is None or not task
                or task['status'] != PHONE_WORKSPACE_WAIT or task['node'] is not None or task['deadline'] is not None
                or task['leader_epoch'] != request['source_leader_epoch']
                or marker != {'operation_id': row['operation_id'], 'task_epoch': request['task_epoch'],
                    'capability_id': request['selection']['capability_id'], 'state': 'waiting'}
                or Store._phone_screen_probe_handoff_operation(db, task['id']) != row['operation_id']
                or not quiescent):
            raise Conflict('phone_screen_probe_handoff_task_fenced')
        self._current_rule(db, row, now)
        if self._pools(db, request['selection'], request['expires_at']) != request['pools_sha256']:
            raise Conflict('phone_screen_probe_handoff_pool_contract_changed')
        leader = db.execute('SELECT * FROM leader').fetchone()
        if not leader['node'] or leader['deadline'] <= now:
            raise Conflict('stale_leader_epoch')
        if dispatched:
            dispatch = request.get('dispatch')
            if (not dispatch or dispatch['fence_epoch'] != task['epoch']
                    or dispatch['leader_epoch'] != leader['epoch'] or dispatch['window_id'] != row['window_id']):
                raise Conflict('phone_screen_probe_handoff_dispatch_fenced')
        return dict(task, node=request['actor'][5:]), min(request['expires_at'], leader['deadline']), leader['epoch']

    def materialize(self, db, row, window_id, now):
        # Called only by the authenticated original phone's onWorkStart route.
        fence = self.fence(db, row, now)
        request = row['request']
        _, cap = self._current_rule(db, row, now)
        expires = min(now + WINDOW_SECONDS, fence[1])
        db.execute('UPDATE phone_screen_probes SET window_id=?,sampled=?,window_expires=? WHERE operation_id=?',
                   (window_id, now, expires, row['operation_id']))
        def admission(unused_db, candidate):
            # These private Registry hooks are scoped to this exact persisted
            # callback; public grant requests still require live GUI presence.
            current = self.probe.get(db, row['operation_id'])
            self.fence(db, current, self.store.clock())
            if (candidate['id'] != cap['id'] or candidate['epoch'] != cap['epoch']
                    or current['window_id'] != window_id or current['closed_at'] is not None
                    or current['window_expires'] <= self.store.clock()):
                raise Conflict('phone_screen_probe_original_window_required')
            return expires
        registry = self.authority.api.resources
        selection = dict(request['selection'])
        grant_request = registry._request_grant_in_db(db, request['actor'], cap['id'], 'inspect', selection['scope'],
            request_id='phone-screen-probe-handoff-' + digest(row['operation_id']),
            reason='original owner-installed state-only screen-start probe', admission_check=admission)
        grant = registry._grant_in_db(db, registry.owner_principal, grant_request['id'], expires_seconds=expires - now,
                                     admission_check=admission)
        selection['grant_id'] = grant['id']
        metric = registry._observe_in_db(db, VERIFIER, cap['id'], METRIC, 1, 'observed',
            'authenticated original phone callback transport only', sample_time=now,
            evidence={'scope': selection['scope'], 'workload': selection['workload'], 'capture_verified': False},
            verification='verified', epoch=cap['epoch'], admission_check=admission)
        observation = {'observation_id': metric['id'], 'metric': METRIC, 'unit': 'observed',
                       'max_age_seconds': WINDOW_SECONDS}
        plan = self.authority.api.allocations._plan(
            {'target': cap['id'], 'selections': [dict(selection, observations=[observation])], 'route': []})
        request['dispatch'] = {'selection': selection, 'plan_sha256': digest(plan), 'leader_epoch': fence[2],
                               'fence_epoch': fence[0]['epoch'], 'window_id': window_id}
        self._save(db, row)
        db.execute('UPDATE phone_screen_probes SET observation=? WHERE operation_id=?',
                   (canonical(observation), row['operation_id']))
        self.authority.api.allocations._reserve_in_db(db, request['actor'], row['operation_id'], request['task_id'],
            request['task_epoch'], plan, WINDOW_SECONDS, task_fence=fence)

    @staticmethod
    def _original_allocation(row, allocation):
        request = row['request']
        dispatch = request.get('dispatch')
        return bool(dispatch and all(request[key] == allocation[key]
                    for key in ('operation_id', 'task_id', 'task_epoch', 'actor'))
                    and dispatch['leader_epoch'] == allocation['leader_epoch']
                    and dispatch['plan_sha256'] == digest(json.loads(allocation['plan'])))

    def admission_fence(self, db, allocation, now):
        row = self.probe.get(db, allocation['operation_id'])
        if not self.durable(row):
            return None
        if not self._original_allocation(row, allocation):
            raise PermissionError('phone_screen_probe_original_allocation_required')
        return self.fence(db, row, now, dispatched=True)

    def result_caller(self, db, actor, allocation):
        row = self.probe.get(db, allocation['operation_id'])
        if (not self.durable(row) or not self._original_allocation(row, allocation) or not actor.startswith('node:')):
            return False
        task = db.execute('SELECT * FROM tasks WHERE id=?', (row['request']['task_id'],)).fetchone()
        return self.store._task_is_live(db, task, node=actor[5:])

    def settled(self, db, operation, now):
        row = self.probe.get(db, operation)
        if not self.durable(row):
            return
        allocation = self.authority.api.allocations._allocation(db, operation)
        if not self._original_allocation(row, allocation):
            raise PermissionError('phone_screen_probe_original_allocation_required')
        request = row['request']
        request['settled_at'] = now
        self._save(db, row)
        task = db.execute('SELECT * FROM tasks WHERE id=?', (request['task_id'],)).fetchone()
        if (not task or request['cancelled_at'] is not None
                or task['status'] not in (PHONE_WORKSPACE_WAIT, 'paused')
                or task['status'] == 'paused' and task['paused_status'] != PHONE_WORKSPACE_WAIT):
            return
        checkpoint = json.loads(task['checkpoint'])
        marker = checkpoint.get('phone_screen_probe_handoff', {})
        if marker.get('operation_id') != operation:
            raise Conflict('phone_screen_probe_handoff_task_fenced')
        marker['state'] = 'completed'
        if request.get('manual_unstarted') and task['status'] == PHONE_WORKSPACE_WAIT:
            db.execute("UPDATE tasks SET status='completed',checkpoint=? WHERE id=?",
                       (canonical(checkpoint), task['id']))
            return
        column = 'paused_status' if task['status'] == 'paused' else 'status'
        db.execute('UPDATE tasks SET ' + column + "='pending',checkpoint=? WHERE id=?",
                   (canonical(checkpoint), task['id']))

    def view(self, db, row, now):
        request = row['request']
        allocation = db.execute('SELECT * FROM managed_allocations WHERE operation_id=?', (row['operation_id'],)).fetchone()
        if allocation:
            state = allocation['state'] if self._original_allocation(row, allocation) else 'allocation_conflict'
        elif request['cancelled_at'] is not None:
            state = 'cancelled'
        elif request['expires_at'] <= now:
            state = 'expired'
        elif row['window_id'] is not None:
            state = 'window_closed'
        else:
            task = db.execute('SELECT * FROM tasks WHERE id=?', (request['task_id'],)).fetchone()
            if request['parked_at'] is None:
                state = 'staged' if self.store._task_is_live(db, task, request['actor'][5:], request['task_epoch']) else 'stale'
            elif task and task['status'] == 'paused' and task['paused_status'] == PHONE_WORKSPACE_WAIT:
                state = 'paused'
            else:
                try:
                    # Waiting survives a Leader gap. A live Leader is required
                    # only when selecting/materializing the actual callback.
                    self._current_rule(db, row, now)
                    state = 'queued' if task and task['status'] == PHONE_WORKSPACE_WAIT else 'stale'
                except (PermissionError, OSError, ValueError):
                    state = 'owner_policy_unavailable'
        return {'handoff_format': HANDOFF_FORMAT, 'state': state,
                'source_leader_epoch': request['source_leader_epoch'], 'cancellation_requested': request['cancelled_at'] is not None}

    def cancel(self, actor, payload):
        if not isinstance(payload, dict) or set(payload) != {'operation_id'}:
            raise ValueError('phone_screen_probe_operation_required')
        operation = _identifier(payload['operation_id'], 'phone_screen_probe_operation')
        with self.authority.lock, self.store.transaction() as db:
            row = self.probe.get(db, operation)
            if (not self.durable(row) or actor not in (row['request']['actor'], self.authority.api.resources.owner_principal)):
                raise PermissionError('phone_screen_probe_original_worker_required')
            request, now = row['request'], self.store.clock()
            if request['cancelled_at'] is None:
                request['cancelled_at'] = now
                self._save(db, row)
                if row['window_id'] is not None:
                    db.execute('UPDATE phone_screen_probes SET closed_at=COALESCE(closed_at,?) WHERE operation_id=?', (now, operation))
                if request['parked_at'] is not None and request['settled_at'] is None:
                    db.execute("""UPDATE tasks SET status='needs_review',paused_status=NULL,paused_deadline=NULL,result=?
                        WHERE id=? AND (status=? OR (status='paused' AND paused_status=?))""",
                        ('phone_screen_probe_handoff_cancelled', request['task_id'], PHONE_WORKSPACE_WAIT, PHONE_WORKSPACE_WAIT))
            return self.probe._view(db, self.probe.get(db, operation), now)
