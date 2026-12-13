"""Original task mutation evidence in a pinned activated business ledger."""
from contextlib import closing
import json
import os
from pathlib import Path
import stat
import time

from .business_checkpoint import _read_snapshot
from .business_journal import canonical, digest
from .business_writer_activation import _inspect_activation, ledger_path
from .business_writer_grant import _expected
from .business_writer_handoff import _hash
from .business_writer_reservation import RESERVE, _validate, confirm_replica_mutation
from .business_writer_seal import _connect, _coverage, _identifier, _integer
from .store import Store


PAUSE = 'amita-business-task-pause/1'
CREATE = 'amita-business-task-create/1'
REPORT = 'amita-business-worker-report/1'
SESSION = 'amita-business-worker-session/1'
STARTED = 'amita-business-writer-started/1'
COMMITTED = 'amita-business-writer-commit/1'
NOT_EXECUTED = 'amita-business-writer-nonexecution/1'


def _identity(path):
    info = path.stat()
    if (path != path.resolve(strict=True) or not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise ValueError('business_writer_private_activated_file_required')
    return info.st_dev, info.st_ino


def _task_create(mutation):
    if (not isinstance(mutation, dict)
            or set(mutation) != {'format', 'task_id', 'request_id', 'input', 'required', 'context'}
            or mutation['format'] != CREATE
            or not all(_identifier(mutation[key]) for key in ('task_id', 'request_id'))
            or not isinstance(mutation['required'], list) or not isinstance(mutation['context'], dict)):
        raise ValueError('business_writer_task_create_invalid')
    mutation = json.loads(canonical(mutation))
    _, context = Store._task_content(mutation['input'], mutation['required'], mutation['context'])
    Store.session_scope(context)
    return mutation


def _worker_report(mutation):
    if (not isinstance(mutation, dict) or set(mutation) - {'native_task_sha256'} != {
            'format', 'task_id', 'update_id', 'node', 'epoch', 'checkpoint', 'result', 'status', 'notification_mode'}
            or ('native_task_sha256' in mutation and not _hash(mutation['native_task_sha256']))
            or mutation['format'] != REPORT
            or not all(_identifier(mutation[key]) for key in ('task_id', 'update_id', 'node'))
            or not _integer(mutation['epoch'], 1)
            or (mutation['checkpoint'] is not None and not isinstance(mutation['checkpoint'], dict))
            or (mutation['result'] is not None and not isinstance(mutation['result'], str))
            or mutation['status'] not in (None, 'completed', 'failed', 'waiting_auth', 'waiting_backend',
                                          'waiting_children', 'continuing', 'needs_review')
            or mutation['notification_mode'] not in ('private', 'channel')):
        raise ValueError('business_writer_worker_report_invalid')
    return json.loads(canonical(mutation))


def _reservation_binding(activation, transfer, reservation, mutation, local_holder):
    _validate(transfer, reservation)
    if (reservation['format'] != RESERVE or digest(mutation) != reservation['mutation_sha256']
            or reservation['grant']['owner'] != local_holder):
        raise ValueError('business_writer_reserved_task_binding_conflict')
    path = Path(activation['database'])
    receipt = activation['receipt']
    if (activation.get('format') != 'amita-business-writer-activation/1'
            or activation.get('scope') != 'replicated_sqlite_ledger' or path != ledger_path(path.parent, transfer)
            or not isinstance(receipt, dict) or not all(_integer(receipt.get(k), 1) for k in ('index', 'term'))
            or digest(_expected(transfer, receipt)[1]) != digest(receipt) or receipt['grant'] != reservation['grant']):
        raise ValueError('business_writer_local_activation_conflict')
    binding = dict(role=reservation['role'], group=reservation['group'], scope=reservation['scope'],
                   operation_id=reservation['operation_id'], grant=reservation['grant'],
                   activation_sha256=digest(activation), mutation_sha256=reservation['mutation_sha256'],
                   reservation_sha256=digest(reservation))
    return path, binding


def _binding(activation, transfer, reservation, mutation, local_holder):
    path, binding = _reservation_binding(activation, transfer, reservation, mutation, local_holder)
    if not _identifier(mutation['task_id']):
        raise ValueError('business_writer_reserved_task_binding_conflict')
    binding['task_id'] = mutation['task_id']
    if mutation['format'] == CREATE:
        binding['request_id'] = mutation['request_id']
    if mutation['format'] in (REPORT, SESSION):
        binding.update({key: mutation[key] for key in ('update_id', 'node', 'epoch')})
    if mutation['format'] == SESSION:
        binding.update(session_action=mutation['action'], task_scope=mutation['task_scope'])
    return path, binding


def _pin(db, path, activation, inode, *, historical=False):
    if _identity(path) != inode or digest(_inspect_activation(db, path, historical=historical)) != digest(activation):
        raise ValueError('business_writer_activated_file_changed')
    _, state, manifest, _, _ = _coverage(db)
    original = activation['original_position']
    if (state['authority'] != original['authority'] or state['incarnation'] != original['incarnation']
            or state['generation'] != original['generation'] + 1 or state['start'] != original['sealed_journal_head']
            or manifest['sha256'] != original['manifest_sha256']
            or not {'agent_actions', 'tasks'} <= set(manifest['tables'])):
        raise ValueError('business_writer_successor_journal_conflict')
    return manifest


def _keys(binding):
    namespace = digest([binding[k] for k in ('role', 'group', 'scope', 'operation_id')])
    return ('raft-start-' + namespace, 'raft-commit-' + namespace)


def _source(binding, inode):
    return dict(format='amita-business-writer-source-file/1', activation_sha256=binding['activation_sha256'],
                reservation_sha256=binding['reservation_sha256'], device=inode[0], inode=inode[1])


def _require_source(original_source, source):
    if digest(original_source) != digest(source):
        raise ValueError('business_writer_original_source_file_required')


def capture_task_pause_source(activation, transfer, reservation, task_id, *, local_holder):
    """Pin the original writer file when preparing the operation, before its first dispatch."""
    return _capture_source(activation, transfer, reservation, dict(format=PAUSE, task_id=task_id), local_holder)


def capture_task_create_source(activation, transfer, reservation, mutation, *, local_holder):
    """Pin the activated ledger for the exact original root task creation."""
    return _capture_source(activation, transfer, reservation, _task_create(mutation), local_holder)


def capture_worker_report_source(activation, transfer, reservation, mutation, *, local_holder):
    return _capture_source(activation, transfer, reservation, _worker_report(mutation), local_holder)


def _capture_source(activation, transfer, reservation, mutation, local_holder):
    path, binding = _binding(activation, transfer, reservation, mutation, local_holder)
    inode = _identity(path)
    with _read_snapshot(path) as db:
        _pin(db, path, activation, inode)
        if mutation['format'] in (CREATE, REPORT, SESSION):
            _existing(db, binding)
    return _source(binding, inode)


def _create_keys(binding):
    return tuple('raft-task-create-' + key + '-' + digest(binding[key]) for key in ('request_id', 'task_id'))


def _create_claim(binding):
    return dict(format='amita-business-task-create-identity/1', binding=binding)


def _report_key(binding):
    return 'raft-worker-report-' + digest([binding['node'], binding['update_id']])


def _check_report_identity(db, binding, started):
    row = db.execute('SELECT fingerprint,response FROM agent_actions WHERE id=?', (_report_key(binding),)).fetchone()
    if row is None and not started:
        return
    expected = dict(format='amita-business-worker-report-identity/1', binding=binding)
    if not started or row is None or tuple(row) != (digest(expected), canonical(expected)):
        raise ValueError('business_writer_worker_report_identity_conflict')


def _check_create_identity(db, binding, started):
    keys = _create_keys(binding)
    rows = db.execute('SELECT fingerprint,response FROM agent_actions WHERE id IN (?,?)', keys).fetchall()
    if started:
        claim = _create_claim(binding)
        fingerprint, response = digest(claim), canonical(claim)
        if len(rows) != len(keys) or any(row['fingerprint'] != fingerprint or row['response'] != response for row in rows):
            raise ValueError('business_writer_task_create_identity_conflict')
    elif rows or db.execute('SELECT 1 FROM tasks WHERE id=?', (binding['task_id'],)).fetchone():
        raise ValueError('business_writer_task_create_identity_conflict')


def _result(binding):
    if 'request_id' in binding:
        return dict(id=binding['task_id'], request_id=binding['request_id'], status='pending')
    if 'update_id' in binding:
        result = dict(id=binding['task_id'], update_id=binding['update_id'],
                      node=binding['node'], epoch=binding['epoch'], ok=True)
        if binding.get('session_action') == 'commit':
            result.update(saved=True, artifact_saved=True, scope=binding['task_scope'])
        if binding.get('session_action') == 'guard':
            result.update(saved=True, artifact_saved=False, scope=binding['task_scope'])
        return result
    return dict(id=binding['task_id'], status='paused')


def _existing(db, binding, *, expected_result=None):
    start_id, commit_id = _keys(binding)
    records = {}
    for row in db.execute('SELECT id,fingerprint,response FROM agent_actions WHERE id IN (?,?)', (start_id, commit_id)):
        value = json.loads(row['response'])
        if (not isinstance(value, dict) or value.get('binding') != binding or digest(value) != row['fingerprint']
                or value.get('format') not in ((STARTED, NOT_EXECUTED) if row['id'] == start_id else (COMMITTED,))):
            raise ValueError('business_writer_original_operation_conflict')
        records[row['id']] = value
    first = records.get(start_id)
    if 'request_id' in binding:
        _check_create_identity(db, binding, first is not None)
    if 'update_id' in binding:
        _check_report_identity(db, binding, first is not None)
    if first is not None and first['format'] == NOT_EXECUTED:
        source = first.get('source')
        if (commit_id in records or first.get('outcome') != 'not_executed' or not isinstance(source, dict)
                or not _integer(source.get('device')) or not _integer(source.get('inode'), 1)
                or source != _source(binding, (source['device'], source['inode']))):
            raise ValueError('business_writer_original_nonexecution_evidence_conflict')
        return dict(status='not_executed', receipt=first, evidence_sha256=digest(first))
    if commit_id in records:
        receipt = records[commit_id]
        if (start_id not in records or receipt.get('started_sha256') != digest(records[start_id])
                or receipt.get('outcome') != 'committed'
                or receipt.get('result') != (expected_result() if expected_result is not None else _result(binding))):
            raise ValueError('business_writer_original_commit_evidence_conflict')
        return dict(status='committed', receipt=receipt, evidence_sha256=digest(receipt))
    if start_id in records:
        return dict(status='unknown', operation_id=binding['operation_id'])
    return None


def _record(db, key, value):
    db.execute('INSERT INTO agent_actions(id,fingerprint,response) VALUES(?,?,?)',
               (key, digest(value), canonical(value)))


def inspect_task_pause(activation, transfer, reservation, task_id, *, local_holder, original_source=None):
    """Read the original local outcome; absence cannot establish nonexecution."""
    return _inspect(activation, transfer, reservation, dict(format=PAUSE, task_id=task_id),
                    local_holder, original_source)


def inspect_task_create(activation, transfer, reservation, mutation, *, local_holder, original_source):
    """Reconcile the original root task and request without contacting voters."""
    return _inspect(activation, transfer, reservation, _task_create(mutation), local_holder, original_source)


def inspect_worker_report(activation, transfer, reservation, mutation, *, local_holder, original_source):
    return _inspect(activation, transfer, reservation, _worker_report(mutation), local_holder, original_source)


def _inspect(activation, transfer, reservation, mutation, local_holder, original_source):
    path, binding = _binding(activation, transfer, reservation, mutation, local_holder)
    inode = _identity(path)
    if mutation['format'] != PAUSE or original_source is not None:
        _require_source(original_source, _source(binding, inode))
    with _read_snapshot(path) as db:
        _pin(db, path, activation, inode, historical=True)
        return _existing(db, binding) or dict(status='unknown', operation_id=binding['operation_id'])


def commit_task_pause(activation, transfer, reservation, task_id, *, local_holder,
                      voters, command_member, owner_token_file, timeout=15, original_source=None):
    """Confirm, claim once, then atomically pause and append the original outcome."""
    return _decide(activation, transfer, reservation, dict(format=PAUSE, task_id=task_id), local_holder=local_holder,
                   execute=True, original_source=original_source, voters=voters, command_member=command_member,
                   owner_token_file=owner_token_file, timeout=timeout)


def prevent_task_pause(activation, transfer, reservation, task_id, *, original_source, local_holder,
                       voters, command_member, owner_token_file, timeout=15):
    """Permanently exclude the original mutation if the pinned source has never started it."""
    return _decide(activation, transfer, reservation, dict(format=PAUSE, task_id=task_id), local_holder=local_holder,
                   execute=False, original_source=original_source, voters=voters, command_member=command_member,
                   owner_token_file=owner_token_file, timeout=timeout)


def commit_task_create(activation, transfer, reservation, mutation, *, local_holder, original_source,
                       voters, command_member, owner_token_file, timeout=15):
    """Admit the exact root task, then commit its row and receipt together."""
    return _decide(activation, transfer, reservation, _task_create(mutation), local_holder=local_holder,
                   execute=True, original_source=original_source, voters=voters, command_member=command_member,
                   owner_token_file=owner_token_file, timeout=timeout)


def prevent_task_create(activation, transfer, reservation, mutation, *, local_holder, original_source,
                        voters, command_member, owner_token_file, timeout=15):
    """Record that the original root task creation will never start on this ledger."""
    return _decide(activation, transfer, reservation, _task_create(mutation), local_holder=local_holder,
                   execute=False, original_source=original_source, voters=voters, command_member=command_member,
                   owner_token_file=owner_token_file, timeout=timeout)


def commit_worker_report(activation, transfer, reservation, mutation, *, local_holder, original_source,
                         voters, command_member, owner_token_file, timeout=15):
    return _decide(activation, transfer, reservation, _worker_report(mutation), local_holder=local_holder,
                   execute=True, original_source=original_source, voters=voters, command_member=command_member,
                   owner_token_file=owner_token_file, timeout=timeout)


def _require_core_task(db, task_id):
    # The full receiver's entrance/provider hooks need their own authenticated
    # dispatch and finalization. Keep those tasks out of the core report route.
    for table, where, parameters in (
            ('conversation_reply_policies', 'task_id=?', (task_id,)),
            ('entrance_events', 'task_id=?', (task_id,)),
            ('remote_delegations', 'parent_id=? OR child_id=?', (task_id, task_id))):
        if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                and db.execute('SELECT 1 FROM ' + table + ' WHERE ' + where, parameters).fetchone()):
            raise ValueError('business_writer_worker_report_entrance_requires_runtime')
    if (Store._phone_workspace_handoff_operation(db, task_id) is not None
            or Store._phone_screen_probe_handoff_operation(db, task_id) is not None):
        raise ValueError('business_writer_worker_report_phone_requires_runtime')


