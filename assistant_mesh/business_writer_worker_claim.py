"""Worker claims on a pinned activated ledger."""
from contextlib import closing
import json
import sqlite3
import time

from .business_checkpoint import _read_snapshot
from .business_journal import canonical, digest
from .business_writer_activation import _inspect_activation
from .business_writer_commit import (
    COMMITTED, STARTED, _binding, _existing, _identity, _keys, _pin, _record, _require_core_task,
    _require_source, _reservation_binding, _source,
)
from .business_writer_http import task_authority
from .business_writer_handoff import _hash
from .business_writer_reservation import SETTLE, confirm_replica_mutation
from .business_writer_seal import _connect, _identifier, _integer
from .store import Store
from .worker_claim_receipts import (
    CLAIM, FORMAT, NEW_ID_WINDOW, RECEIPT, TABLE, _task_digest, confirm, parse_claim, read_receipt, record_receipt,
)


MUTATION = 'amita-business-worker-claim/1'
PENDING = 'amita-business-worker-claim-pending/1'
HTTP_FORMAT = 'amita-business-writer-http-worker-claim/1'
SETTLEMENT_FORMAT = 'amita-business-writer-http-worker-claim-settlement/1'
SETTLE_ROUTE = '/v1/worker-claim/settle'


def validate_worker(node, capabilities):
    if (not _identifier(node) or len(node) > 100 or not isinstance(capabilities, list) or len(capabilities) > 64
            or not all(_identifier(item) for item in capabilities) or len(set(capabilities)) != len(capabilities)):
        raise ValueError('business_writer_worker_claim_capabilities_invalid')


def _claim_binding(activation, transfer, reservation, mutation, local_holder):
    if not isinstance(mutation, dict) or mutation.get('format') not in (MUTATION, PENDING):
        raise ValueError('business_writer_worker_claim_invalid')
    _, task_digest = parse_claim(mutation.get('claim_id'))
    exact = task_digest is not None
    fields = {'format', 'claim_id', 'worker_node', 'capabilities'}
    if 'native_task_sha256' in mutation:
        if (mutation['format'] != PENDING or not _hash(mutation['native_task_sha256'])):
            raise ValueError('activated_worker_native_task_binding_required')
        fields.add('native_task_sha256')
    if exact:
        fields.update(('task_id', 'source_epoch'))
    if (set(mutation) != fields or (not exact and mutation['format'] != PENDING)
            or (exact and (not _integer(mutation['source_epoch']) or not _integer(mutation['source_epoch'] + 1, 1)))):
        raise ValueError('business_writer_worker_claim_invalid')
    validate_worker(mutation['worker_node'], mutation['capabilities'])
    if ((exact and task_digest != _task_digest(mutation['task_id']))
            or reservation.get('operation_id') != mutation['claim_id']):
        raise ValueError('business_writer_worker_claim_original_identity_required')
    bind = _binding if exact else _reservation_binding
    path, binding = bind(activation, transfer, reservation, mutation, local_holder)
    if exact:
        binding['source_epoch'] = mutation['source_epoch']
    if mutation['format'] == PENDING:
        binding['pending_only'] = True
    if 'native_task_sha256' in mutation:
        binding['native_task_sha256'] = mutation['native_task_sha256']
    return path, dict(binding, claim_id=mutation['claim_id'], worker_node=mutation['worker_node'])


def _pin_claim(db, path, activation, inode, *, historical=False):
    manifest = _pin(db, path, activation, inode, historical=historical)
    if not {TABLE, 'nodes', 'leader', 'outbox'} <= set(manifest['tables']):
        raise ValueError('business_writer_worker_claim_state_not_replicated')
    return manifest


def _prior_claim(db, binding):
    receipt = read_receipt(db, binding['worker_node'], binding['claim_id'])
    if receipt is not None and (receipt['task_id'], receipt['task_epoch']) == (None, 0):
        if _existing(db, binding) is not None:
            raise ValueError('business_writer_worker_claim_receipt_conflict')
        return dict(status='admission_closed', receipt=receipt)
    if receipt is not None and (receipt['task_id'], receipt['task_epoch']) != (None, None):
        if (not _identifier(receipt['task_id']) or not _integer(receipt['task_epoch'], 1)
                or ('task_id' in binding and (receipt['task_id'], receipt['task_epoch']) != (
                    binding['task_id'], binding['source_epoch'] + 1))):
            raise ValueError('business_writer_worker_claim_receipt_binding_conflict')
    prior = _existing(db, binding, expected_result=lambda: receipt)
    if prior is not None:
        if (prior['status'] == 'committed') != (receipt is not None):
            raise ValueError('business_writer_worker_claim_receipt_conflict')
        if prior['status'] == 'committed':
            return dict(status='committed', receipt=receipt, evidence_sha256=prior['evidence_sha256'])
        return dict(status='unknown')
    # A receipt replicated from the former writer remains readable under its
    # exact request. It supplies no proof of a new Raft-reserved mutation.
    return dict(status='recorded', receipt=receipt) if receipt is not None else None


