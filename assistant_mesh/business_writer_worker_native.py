"""One explicitly pinned independent Codex turn and its original coordination calls."""
import json
from queue import Empty

from .business_checkpoint import _read_snapshot
from .business_journal import digest
from .business_writer_commit import SESSION
from .business_writer_handoff import _hash
from .business_writer_seal import _identifier, _integer
from .business_writer_worker_claim import _pin_claim
from .worker_claim_receipts import parse_claim

AGENT = '/v1/agent/action'
STEERING = '/v1/steering'
ENQUEUE = '/v1/activated-task/steer'


def native_digest(task):
    context, required = task['context'], task['required']
    return digest([task['id'], task['input'], json.loads(required) if isinstance(required, str) else required,
                   json.loads(context) if isinstance(context, str) else context])


def eligible(db, row, expected):
    from .operation_isolation import _raw
    return (row['epoch'] == 0 and row['attempts'] == 0 and row['parent_id'] is None
            and not json.loads(row['checkpoint']) and native_digest(row) == expected
            and json.loads(row['context']) == {'session_scope': row['scope']}
            and _raw(db, row['id']) is None
            and not db.execute('SELECT 1 FROM tasks WHERE (scope=? AND id<>?) OR parent_id=?',
                               (row['scope'], row['id'], row['id'])).fetchone()
            and not db.execute('SELECT 1 FROM native_sessions WHERE scope=?', (row['scope'],)).fetchone()
            and not db.execute('SELECT 1 FROM sessions WHERE scope=?', (row['scope'],)).fetchone())


def coordination_id(claim_id, action, payload):
    # Operators must be able to read and settle an enqueue whose first reply
    # vanished without knowing the private Worker claim or resending the text.
    if action == 'enqueue':
        return payload.get('id')
    return 'worker-call-' + digest([claim_id, action, payload.get('id', payload.get('call_id'))])


def coordinate_request(route, request, node):
    if set(request) != {'id', 'epoch', 'operation_id', 'update_id', 'claim_id', 'native_task_sha256',
                        'task_scope', 'action', 'payload'}:
        raise ValueError('activated_worker_coordination_request_required')
    action, payload = request['action'], request['payload']
    parse_claim(request['claim_id'])
    fields = {'children': {'call_id'}, 'peek': set(), 'take': {'id'}, 'ack': {'id', 'state'},
              'enqueue': {'id', 'text'}}
    if (not isinstance(payload, dict) or not isinstance(action, str) or action not in fields or set(payload) != fields[action]
            or route != {'children': AGENT, 'enqueue': ENQUEUE}.get(action, STEERING)
            or not _identifier(request['id']) or not _integer(request['epoch'], 1)
            or not _hash(request['native_task_sha256']) or not isinstance(request['task_scope'], str)
            or request['operation_id'] != request['update_id']
            or request['update_id'] != coordination_id(request['claim_id'], action, payload)
            or ('id' in payload and not _identifier(payload['id']))
            or ('text' in payload and (not isinstance(payload['text'], str) or not payload['text'].strip()
                or len(payload['text'].encode('utf8')) > 32768))
            or ('call_id' in payload and (not isinstance(payload['call_id'], str)
                or not payload['call_id'].startswith(request['id'] + ':') or len(payload['call_id']) > 256))
            or (action == 'ack' and payload['state'] not in ('submitted', 'unknown'))):
        raise ValueError('activated_worker_coordination_identity_required')
    return dict(format=SESSION, node=node, task_id=request['id'], coordination_route=route,
                payload_sha256=digest(payload), **{k: request[k] for k in (
                    'action', 'task_scope', 'claim_id', 'epoch', 'update_id', 'native_task_sha256')})


