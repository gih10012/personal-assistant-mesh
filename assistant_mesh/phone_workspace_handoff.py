"""A bounded phone assignment can take ownership of a quiescent Mesh task."""
import hashlib
import json

from . import operation_isolation, store as ledger
from .config import private_json
from .ingress import _identifier
from .phone_workspace import ASSIGNMENT_KEY, MAX_PER_PULL
from .resources import _json
from .store import Conflict


FORMAT = 'amita-phone-workspace-handoff/1'
HANDOFF = '/v1/phone/workspace/handoff'
CANCEL = HANDOFF + '/cancel'
MAX_WAIT_SECONDS = 86400
KEY = getattr(ledger, 'PHONE_WORKSPACE_HANDOFF_KEY', None)
TASK_KEY = getattr(ledger, 'PHONE_WORKSPACE_HANDOFF_TASK_KEY', None)
PHONE_WORKSPACE_WAIT = getattr(ledger, 'PHONE_WORKSPACE_WAIT', None)


def _digest(value):
    return hashlib.sha256(_json(value, 'phone_workspace_handoff').encode('utf8')).hexdigest()


class PhoneWorkspaceHandoffs:
    def __init__(self, workspace):
        self.workspace, self.authority = workspace, workspace.authority
        self.store = self.authority.store
        self.path = workspace.path.with_name('workspace-handoff-owner.json')
        registry, allocations = self.authority.api.resources, self.authority.api.allocations
        self.supported = (
            KEY is not None and getattr(self.store, '_phone_workspace_wait_version', None) == 1
            and all(callable(getattr(registry, method, None))
                    for method in ('_observe_in_db', '_request_grant_in_db', '_grant_in_db'))
            and callable(getattr(allocations, '_reserve_in_db', None)))
        if self.supported:
            with self.store.transaction() as db:
                db.execute('''CREATE TABLE IF NOT EXISTS phone_workspace_handoffs(
                    operation_id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
                    node_id TEXT NOT NULL, expires_at REAL NOT NULL,
                    waiting INTEGER NOT NULL, active INTEGER NOT NULL, assignment TEXT NOT NULL)''')
                db.execute('CREATE INDEX IF NOT EXISTS phone_workspace_waiting ON phone_workspace_handoffs(node_id,waiting,expires_at)')
                db.execute('CREATE INDEX IF NOT EXISTS phone_workspace_task ON phone_workspace_handoffs(task_id,active)')

    def get(self, db, operation):
        if self.supported:
            row = db.execute('SELECT assignment FROM phone_workspace_handoffs WHERE operation_id=?', (operation,)).fetchone()
            if row is not None:
                return json.loads(row['assignment'])
        # Retain earlier queued receipts. They cannot materialize without the
        # newer pool/window contract and its durable table row.
        return self.store._meta(db, KEY + operation) if KEY is not None else None

    def _save(self, db, assignment):
        active = assignment['cancelled_at'] is None and assignment.get('settled_at') is None
        db.execute('''INSERT INTO phone_workspace_handoffs VALUES(?,?,?,?,?,?,?)
                      ON CONFLICT(operation_id) DO UPDATE SET waiting=excluded.waiting,
                      active=excluded.active,assignment=excluded.assignment''',
                   (assignment['operation_id'], assignment['task_id'], assignment['node_id'], assignment['expires_at'],
                    int(active and assignment.get('dispatch') is None), int(active), _json(assignment, 'phone_workspace_handoff')))

    def _policy(self, node):
        try:
            policy = private_json(self.path)
        except (OSError, ValueError) as error:
            raise PermissionError('phone_workspace_handoff_owner_policy_required') from error
        if (not isinstance(policy, dict) or set(policy) != {'format', 'node_id', 'session_id', 'operations'}
                or policy['format'] != FORMAT or policy['node_id'] != node['node_id']
                or policy['session_id'] != node['session_id'] or not isinstance(policy['operations'], list)
                or len(policy['operations']) > 32):
            raise PermissionError('phone_workspace_handoff_owner_policy_required')
        return policy

    def _rule(self, assignment, now):
        # A current private owner file can withdraw this exact operation.
        selection = assignment['selection']
        node = self.workspace._installed_node(selection['capability_id'])
        policy = self._policy(node)
        rules = [rule for rule in policy['operations'] if isinstance(rule, dict)
                 and rule.get('operation_id') == assignment['operation_id']]
        expected = {key: assignment[key] for key in ('operation_id', 'task_id', 'actor')}
        expected.update(action=selection['action'], path=selection['workload']['path'],
                        workload_sha256=_digest(selection['workload']))
        if (len(rules) != 1 or set(rules[0]) != set(expected) | {'expires_at'}
                or any(rules[0][key] != value for key, value in expected.items())
                or type(rules[0]['expires_at']) is not int or not now < rules[0]['expires_at'] <= now + MAX_WAIT_SECONDS):
            raise PermissionError('phone_workspace_handoff_owner_policy_required')
        return node, _digest(rules[0]), rules[0]['expires_at']

    def _current_rule(self, assignment, now):
        node, digest, _ = self._rule(assignment, now)
        if digest != assignment['owner_policy_sha256'] or node['session_id'] != assignment['session_id']:
            raise PermissionError('phone_workspace_handoff_owner_policy_changed')
        return node

    @staticmethod
    def _native_quiescent(checkpoint):
        intent = checkpoint.get('native_execution_intent') or {}
        goal = checkpoint.get('goal') or {}
        return (not operation_isolation.native_work_unsettled(checkpoint)
                and (not intent or intent.get('settled') is True) and goal.get('status') != 'active')

    @staticmethod
    def _can_park(db, task):
        task_id = task['id']
        return not (db.execute("""SELECT 1 FROM managed_allocations WHERE task_id=?
                    AND state NOT IN ('completed','cancelled','expired') LIMIT 1""", (task_id,)).fetchone()
                    or db.execute("""SELECT 1 FROM tasks WHERE parent_id=?
                    AND status NOT IN ('completed','failed') LIMIT 1""", (task_id,)).fetchone()
                    or db.execute("""SELECT 1 FROM interactions WHERE task_id=? AND epoch=?
                    AND answer IS NULL LIMIT 1""", (task_id, task['epoch'])).fetchone()
                    or db.execute("""SELECT 1 FROM steering WHERE task_id=? AND epoch=?
                    AND state<>'submitted' LIMIT 1""", (task_id, task['epoch'])).fetchone())

    def _park(self, db, assignment, task, checkpoint, now):
        assignment['parked_at'] = now
        checkpoint = dict(checkpoint, phone_workspace_handoff={
            'operation_id': assignment['operation_id'], 'task_epoch': assignment['task_epoch'],
            'capability_id': assignment['selection']['capability_id'], 'state': 'waiting'})
        self._save(db, assignment)
        db.execute("""UPDATE tasks SET status=?,node=NULL,deadline=NULL,checkpoint=?
                      WHERE id=?""", (PHONE_WORKSPACE_WAIT, json.dumps(checkpoint), task['id']))

    def assign(self, actor, payload):
        if not self.supported:
            raise Conflict('phone_workspace_handoff_receiver_upgrade_required')
        if (not actor.startswith('node:') or not isinstance(payload, dict)
                or set(payload) != {'operation_id', 'task_id', 'task_epoch', 'selection'}):
            raise PermissionError('phone_workspace_original_worker_required')
        selection = self.workspace._selection(payload, require_grant=False)
        operation = _identifier(payload['operation_id'], 'phone_workspace_operation')
        submitted = dict(payload, actor=actor)
        fingerprint = _digest(submitted)
        with self.authority.lock, self.store.transaction() as db:
            now = self.store.clock()
            assignment = self.get(db, operation)
            if assignment is not None:
                self._caller(assignment, actor, owner=False)
                if assignment['fingerprint'] != fingerprint:
                    raise Conflict('phone_workspace_handoff_content_changed')
                return self._view(db, assignment, now)
            if (self.store._meta(db, ASSIGNMENT_KEY + operation) is not None
                    or self.authority.api.allocations._screen_probe_bound(db, operation)
                    or db.execute('SELECT 1 FROM managed_allocations WHERE operation_id=?', (operation,)).fetchone()):
                raise Conflict('phone_workspace_operation_already_bound')
            task, _, leader_epoch = self.authority.api.allocations._task(
                db, actor, payload['task_id'], payload['task_epoch'], now)
            if (self.store._phone_workspace_handoff_operation(db, task['id']) is not None
                    or ledger.Store._phone_screen_probe_handoff_operation(db, task['id']) is not None):
                raise Conflict('phone_workspace_task_already_bound')
            if json.loads(task['context']).get('remote_proxy'):
                raise Conflict('remote_proxy_requires_remote_control_protocol')
            node = self.workspace._installed_node(selection['capability_id'])
            self.workspace.validate_dispatch(db, node, payload, selection)
            _, policy_digest, expiry = self._rule(submitted, now)
            waiting = self._waiting(db, node)
            if len(waiting) >= 32:
                raise Conflict('phone_workspace_assignment_queue_full')
            assignment = dict(submitted, fingerprint=fingerprint, owner_policy_sha256=policy_digest,
                              node_id=node['node_id'], session_id=node['session_id'], expires_at=expiry,
                              source_leader_epoch=leader_epoch, created_at=now, parked_at=None, cancelled_at=None,
                              pools_sha256=self._pools(db, selection, expiry), dispatch=None)
            self._save(db, assignment)
            checkpoint = json.loads(task['checkpoint'])
            if self._native_quiescent(checkpoint) and self._can_park(db, task):
                self._park(db, assignment, task, checkpoint, now)
            return self._view(db, assignment, now)

    def park_finished_worker(self, db, task, checkpoint, now):
        """Called only by the already fenced and native-validated task update."""
        operation = self.store._phone_workspace_handoff_operation(db, task['id'])
        if operation is None:
            return False
        assignment = self.get(db, operation)
        if (assignment['cancelled_at'] is not None or assignment['parked_at'] is not None
                or assignment['actor'] != 'node:' + task['node'] or assignment['task_epoch'] != task['epoch']
                or assignment['source_leader_epoch'] != task['leader_epoch']
                or not self._native_quiescent(checkpoint) or not self._can_park(db, task)):
            return False
        try:
            self._current_rule(assignment, now)
        except (PermissionError, OSError, ValueError):
            return False
        self._park(db, assignment, task, checkpoint, now)
        return True

    def _caller(self, assignment, actor, *, owner=True):
        if assignment is None or (actor != assignment['actor'] and (
                not owner or actor != self.authority.api.resources.owner_principal)):
            raise PermissionError('phone_workspace_original_worker_required')

    @staticmethod
    def _task(db, assignment):
        return db.execute('SELECT * FROM tasks WHERE id=?', (assignment['task_id'],)).fetchone()

    def _state(self, db, assignment, now):
        allocation = db.execute('SELECT * FROM managed_allocations WHERE operation_id=?',
                                (assignment['operation_id'],)).fetchone()
        if allocation is not None:
            return allocation['state'] if self._original_allocation(assignment, allocation) else 'allocation_conflict'
        if assignment['cancelled_at'] is not None:
            return 'cancelled'
        if assignment['expires_at'] <= now:
            return 'expired'
        if 'pools_sha256' not in assignment or 'dispatch' not in assignment:
            return 'receiver_upgrade_required'
        task = self._task(db, assignment)
        if not task:
            return 'stale'
        if assignment['parked_at'] is not None:
            if task['status'] == 'paused' and task['paused_status'] == PHONE_WORKSPACE_WAIT:
                return 'paused'
            if task['status'] == PHONE_WORKSPACE_WAIT and task['node'] is None and task['deadline'] is None:
                try:
                    self._current_rule(assignment, now)
                except (PermissionError, OSError, ValueError):
                    return 'owner_policy_unavailable'
                return 'queued'
            return 'stale'
        return 'staged' if self.store._task_is_live(db, task, assignment['actor'][5:], assignment['task_epoch']) else 'stale'

    def _view(self, db, assignment, now):
        return {'format': FORMAT, 'operation_id': assignment['operation_id'], 'task_id': assignment['task_id'],
                'task_epoch': assignment['task_epoch'], 'source_leader_epoch': assignment['source_leader_epoch'],
                'capability_id': assignment['selection']['capability_id'], 'state': self._state(db, assignment, now),
                'expires_at': assignment['expires_at'], 'cancellation_requested': assignment['cancelled_at'] is not None,
                'execution_authorized': False}

    def status(self, actor, payload):
        operation = self._operation(payload)
        with self.store.transaction() as db:
            assignment = self.get(db, operation)
            self._caller(assignment, actor)
            return self._view(db, assignment, self.store.clock())

    @staticmethod
    def _operation(payload):
        if not isinstance(payload, dict) or set(payload) != {'operation_id'}:
            raise ValueError('phone_workspace_operation_required')
        return _identifier(payload['operation_id'], 'phone_workspace_operation')

    def _pools(self, db, selection, expires):
        """Retain existing owner capacity; never renew it on a phone's behalf."""
        allocations = self.authority.api.allocations
        bindings = db.execute('''SELECT * FROM capability_pool_bindings WHERE capability_id=?
                                 ORDER BY pool_id,dimension''', (selection['capability_id'],)).fetchall()
        if not bindings:
            raise Conflict('capability_pool_binding_required')
        contract = []
        for binding in bindings:
            pool = allocations._pool(db, binding['pool_id'])
            allocations._pool_live(pool, self.store.clock())
            if (binding['capability_epoch'] != selection['epoch'] or binding['pool_epoch'] != pool['epoch']
                    or pool['deadline'] < expires or binding['new_spend_minor'] != 0):
                raise Conflict('phone_workspace_handoff_pool_contract_required')
            contract.append({'binding': dict(binding), 'dimensions': json.loads(pool['dimensions'])})
        return _digest(contract)

    def _waiting(self, db, node):
        return [row['operation_id'] for row in db.execute('''SELECT operation_id FROM phone_workspace_handoffs
            WHERE node_id=? AND waiting=1 AND expires_at>? ORDER BY expires_at,operation_id LIMIT 33''',
            (node['node_id'], self.store.clock()))]

    def _fence(self, db, assignment, now, dispatch=None):
        task = self._task(db, assignment)
        if (assignment['cancelled_at'] is not None or assignment['expires_at'] <= now
                or assignment['parked_at'] is None or not task or task['status'] != PHONE_WORKSPACE_WAIT
                or task['node'] is not None or task['deadline'] is not None
                or task['leader_epoch'] != assignment['source_leader_epoch']
                or self.store._phone_workspace_handoff_operation(db, task['id']) != assignment['operation_id']
                or not self._native_quiescent(json.loads(task['checkpoint']))):
            raise Conflict('phone_workspace_handoff_task_fenced')
        self._current_rule(assignment, now)
        if self._pools(db, assignment['selection'], assignment['expires_at']) != assignment['pools_sha256']:
            raise Conflict('phone_workspace_handoff_pool_contract_changed')
        leader = db.execute('SELECT * FROM leader').fetchone()
        if not leader['node'] or leader['deadline'] <= now:
            raise Conflict('stale_leader_epoch')
        if dispatch is not None and (task['epoch'] != dispatch['fence_epoch']
                                     or leader['epoch'] != dispatch['leader_epoch']):
            raise Conflict('phone_workspace_handoff_dispatch_fenced')
        # The allocation retains the original caller, without reviving its lease.
        return dict(task, node=assignment['actor'][5:]), min(assignment['expires_at'], leader['deadline']), leader['epoch']

    @staticmethod
    def _original_allocation(assignment, allocation):
        dispatch = assignment.get('dispatch')
        return bool(dispatch and all(assignment[key] == allocation[key]
                    for key in ('operation_id', 'task_id', 'task_epoch', 'actor'))
                    and dispatch['leader_epoch'] == allocation['leader_epoch']
                    and dispatch['plan_sha256'] == _digest(json.loads(allocation['plan'])))

    def validate_allocation(self, db, node, allocation, *, admit=False):
        assignment = self.get(db, allocation['operation_id'])
        if (assignment is None or not self._original_allocation(assignment, allocation)
                or assignment['session_id'] != self.workspace.owner_session(node)['session_id']
                or assignment['node_id'] != node['node_id']):
            raise PermissionError('phone_workspace_original_handoff_required')
        if admit:
            selection, = json.loads(allocation['plan'])['selections']
            self.workspace.validate_dispatch(db, self.workspace.owner_session(node), allocation, selection,
                                             operation_id=allocation['operation_id'])
            if not node.get('_workspace_scheduled'):
                raise PermissionError('phone_workspace_scheduled_handoff_required')
            self.admission_fence(db, allocation, self.store.clock())
            registry = self.authority.api.resources
            self.authority.api.allocations._authorize(db, allocation['actor'],
                registry._find(db, selection['capability_id']), selection, self.store.clock())

    def admission_fence(self, db, allocation, now):
        assignment = self.get(db, allocation['operation_id'])
        if assignment is None or not self._original_allocation(assignment, allocation):
            raise PermissionError('phone_workspace_original_handoff_required')
        fence = self._fence(db, assignment, now, assignment['dispatch'])
        node = self._current_rule(assignment, now)
        session = self.workspace.scheduled_presence(db, node, live=True, capability=self.workspace.identity(node))
        if session.get('window_id') != assignment['dispatch']['window_id']:
            raise Conflict('phone_workspace_original_scheduled_window_required')
        return fence

    def result_caller(self, db, actor, allocation):
        """A later valid claim may consume the same task's completed result."""
        assignment = self.get(db, allocation['operation_id'])
        if (assignment is None or not self._original_allocation(assignment, allocation)
                or not actor.startswith('node:')):
            return False
        task = self._task(db, assignment)
        return self.store._task_is_live(db, task, node=actor[5:])

    def materialize(self, node):
        if not self.supported or not node.get('_workspace_scheduled'):
            return
        owner = self.workspace.owner_session(node)
        with self.store.transaction() as db:
            waiting = self._waiting(db, owner)
        materialized = 0
        for operation in waiting:
            try:
                # Presence, policy, observation, grant and reservation share one
                # transaction. A failed capacity/admission check leaves no grant.
                with self.store.transaction() as db:
                    now = self.store.clock()
                    assignment = self.get(db, operation)
                    if assignment is None or assignment.get('dispatch') is not None:
                        continue
                    fence = self._fence(db, assignment, now)
                    identity = self.workspace.identity(node)
                    session = self.authority._presence(db, node, live=True, capability=identity)
                    selection = assignment['selection']
                    self.workspace.validate_dispatch(db, owner, assignment, selection)
                    selection = dict(selection, scope=dict(selection['scope'], operation_id=operation))
                    registry = self.authority.api.resources
                    request_id = 'phone-workspace-handoff-' + _digest(operation)
                    request = registry._request_grant_in_db(db, assignment['actor'], identity, selection['action'],
                                                          selection['scope'], request_id=request_id,
                                                          reason='original owner-installed phone workspace handoff')
                    grant = registry._grant_in_db(db, registry.owner_principal, request['id'],
                                                 expires_seconds=min(session['expires'], fence[1]) - now)
                    selection['grant_id'] = grant['id']
                    observation = self.workspace._observe_sample(selection, session['sampled'],
                                                                  self.workspace._scheduled_ttl(), db=db)
                    plan = self.authority.api.allocations._plan(
                        {'target': identity, 'selections': [dict(selection, observations=[observation])]})
                    self.authority.api.allocations._reserve_in_db(db, assignment['actor'], operation,
                        assignment['task_id'], assignment['task_epoch'], plan, task_fence=fence)
                    assignment['dispatch'] = {'plan_sha256': _digest(plan), 'leader_epoch': fence[2],
                                              'fence_epoch': fence[0]['epoch'], 'window_id': session['window_id']}
                    self._save(db, assignment)
                    materialized += 1
                    if materialized >= MAX_PER_PULL:
                        break
            except (Conflict, PermissionError, ValueError):
                # No replacement operation or refreshed receipt is synthesized.
                continue

    def settled(self, db, operation, now):
        assignment = self.get(db, operation)
        if assignment is None:
            return
        task = self._task(db, assignment)
        if (not task or assignment['cancelled_at'] is not None
                or task['status'] not in (PHONE_WORKSPACE_WAIT, 'paused')):
            return
        if task['status'] == 'paused' and task['paused_status'] != PHONE_WORKSPACE_WAIT:
            return
        checkpoint = json.loads(task['checkpoint'])
        checkpoint['phone_workspace_handoff']['state'] = 'completed'
        assignment['settled_at'] = now
        self._save(db, assignment)
        if task['status'] == 'paused':
            db.execute("UPDATE tasks SET paused_status='pending',checkpoint=? WHERE id=?",
                       (json.dumps(checkpoint), task['id']))
        else:
            db.execute("UPDATE tasks SET status='pending',checkpoint=? WHERE id=?", (json.dumps(checkpoint), task['id']))
        db.execute('DELETE FROM meta WHERE key=?', (TASK_KEY + task['id'],))

    def cancel(self, actor, payload):
        if not self.supported:
            raise Conflict('phone_workspace_handoff_receiver_upgrade_required')
        operation = self._operation(payload)
        with self.store.transaction() as db:
            now = self.store.clock()
            assignment = self.get(db, operation)
            self._caller(assignment, actor)
            if assignment['cancelled_at'] is None:
                assignment['cancelled_at'] = now
                self._save(db, assignment)
                if assignment['parked_at'] is not None:
                    db.execute("""UPDATE tasks SET status='needs_review',paused_status=NULL,paused_deadline=NULL,
                                  result=? WHERE id=? AND (status=? OR (status='paused' AND paused_status=?))""",
                               ('phone_workspace_handoff_cancelled', assignment['task_id'],
                                PHONE_WORKSPACE_WAIT, PHONE_WORKSPACE_WAIT))
            return self._view(db, assignment, now)
