"""Persist exact intents before reserving a mutation on an activated ledger."""

import fcntl
import os
from pathlib import Path
import sqlite3

from .business_checkpoint import _read_snapshot
from .business_journal import digest
from .business_writer_commit import CREATE, _identity, _pin, _task_create, capture_task_create_source
from .business_writer_http import ActivatedTaskMutation, CREATE_FORMAT, task_authority
from .business_writer_reservation import RESERVE
from .business_writer_seal import _identifier
from .config import private_json
from .enrollment import _private_directory
from .phone_owner import atomic_private


INTAKE_FORMAT = 'amita-business-writer-http-task-intake/1'
INTAKE_ROUTES = ('/v1/tasks', '/v1/task/status', '/v1/task/settle')
IDENTIFIERS = {'id', 'request_id', 'operation_id'}
CONTENT = {'input', 'required', 'context'}


class ActivatedAdmission:
    def __init__(self, config, guard, *, policy_format, extra_fields=()):
        fields = {'format', 'startup_policy', 'command_member', 'owner_token_file', 'intent_directory', 'ledger_file'}
        if set(guard) != fields.union(extra_fields) or guard['format'] != policy_format:
            raise ValueError('business_writer_task_intake_policy_invalid')
        self.config = config
        self.guard = {k: guard[k] for k in ('startup_policy', 'command_member', 'owner_token_file')}
        self.authority = task_authority(config, guard)
        activation = self.authority[0]
        self.database = Path(activation['database'])
        self.inode = _identity(self.database)
        expected_file = dict(zip(('device', 'inode'), self.inode), activation_sha256=digest(activation))
        if digest(guard['ledger_file']) != digest(expected_file):
            raise ValueError('business_writer_task_intake_original_ledger_required')
        with _read_snapshot(self.database) as db:
            _pin(db, self.database, activation, self.inode, historical=True)
        directory = guard['intent_directory']
        if not isinstance(directory, str) or not Path(directory).is_absolute():
            raise ValueError('business_writer_task_intake_private_intents_required')
        self.directory = _private_directory(Path(directory), create=False)
        if any((parent / '.git').exists() for parent in (self.directory, *self.directory.parents)):
            raise ValueError('business_writer_task_intake_private_intents_required')

    def _intent(self, operation_id, identity, field, mutation, capture):
        path = self.directory / (digest(operation_id) + '.json')
        if mutation is None:
            return private_json(path) if path.exists() or path.is_symlink() else None
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            if path.exists() or path.is_symlink():
                return private_json(path)
            activation, transfer, holder, _ = self.authority
            reservation = dict(format=RESERVE, **{k: transfer[k] for k in ('role', 'group', 'scope')},
                               operation_id=operation_id, grant=activation['receipt']['grant'],
                               mutation_sha256=digest(mutation))
            source = capture(activation, transfer, reservation, mutation, local_holder=holder)
            if (source['device'], source['inode']) != self.inode:
                raise ValueError('business_writer_task_intake_original_ledger_required')
            intent = dict(identity=identity, reservation=reservation, original_source=source, **{field: mutation})
            atomic_private(path, intent)
            return intent
        finally:
            os.close(fd)


class ActivatedTaskAdmission(ActivatedAdmission):
    def __init__(self, config, guard):
        super().__init__(config, guard, policy_format=INTAKE_FORMAT)

    def dispatch(self, method, path, payload, peer):
        if method != 'POST' or path not in INTAKE_ROUTES or peer.get('role') != 'operator':
            raise PermissionError('business_writer_task_intake_operator_required')
        create = path == '/v1/tasks'
        if (not isinstance(payload, dict) or set(payload) != (IDENTIFIERS | CONTENT if create else IDENTIFIERS)
                or not all(_identifier(payload[key]) for key in IDENTIFIERS)):
            raise ValueError('business_writer_task_intake_original_identity_required')
        identity = {key: payload[key] for key in IDENTIFIERS}
        task = _task_create(dict(format=CREATE, task_id=identity['id'], request_id=identity['request_id'],
                                 **{key: payload[key] for key in CONTENT})) if create else None
        intent = self._intent(identity['operation_id'], identity, 'task', task, capture_task_create_source)
        if intent is None:
            return dict(identity, format=CREATE_FORMAT, status='unknown')
        if intent['identity'] != identity or (create and digest(task) != digest(intent['task'])):
            raise ValueError('business_writer_task_intake_original_intent_changed')
        guard = dict(self.guard, format=CREATE_FORMAT, task=intent['task'], reservation=intent['reservation'],
                     original_source=intent['original_source'])
        try:
            operation = ActivatedTaskMutation(self.config, guard, authority=self.authority)
        except (OSError, sqlite3.Error, ValueError):
            return dict(identity, format=CREATE_FORMAT, status='unknown', reason='activated_ledger_operation_unavailable')
        result = operation.dispatch(method, path, payload, peer)
        if create and result['status'] in ('committed', 'not_executed'):
            # Match the original outcome and release just this reservation.
            # A lost settlement reply leaves a queryable task receipt.
            settlement = operation.settle()
            result = dict(result, settlement=settlement['status'],
                          settlement_operation_id=settlement['settlement_operation_id'])
        return result