def operator_request(admission, request):
    if (set(request) != {'activation_sha256', 'id', 'epoch', 'request_id', 'text'}
            or request['activation_sha256'] != digest(admission.authority[0])
            or not _integer(request['epoch'], 1) or not _identifier(request['id'])
            or not _identifier(request['request_id'])):
        raise ValueError('activated_worker_steering_identity_required')
    with _read_snapshot(admission.database) as db:
        _pin_claim(db, admission.database, admission.authority[0], admission.inode)
        rows = db.execute('SELECT r.node,r.claim_id,t.scope FROM tasks t JOIN worker_claim_receipts r '
                          'ON t.id=r.task_id AND t.epoch=r.task_epoch AND t.node=r.node '
                          'WHERE t.id=? AND t.epoch=?', (request['id'], request['epoch'])).fetchall()
    if len(rows) != 1 or rows[0]['node'] not in admission.native_tasks:
        raise PermissionError('activated_worker_steering_assignment_required')
    node, claim, scope = rows[0]
    payload = dict(id=request['request_id'], text=request['text'])
    key = coordination_id(claim, 'enqueue', payload)
    return node, dict(id=request['id'], epoch=request['epoch'], operation_id=key, update_id=key, claim_id=claim,
                      task_scope=scope, action='enqueue', native_task_sha256=admission.native_tasks[node], payload=payload)


def peek_steering(admission, mutation, payload):
    from .business_writer_worker_session import _selected
    with _read_snapshot(admission.database) as db:
        _pin_claim(db, admission.database, admission.authority[0], admission.inode)
        _selected(db, mutation, payload)
        row = db.execute("SELECT id FROM steering WHERE task_id=? AND epoch=? AND state='pending' "
                         "ORDER BY rowid LIMIT 1", (mutation['task_id'], mutation['epoch'])).fetchone()
        return dict(pending=row['id'] if row else None, claim_id=mutation['claim_id'])


def coordinate(db, store, mutation, payload, manifest):
    if 'steering' not in manifest['tables']:
        raise ValueError('activated_worker_steering_not_replicated')
    task, node, epoch = (mutation[k] for k in ('task_id', 'node', 'epoch'))
    action = mutation['action']
    if action == 'enqueue':
        return store.steer(task, payload['text'], payload['id'])
    if action == 'children':
        return store.agent_action(task, node, epoch, payload['call_id'], 'children', {})
    if action == 'take':
        result = store.poll_steering(task, node, epoch)
        event = result['steering']
        if not event or event['id'] != payload['id'] or event['state'] != 'pending':
            raise ValueError('activated_worker_steering_changed')
        return result
    if (action != 'ack' or not db.execute(
            "SELECT 1 FROM steering WHERE id=? AND task_id=? AND epoch=? AND state='submitting'",
            (payload['id'], task, epoch)).fetchone()):
        raise ValueError('activated_worker_steering_original_submission_required')
    return store.poll_steering(task, node, epoch, payload['id'], payload['state'])


def validate_native_report(db, task, report):
    if native_digest(task) != report['native_task_sha256']:
        raise ValueError('activated_worker_native_task_binding_required')
    state = report['checkpoint'] or {}
    if report['status'] != 'completed' and state.get('side_effect_started', True) is True:
        return
    # The terminal update may clear the effect guard only for the original
    # turn already promoted by the fenced session protocol. A worker report
    # alone is not evidence of a complete artifact or a closed native process.
    row = db.execute("SELECT state FROM native_sessions WHERE scope=? AND node=? AND harness='codex' "
                     "AND artifact=?", (task['scope'], report['node'],
                                       digest([task['id'], report['epoch'], 'codex']))).fetchone()
    saved = json.loads(row['state']) if row else {}
    lifecycle = saved.get('native_lifecycle')
    if (state.get('side_effect_started') is not False or saved.get('side_effect_started') is not False
            or not isinstance(lifecycle, dict) or lifecycle.get('settled') is not True
            or lifecycle.get('runtime_closed') is not True or lifecycle.get('outcome') != 'terminal'
            or lifecycle.get('goal_managed') is not False or lifecycle.get('goal') is not None
            or lifecycle.get('thread_id') != saved.get('thread_id')
            or lifecycle.get('turn_ids') != [saved.get('turn_id')]
            or lifecycle.get('completed_turn_ids') != [saved.get('turn_id')]
            or state.get('native_lifecycle') != lifecycle or state.get('goal') is not None
            or state.get('native_execution_intent') != saved.get('native_execution_intent')
            or (saved.get('native_execution_intent') or {}).get('settled') is not True):
        raise ValueError('activated_worker_native_artifact_unconfirmed')