def _report_store(db, mutation):
    _require_core_task(db, mutation['task_id'])
    store = Store.__new__(Store)
    store.clock = time.time
    store.notification_policy = {'mode': mutation['notification_mode']}
    return store


def _apply(db, mutation, binding, manifest, session_payload=None, fresh=None):
    if mutation['format'] == PAUSE:
        return Store._control_task_in_db(db, binding['task_id'], 'pause', time.time)
    if mutation['format'] == SESSION:
        from .business_writer_worker_session import apply_session
        apply_session(db, mutation, session_payload, manifest, fresh)
        return _result(binding)
    if mutation['format'] == REPORT:
        store = _report_store(db, mutation)
        task = db.execute('SELECT * FROM tasks WHERE id=?', (binding['task_id'],)).fetchone()
        if task is None or json.loads(task['context']).get('remote_proxy'):
            raise ValueError('business_writer_worker_report_original_local_task_required')
        if 'native_task_sha256' in mutation:
            from .business_writer_worker_native import validate_native_report
            validate_native_report(db, task, mutation)
        if (task['parent_id'] is None and mutation['status'] not in (None, 'waiting_children', 'continuing')
                and 'outbox' not in manifest['tables']):
            raise ValueError('business_writer_worker_report_outbox_coverage_required')
        store._update_task_in_db(db, binding['task_id'], binding['node'], binding['epoch'],
                                 mutation['checkpoint'], mutation['result'], mutation['status'])
        # Enrolled Workers carry presence on their fenced checkpoints. Never
        # elect here or revive an expired Leader term with a delayed report.
        if (mutation['status'] is None and {'worker_claim_receipts', 'nodes', 'leader'} <= set(manifest['tables'])
                and db.execute('SELECT 1 FROM worker_claim_receipts WHERE node=? AND task_id=? AND task_epoch=?',
                               (binding['node'], binding['task_id'], binding['epoch'])).fetchone()):
            now = store.clock()
            db.execute('UPDATE nodes SET seen=? WHERE id=?', (now, binding['node']))
            db.execute('UPDATE leader SET deadline=? WHERE node=? AND epoch=? AND deadline>?',
                       (now + 90, binding['node'], task['leader_epoch'], now))
        return _result(binding)
    if db.execute('SELECT 1 FROM tasks WHERE id=?', (binding['task_id'],)).fetchone():
        raise ValueError('business_writer_task_create_identity_conflict')
    Store._insert_task_in_db(db, mutation['input'], mutation['required'], None, binding['task_id'],
                             mutation['context'], clock=time.time)
    return _result(binding)