def capture_worker_claim_source(activation, transfer, reservation, mutation, *, local_holder):
    """Pin the original private writer file before submitting a claim."""
    path, binding = _claim_binding(activation, transfer, reservation, mutation, local_holder)
    inode = _identity(path)
    with _read_snapshot(path) as db:
        _pin_claim(db, path, activation, inode)
        _prior_claim(db, binding)
    return _source(binding, inode)


def inspect_worker_claim(activation, transfer, reservation, mutation, *, local_holder, original_source):
    """Read only the original outcome, including its retained unknown state."""
    path, binding = _claim_binding(activation, transfer, reservation, mutation, local_holder)
    inode = _identity(path)
    _require_source(original_source, _source(binding, inode))
    with _read_snapshot(path) as db:
        _pin_claim(db, path, activation, inode, historical=True)
        return _prior_claim(db, binding) or dict(status='unknown')


def confirm_worker_claim(response, *, claim_id, worker_node, task_id, source_epoch):
    """A fresh, exact assignment may start work. Read-back is evidence only."""
    task = confirm(response, claim_id)
    if (response.get('status') != 'committed' or not _hash(response.get('evidence_sha256'))
            or response.get('worker_node') != worker_node or response.get('task_id') != task_id
            or not _integer(source_epoch) or type(response.get('source_epoch')) is not int
            or response['source_epoch'] != source_epoch
            or (task is not None and (task['id'], task['node'], task['epoch']) != (
                task_id, worker_node, source_epoch + 1))):
        raise ValueError('business_writer_worker_claim_original_assignment_unconfirmed')
    return task


def _pending_tasks(db, binding):
    # A poll never resumes an expired execution or leases work whose report
    # would require a different receiver. Store applies the normal capability,
    # Leader, native-session and resource checks in this same transaction.
    query = "SELECT * FROM tasks WHERE status='pending'"
    args = ()
    if 'task_id' in binding:
        query += ' AND id=? AND epoch=?'
        args = binding['task_id'], binding['source_epoch']
    for row in db.execute(query, args):
        if not _identifier(row['id']) or json.loads(row['context']).get('remote_proxy'):
            continue
        if 'native_task_sha256' in binding:
            from .business_writer_worker_native import eligible
            if not eligible(db, row, binding['native_task_sha256']):
                continue
        try:
            _require_core_task(db, row['id'])
        except ValueError:
            continue
        yield row['id']


def _claim_in_db(db, binding, capabilities, issued_at):
    task = None
    now = time.time()
    if binding.get('pending_only'):
        task_ids = tuple(_pending_tasks(db, binding))
    else:
        row = db.execute('SELECT epoch FROM tasks WHERE id=?', (binding['task_id'],)).fetchone()
        task_ids = (binding['task_id'],) if row is not None and row['epoch'] == binding['source_epoch'] else ()
    if (task_ids or 'task_id' not in binding) and abs(now - issued_at) <= NEW_ID_WINDOW:
        # The authenticated submission counts as fresh presence only for
        # the capabilities explicitly fixed by the owner.
        store = Store.__new__(Store)
        store.clock = time.time
        store.notification_policy = {'mode': 'private'}
        node = binding['worker_node']
        store._heartbeat_in_db(db, node, capabilities)
        store._elect_in_db(db)
        task = store._claim_in_db(db, node, task_ids=task_ids)
        if task is not None and (task['node'] != node or task['id'] not in task_ids
                or ('source_epoch' in binding and task['epoch'] != binding['source_epoch'] + 1)):
            raise ValueError('business_writer_worker_claim_selection_unconfirmed')
    return task, record_receipt(db, binding['worker_node'], binding['claim_id'], task, now)


def commit_worker_claim(activation, transfer, reservation, mutation, *, local_holder, original_source,
                        voters, command_member, owner_token_file, timeout=15):
    """Confirm current majority admission, then assign and commit the receipt once."""
    activation, transfer, reservation, mutation = json.loads(canonical([activation, transfer, reservation, mutation]))
    path, binding = _claim_binding(activation, transfer, reservation, mutation, local_holder)
    inode = _identity(path)
    _require_source(original_source, _source(binding, inode))
    issued_at, _ = parse_claim(binding['claim_id'])
    with _read_snapshot(path) as db:
        _pin_claim(db, path, activation, inode, historical=True)
        prior = _prior_claim(db, binding)
        if prior is not None:
            return prior
        _inspect_activation(db, path)
        if abs(time.time() - issued_at) > NEW_ID_WINDOW:
            raise ValueError('business_writer_worker_claim_admission_expired')
    admission = confirm_replica_mutation(transfer, reservation, voters, command_member=command_member,
                                         owner_token_file=owner_token_file, timeout=timeout)
    if (admission['status'] != 'reservation_confirmed' or admission['receipt'] != activation['receipt']
            or admission['replica_writer_reservation'] != binding['claim_id']):
        raise ValueError('business_writer_current_reservation_required')
    started = dict(format=STARTED, binding=binding, reservation_receipt=admission['command_receipt'],
                   barrier=admission['barrier'], members=admission['members'])
    start_id, commit_id = _keys(binding)
    with closing(_connect(path, readonly=False)) as db, db:
        db.execute('PRAGMA recursive_triggers=ON')
        db.execute('BEGIN IMMEDIATE')
        _pin_claim(db, path, activation, inode)
        prior = _prior_claim(db, binding)
        if prior is not None:
            return prior
        _record(db, start_id, started)
        db.commit()
        # Only the caller that inserted the durable start can assign work.
        db.execute('BEGIN IMMEDIATE')
        _pin_claim(db, path, activation, inode)
        task, receipt = _claim_in_db(db, binding, mutation['capabilities'], issued_at)
        evidence = dict(format=COMMITTED, binding=binding, started_sha256=digest(started),
                        outcome='committed', result=receipt)
        _record(db, commit_id, evidence)
        db.commit()
    if _identity(path) != inode:
        raise ValueError('business_writer_activated_file_changed')
    result = dict(status='committed', receipt=receipt, evidence_sha256=digest(evidence))
    if task is None or task['deadline'] > time.time():
        result['task'] = task
    return result


