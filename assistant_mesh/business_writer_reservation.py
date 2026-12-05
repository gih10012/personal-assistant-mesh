"""Confirm the Raft side of an original replica-writer mutation on two voters."""
from concurrent.futures import ThreadPoolExecutor
import time

from .business_journal import digest
from .business_writer_grant import _client_set, _confirm, _request
from .business_writer_handoff import TRANSFER, _hash
from .business_writer_seal import _identifier, _integer
from .worker import Client


RESERVE = 'amita-replica-writer-reserve/1'
SETTLE = 'amita-replica-writer-settle/1'
FORMATS = {RESERVE: 'amita-replica-writer-reservation-receipt/1',
           SETTLE: 'amita-replica-writer-settlement-receipt/1'}
RESERVE_FIELDS = {'format', 'operation_id', 'role', 'group', 'scope', 'grant', 'mutation_sha256'}
SETTLE_FIELDS = {'reservation_operation_id', 'outcome', 'evidence_sha256'}


def _validate(transfer, command):
    if (not isinstance(transfer, dict) or transfer.get('format') != TRANSFER
            or not _identifier(transfer.get('operation_id')) or not _hash(transfer.get('checkpoint_sha256'))
            or not isinstance(transfer.get('checkpoint'), dict) or not _hash(transfer['checkpoint'].get('retained_effects_sha256'))
            or not isinstance(command, dict) or command.get('format') not in (RESERVE, SETTLE)):
        raise ValueError('business_writer_mutation_request_invalid')
    settlement = command['format'] == SETTLE
    if (set(command) != (RESERVE_FIELDS | SETTLE_FIELDS if settlement else RESERVE_FIELDS)
            or transfer.get('role') != 'replica_writer' or command['role'] != 'replica_writer'
            or any(not _identifier(command[k]) or command[k] != transfer.get(k) for k in ('group', 'scope'))
            or not _identifier(command['operation_id']) or command['operation_id'] == transfer.get('operation_id')
            or not _hash(command['mutation_sha256'])):
        raise ValueError('business_writer_mutation_request_invalid')
    grant = command['grant']
    if (not isinstance(grant, dict) or set(grant) != {'owner', 'epoch', 'head'}
            or not _identifier(grant['owner']) or grant['owner'] != transfer.get('next_owner')
            or not _integer(grant['epoch'], 1) or grant['epoch'] != transfer.get('next_epoch')
            or not isinstance(grant['head'], dict) or set(grant['head']) != {'index', 'sha256'}
            or not _integer(grant['head']['index'], 1) or grant['head']['sha256'] != digest(transfer)):
        raise ValueError('business_writer_mutation_grant_invalid')
    if settlement and (not _identifier(command['reservation_operation_id'])
                       or command['reservation_operation_id'] in (command['operation_id'], transfer['operation_id'])
                       or command['outcome'] not in ('committed', 'not_executed') or not _hash(command['evidence_sha256'])):
        raise ValueError('business_writer_settlement_evidence_invalid')


def _matches(command, row):
    if not isinstance(row, dict) or not all(_integer(row.get(k), 1) for k in ('index', 'term')):
        return False
    expected = dict(command, format=FORMATS[command['format']], status='applied', index=row['index'],
                    term=row['term'], request_sha256=digest(command))
    return row == expected and digest(row) == digest(expected)


def _proof(command, status, transfer, barrier):
    receipts = status['receipts']
    row = receipts.get(command['operation_id'])
    if (not _matches(command, row) or transfer['grant'] != command['grant']
            or not transfer['index'] < row['index'] < barrier['index']
            or not transfer['term'] <= row['term'] <= barrier['term']
            or 'replica_writer_reservation' not in status):
        return None
    active = status['replica_writer_reservation']
    proof = dict(command_receipt=row, replica_writer_reservation=active)
    if command['format'] == RESERVE:
        if active != command['operation_id']:
            return None
    else:
        original = {k: command[k] for k in RESERVE_FIELDS}
        original.update(format=RESERVE, operation_id=command['reservation_operation_id'])
        reserved = receipts.get(original['operation_id'])
        if (not _matches(original, reserved) or not transfer['index'] < reserved['index'] < row['index']
                or not transfer['term'] <= reserved['term'] <= row['term'] or active == original['operation_id']
                or (active is not None and not _identifier(active))):
            return None
        proof['reservation_receipt'] = reserved
        if active is not None:
            # Another mutation may have reserved after this settlement. Its
            # current projection must also agree on the witnessing members.
            successor = receipts.get(active)
            if not isinstance(successor, dict) or not _hash(successor.get('mutation_sha256')):
                return None
            next_command = dict(original, operation_id=active, mutation_sha256=successor['mutation_sha256'])
            if (not _matches(next_command, successor) or not row['index'] < successor['index'] <= status['applied']
                    or not row['term'] <= successor['term'] <= status['term']):
                return None
            proof['active_reservation_receipt'] = successor
    return proof


def confirm_replica_mutation(transfer, command, voters, *, command_member, owner_token_file, timeout=15):
    """Submit a caller-persisted command and confirm its current projection on a fresh majority.

    Use operator credentials for barriers/status. Only the selected command entrance receives the
    owner credential. A confirmation of a reserve still needs original-operation SQLite deduplication.
    """
    _validate(transfer, command)
    clients = _client_set(voters)
    if type(command_member) is not int or command_member not in clients:
        raise ValueError('business_writer_command_member_invalid')
    entrance = next(v for v in voters['voters'] if v['member'] == command_member)
    owner = None
    cutoff = time.monotonic() + timeout
    oid = command['operation_id']
    unconfirmed = 'business_writer_mutation_unconfirmed:' + oid

    def recorded(member):
        view = _request(transfer, member, clients[member], cutoff, 'receipt', operation_id=oid)
        return isinstance(view, dict) and _matches(command, view.get('receipt'))

    # Observe a committed original before proposing the new barrier. A lost
    # submit response may already have committed, including on another voter.
    with ThreadPoolExecutor(max_workers=len(clients)) as workers:
        while time.monotonic() < cutoff:
            if any(workers.map(recorded, clients)):
                break
            if owner is None:
                owner = Client(dict(entrance, token_file=owner_token_file))
            else:
                time.sleep(min(0.35, max(0, cutoff - time.monotonic())))
            _request(transfer, command_member, owner, cutoff, 'propose', proposal=command)
        else:
            raise ValueError(unconfirmed)

    proof = _confirm(transfer, clients, max(0, cutoff - time.monotonic()), command_digest=digest(command),
                     extra_observation=lambda status, grant, barrier: _proof(command, status, grant, barrier),
                     unconfirmed=unconfirmed)
    return dict(proof, status='reservation_confirmed' if command['format'] == RESERVE else 'settlement_confirmed')
