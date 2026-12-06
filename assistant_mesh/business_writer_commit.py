"""Atomic, local-only task-pause evidence in a pinned activated business ledger."""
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
from .business_writer_reservation import RESERVE, _validate, confirm_replica_mutation
from .business_writer_seal import _connect, _coverage, _identifier, _integer
from .store import Store


PAUSE = 'amita-business-task-pause/1'
STARTED = 'amita-business-writer-started/1'
COMMITTED = 'amita-business-writer-commit/1'
NOT_EXECUTED = 'amita-business-writer-nonexecution/1'


def _identity(path):
    info = path.stat()
    if (path != path.resolve(strict=True) or not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise ValueError('business_writer_private_activated_file_required')
    return info.st_dev, info.st_ino


def _binding(activation, transfer, reservation, task_id, local_holder):
    _validate(transfer, reservation)
    if (reservation['format'] != RESERVE or not _identifier(task_id)
            or digest(dict(format=PAUSE, task_id=task_id)) != reservation['mutation_sha256']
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
                   operation_id=reservation['operation_id'], grant=reservation['grant'], task_id=task_id,
                   activation_sha256=digest(activation), mutation_sha256=reservation['mutation_sha256'],
                   reservation_sha256=digest(reservation))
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
    path, binding = _binding(activation, transfer, reservation, task_id, local_holder)
    inode = _identity(path)
    with _read_snapshot(path) as db:
        _pin(db, path, activation, inode)
    return _source(binding, inode)


def _existing(db, binding):
    start_id, commit_id = _keys(binding)
    records = {}
    for row in db.execute('SELECT id,fingerprint,response FROM agent_actions WHERE id IN (?,?)', (start_id, commit_id)):
        value = json.loads(row['response'])
        if (not isinstance(value, dict) or value.get('binding') != binding or digest(value) != row['fingerprint']
                or value.get('format') not in ((STARTED, NOT_EXECUTED) if row['id'] == start_id else (COMMITTED,))):
            raise ValueError('business_writer_original_operation_conflict')
        records[row['id']] = value
    first = records.get(start_id)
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
                or receipt.get('result') != dict(id=binding['task_id'], status='paused')):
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
    path, binding = _binding(activation, transfer, reservation, task_id, local_holder)
    inode = _identity(path)
    if original_source is not None:
        _require_source(original_source, _source(binding, inode))
    with _read_snapshot(path) as db:
        _pin(db, path, activation, inode, historical=True)
        return _existing(db, binding) or dict(status='unknown', operation_id=binding['operation_id'])


def commit_task_pause(activation, transfer, reservation, task_id, *, local_holder,
                      voters, command_member, owner_token_file, timeout=15, original_source=None):
    """Confirm, claim once, then atomically pause and append the original outcome."""
    return _decide_task_pause(activation, transfer, reservation, task_id, local_holder=local_holder, execute=True,
                              original_source=original_source, voters=voters, command_member=command_member,
                              owner_token_file=owner_token_file, timeout=timeout)


def prevent_task_pause(activation, transfer, reservation, task_id, *, original_source, local_holder,
                       voters, command_member, owner_token_file, timeout=15):
    """Permanently exclude the original mutation if the pinned source has never started it."""
    return _decide_task_pause(activation, transfer, reservation, task_id, local_holder=local_holder, execute=False,
                              original_source=original_source, voters=voters, command_member=command_member,
                              owner_token_file=owner_token_file, timeout=timeout)


def _decide_task_pause(activation, transfer, reservation, task_id, *, local_holder, execute, original_source,
                       voters, command_member, owner_token_file, timeout):
    activation, transfer, reservation = json.loads(canonical([activation, transfer, reservation]))
    path, binding = _binding(activation, transfer, reservation, task_id, local_holder)
    inode = _identity(path)
    source = _source(binding, inode)
    if not execute or original_source is not None:
        _require_source(original_source, source)
    with _read_snapshot(path) as db:
        _pin(db, path, activation, inode, historical=True)
        previous = _existing(db, binding)
        if previous is not None:
            return previous
        _inspect_activation(db, path)
    admission = confirm_replica_mutation(transfer, reservation, voters, command_member=command_member,
                                         owner_token_file=owner_token_file, timeout=timeout)
    if (admission['status'] != 'reservation_confirmed' or admission['receipt'] != activation['receipt']
            or admission['replica_writer_reservation'] != binding['operation_id']):
        raise ValueError('business_writer_current_reservation_required')
    observation = dict(binding=binding, reservation_receipt=admission['command_receipt'],
                       barrier=admission['barrier'], members=admission['members'])
    start_id, commit_id = _keys(binding)
    with closing(_connect(path, readonly=False)) as db, db:
        db.execute('PRAGMA recursive_triggers=ON')
        db.execute('BEGIN IMMEDIATE')
        _pin(db, path, activation, inode)
        previous = _existing(db, binding)
        if previous is not None:
            return previous
        if execute:
            started = dict(observation, format=STARTED)
            _record(db, start_id, started)
            db.commit()
            # Only the caller that inserted the durable start may execute.
            db.execute('BEGIN IMMEDIATE')
            _pin(db, path, activation, inode)
            result = Store._control_task_in_db(db, task_id, 'pause', time.time)
            receipt = dict(format=COMMITTED, binding=binding, started_sha256=digest(started), outcome='committed', result=result)
            _record(db, commit_id, receipt)
        else:
            # The same unique key permanently excludes a subsequent start.
            receipt = dict(observation, format=NOT_EXECUTED, source=source, outcome='not_executed')
            _record(db, start_id, receipt)
        db.commit()
    if _identity(path) != inode:
        raise ValueError('business_writer_activated_file_changed')
    return dict(status=receipt['outcome'], receipt=receipt, evidence_sha256=digest(receipt))