class ActivatedWorkerClaim:
    def __init__(self, config, guard, *, authority=None):
        if (set(guard) != {'format', 'startup_policy', 'reservation', 'original_source',
                           'command_member', 'owner_token_file', 'claim'} or guard['format'] != HTTP_FORMAT):
            raise ValueError('business_writer_worker_claim_guard_invalid')
        activation, transfer, holder, self.admission = authority or task_authority(config, guard)
        claim = guard['claim']
        if authority is None and isinstance(claim, dict) and claim.get('format') == PENDING:
            raise ValueError('business_writer_worker_claim_guard_invalid')
        reservation = guard['reservation']
        _, binding = _claim_binding(activation, transfer, reservation, claim, holder)
        self.payload = {key: binding[key] for key in ('claim_id', 'task_id', 'source_epoch', 'native_task_sha256')
                        if key in binding}
        self.identity = dict(self.payload, worker_node=binding['worker_node'])
        if sum(peer.get('role') == 'worker' and peer.get('node') == binding['worker_node']
               for peer in config['peers']) != 1:
            raise ValueError('business_writer_worker_claim_peer_required')
        self.operation = activation, transfer, reservation, claim
        self.source = dict(local_holder=holder, original_source=guard['original_source'])
        self.previous = inspect_worker_claim(*self.operation, **self.source)

    def dispatch(self, method, route, payload, peer):
        if (method != 'POST' or route not in (CLAIM, RECEIPT, SETTLE_ROUTE)
                or peer.get('role') != 'worker' or peer.get('node') != self.identity['worker_node']):
            raise PermissionError('business_writer_worker_claim_route_not_authorized')
        if (digest(payload) != digest(self.payload if route == CLAIM else {'claim_id': self.identity['claim_id']})):
            raise ValueError('business_writer_worker_claim_original_identity_required')
        if route == SETTLE_ROUTE:
            return self.settle()
        response = dict(self.identity, format=FORMAT, task=None, replayed=False, receipt=None)
        try:
            result = (commit_worker_claim(*self.operation, **self.source, **self.admission) if route == CLAIM
                      else inspect_worker_claim(*self.operation, **self.source))
        except (OSError, sqlite3.Error, ValueError) as error:
            reason = ('majority_reservation_unconfirmed'
                      if str(error) == 'business_writer_mutation_unconfirmed:' + self.identity['claim_id']
                      else 'activated_ledger_operation_unavailable')
            return dict(response, status='unknown', reason=reason)
        response['replayed'] = 'task' not in result and result.get('receipt') is not None
        response.update(result)
        return response

    def settle(self):
        activation, transfer, reservation, _ = self.operation
        settlement_id = 'worker-claim-settle-' + digest([reservation[key] for key in (
            'role', 'group', 'scope', 'operation_id')])
        response = dict(self.identity, format=SETTLEMENT_FORMAT, settlement_operation_id=settlement_id)
        try:
            outcome = inspect_worker_claim(*self.operation, **self.source)
            if outcome['status'] != 'committed':
                return dict(response, status='unknown', reason='original_outcome_unconfirmed')
            command = dict(reservation, format=SETTLE, operation_id=settlement_id,
                           reservation_operation_id=reservation['operation_id'], outcome='committed',
                           evidence_sha256=outcome['evidence_sha256'])
            confirmed = confirm_replica_mutation(transfer, command, **self.admission)
            if confirmed['status'] != 'settlement_confirmed' or confirmed['receipt'] != activation['receipt']:
                raise ValueError('business_writer_current_settlement_required')
        except (OSError, sqlite3.Error, ValueError):
            return dict(response, status='unknown', reason='majority_settlement_unconfirmed')
        return dict(response, status='settled', outcome='committed', receipt=confirmed['command_receipt'])