def _decide(activation, transfer, reservation, mutation, *, local_holder, execute, original_source,
            voters, command_member, owner_token_file, timeout, session_payload=None):
    activation, transfer, reservation, mutation = json.loads(canonical([activation, transfer, reservation, mutation]))
    path, binding = _binding(activation, transfer, reservation, mutation, local_holder)
    inode = _identity(path)
    source = _source(binding, inode)
    if not execute or mutation['format'] != PAUSE or original_source is not None:
        _require_source(original_source, source)
    with _read_snapshot(path) as db:
        _pin(db, path, activation, inode, historical=True)
        previous = _existing(db, binding)
        if previous is not None:
            return previous
        _inspect_activation(db, path)
        if mutation['format'] == SESSION:
            from .business_writer_worker_session import check_session
            # Stream and verify immutable chunks before reserving or taking
            # the write lock. Recheck assignment, scope and count at promotion.
            check_session(db, mutation, session_payload)
    admission = confirm_replica_mutation(transfer, reservation, voters, command_member=command_member,
                                         owner_token_file=owner_token_file, timeout=timeout)
    if (admission['status'] != 'reservation_confirmed' or admission['receipt'] != activation['receipt']
            or admission['replica_writer_reservation'] != binding['operation_id']):
        raise ValueError('business_writer_current_reservation_required')
    observation = dict(binding=binding, reservation_receipt=admission['command_receipt'],
                       barrier=admission['barrier'], members=admission['members'])
    fresh = {}
    start_id, commit_id = _keys(binding)
    with closing(_connect(path, readonly=False)) as db, db:
        db.execute('PRAGMA recursive_triggers=ON')
        db.execute('BEGIN IMMEDIATE')
        manifest = _pin(db, path, activation, inode)
        previous = _existing(db, binding)
        if previous is not None:
            return previous
        if mutation['format'] == CREATE:
            claim = _create_claim(binding)
            for key in _create_keys(binding):
                _record(db, key, claim)
        if mutation['format'] in (REPORT, SESSION):
            claim = dict(format='amita-business-worker-report-identity/1', binding=binding)
            _record(db, _report_key(binding), claim)
            # The core report is entirely transactional. Keep its start with
            # the state and result, so a rejected lease or report rolls back all.
            db.execute('SAVEPOINT worker_report')
            try:
                result = _apply(db, mutation, binding, manifest, session_payload, fresh)
            except ValueError:
                db.execute('ROLLBACK TO worker_report')
                db.execute('RELEASE worker_report')
                receipt = dict(observation, format=NOT_EXECUTED, source=source, outcome='not_executed')
                _record(db, start_id, receipt)
            else:
                db.execute('RELEASE worker_report')
                started = dict(observation, format=STARTED)
                _record(db, start_id, started)
                receipt = dict(format=COMMITTED, binding=binding, started_sha256=digest(started),
                               outcome='committed', result=result)
                _record(db, commit_id, receipt)
        elif execute:
            started = dict(observation, format=STARTED)
            _record(db, start_id, started)
            db.commit()
            # Only the caller that inserted the durable start may execute.
            db.execute('BEGIN IMMEDIATE')
            _pin(db, path, activation, inode)
            result = _apply(db, mutation, binding, manifest)
            receipt = dict(format=COMMITTED, binding=binding, started_sha256=digest(started), outcome='committed', result=result)
            _record(db, commit_id, receipt)
        else:
            # The same unique key permanently excludes a subsequent start.
            receipt = dict(observation, format=NOT_EXECUTED, source=source, outcome='not_executed')
            _record(db, start_id, receipt)
        db.commit()
    if _identity(path) != inode:
        raise ValueError('business_writer_activated_file_changed')
    # A read-back can confirm the mutation, never grant another native steer.
    return dict(status=receipt['outcome'], receipt=receipt, evidence_sha256=digest(receipt),
                **(fresh if receipt['outcome'] == 'committed' else {}))