def install_single_turn(worker):
    config = worker.config
    codex = config.get('codex')
    policy = config.get('activated_worker')
    if (not isinstance(policy, dict) or not _hash(policy.get('native_task_sha256'))
            or policy.get('codex_sessions') is not True):
        raise ValueError('activated_worker_native_history_and_coordination_unavailable')
    if (not isinstance(codex, dict) or config.get('pi') or config.get('codex_accounts')
            or codex.get('goal') or codex.get('native_transport') != 'unix'
            or codex.get('sandbox') != 'read-only' or codex.get('approval_policy') != 'never'):
        raise ValueError('activated_worker_single_turn_configuration_required')
    original = worker.open_backend
    worker.open_backend = lambda: SingleTurn(worker, original())


class SingleTurn:
    """Seal the owned single-turn process before Worker saves or clears its guard."""

    def __init__(self, worker, agent):
        self.worker, self.agent = worker, agent
        self.sealed = False

    def __getattr__(self, name):
        return getattr(self.agent, name)

    def __enter__(self):
        self.agent.__enter__()
        if (self.agent.transport_name != 'unix' or not self.agent._socket_owner_verified
                or getattr(self.agent, 'managed', None)):
            self.agent.close()
            raise ValueError('activated_worker_owned_runtime_required')
        return self

    def __exit__(self, *args):
        if not self.sealed:
            return self.agent.__exit__(*args)

    def finish(self, **options):
        agent = self.agent
        answer = agent.finish(**options)
        lifecycle = agent.native_lifecycle
        late_replies = []
        if (lifecycle.get('goal_managed') or lifecycle.get('controller_enabled') is not True
                or not agent._goal_quiescence_barrier(late_replies) or late_replies
                or lifecycle.get('goal_managed') or lifecycle.get('goal') is not None
                or lifecycle.get('thread_id') != agent.thread_id or lifecycle.get('quiescent') is not True
                or lifecycle.get('turn_ids') != [agent.turn_id] or lifecycle.get('completed_turn_ids') != [agent.turn_id]):
            raise ValueError('activated_worker_single_turn_unsettled')
        self.rollout = agent.native_rollout()
        self.final_goal = agent.goal()
        if (self.final_goal is not None or agent.deferred or agent._held_host_requests or agent.rpc_depth
                or agent._rpc_pending or agent._pending_goal_input is not None):
            raise ValueError('activated_worker_single_turn_unsettled')
        agent.close()
        agent.reader.join(timeout=5)
        if (agent.reader.is_alive() or agent.process.poll() != 0 or agent._native_cleanup_forced
                or agent._reader_forced_close):
            raise ValueError('activated_worker_native_close_unconfirmed')
        try:
            eof = agent.events.get_nowait()
        except Empty:
            eof = None
        if eof != {'eof': True} or not agent.events.empty():
            raise ValueError('activated_worker_native_late_event')
        self.sealed = True
        lifecycle.update(runtime_closed=True, settled=True, outcome='terminal')
        self.worker.current['checkpoint']['native_lifecycle'] = dict(lifecycle)
        return answer

    def native_rollout(self):
        if not self.sealed:
            raise ValueError('activated_worker_native_close_unconfirmed')
        return self.rollout

    def seal_native_lifecycle(self, *, plain=False):
        # The single-turn adapter checked the owning process and reader EOF
        # during finish(). Do not consume EOF twice on a plain-turn Worker.
        if (plain is not True or not self.sealed
                or self.agent.native_lifecycle.get('runtime_closed') is not True
                or self.agent.native_lifecycle.get('settled') is not True):
            raise ValueError('activated_worker_native_close_unconfirmed')

    def goal(self):
        if not self.sealed:
            raise ValueError('activated_worker_native_close_unconfirmed')
        return self.final_goal
