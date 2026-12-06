"""Mount one original operator task pause without starting a business writer."""
from pathlib import Path
import re
import sqlite3

from .business_checkpoint import _read_snapshot
from .business_writer_activation import ACTIVATION, ActivatedLedger
from .business_writer_commit import inspect_task_pause
from .business_writer_grant import _client_set
from .business_writer_startup import _configuration, _evidence, _path, _proof
from .config import private_json


FORMAT = 'amita-business-writer-http-pause/1'


def reject_unfenced_database(database):
    path = Path(database).resolve()
    if re.fullmatch(r'writer-[0-9a-f]{64}\.db', path.name):
        raise ValueError('business_writer_activated_guard_required')
    if path.is_file():
        with _read_snapshot(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (ACTIVATION,)).fetchone():
                raise ValueError('business_writer_activated_guard_required')


class ActivatedTaskPause:
    def __init__(self, config):
        guard = private_json(_path(config['activated_ledger_guard']))
        if (not isinstance(guard, dict) or set(guard) != {
                'format', 'startup_policy', 'task_id', 'reservation', 'original_source', 'command_member',
                'owner_token_file'} or guard['format'] != FORMAT or not isinstance(guard['original_source'], dict)):
            raise ValueError('business_writer_http_guard_invalid')
        startup = private_json(_path(guard['startup_policy']))
        paths = _configuration(startup)
        transfer, activation, _ = _evidence(paths)
        # Validate the saved activation against the signed transfer before the
        # pinned SQLite read below compares it with the ledger's activation.
        _proof(startup, transfer, activation, activation)
        holder = startup['holder']
        if (Path(activation['database']) != paths['database']
                or ('database' in config and Path(config['database']) != paths['database'])
                or config.get('node_id', holder) != holder):
            raise ValueError('business_writer_http_ledger_binding_conflict')
        voters = private_json(paths['voter_config'])
        member = guard['command_member']
        if type(member) is not int or member not in _client_set(voters):
            raise ValueError('business_writer_command_member_invalid')
        self.operation = activation, transfer, guard['reservation'], guard['task_id']
        self.source = dict(local_holder=holder, original_source=guard['original_source'])
        self.admission = dict(voters=voters, command_member=member,
                              owner_token_file=_path(guard['owner_token_file']))
        inspect_task_pause(*self.operation, **self.source)
        self.identity = dict(id=guard['task_id'], operation_id=guard['reservation']['operation_id'])

    def dispatch(self, method, path, payload, peer):
        control = path == '/v1/task/control'
        if peer.get('role') != 'operator' or method != 'POST' or not (control or path == '/v1/task/status'):
            raise PermissionError('business_writer_http_route_not_authorized')
        if payload != (dict(self.identity, command='pause') if control else self.identity):
            raise ValueError('business_writer_http_original_operation_required')
        try:
            if control:
                result = ActivatedLedger.commit_reserved_task_pause(*self.operation, **self.source, **self.admission)
            else:
                result = inspect_task_pause(*self.operation, **self.source)
            return dict(result, format=FORMAT)
        except (OSError, sqlite3.Error, ValueError) as error:
            operation_id = self.identity['operation_id']
            reason = ('majority_reservation_unconfirmed'
                      if str(error) == 'business_writer_mutation_unconfirmed:' + operation_id
                      else 'activated_ledger_operation_unavailable')
            return dict(format=FORMAT, status='unknown', operation_id=operation_id, reason=reason)
