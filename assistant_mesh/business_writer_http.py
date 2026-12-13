"""Mount one original operator task mutation on an activated ledger."""
from pathlib import Path
import re
import sqlite3

from .business_checkpoint import _read_snapshot
from .business_journal import digest
from .business_writer_activation import ACTIVATION, ActivatedLedger
from .business_writer_commit import (
    _worker_report, commit_task_create, commit_worker_report, inspect_task_create, inspect_task_pause,
    inspect_worker_report,
)
from .business_writer_grant import _client_set
from .business_writer_reservation import SETTLE, confirm_replica_mutation
from .business_writer_startup import _configuration, _evidence, _path, _proof
from .config import private_json


FORMAT = 'amita-business-writer-http-pause/1'
CREATE_FORMAT = 'amita-business-writer-http-create/1'
REPORT_FORMAT = 'amita-business-writer-http-worker-report/1'
SETTLEMENT_FORMAT = 'amita-business-writer-http-settlement/1'


def reject_unfenced_database(database):
    path = Path(database).resolve()
    if re.fullmatch(r'writer-[0-9a-f]{64}\.db', path.name):
        raise ValueError('business_writer_activated_guard_required')
    if path.is_file():
        with _read_snapshot(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (ACTIVATION,)).fetchone():
                raise ValueError('business_writer_activated_guard_required')


def task_authority(config, guard):
    startup = private_json(_path(guard['startup_policy']))
    paths = _configuration(startup)
    transfer, activation, _ = _evidence(paths)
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
    return activation, transfer, holder, dict(voters=voters, command_member=member,
                                               owner_token_file=_path(guard['owner_token_file']))


class ActivatedTaskMutation:
    def __init__(self, config, guard=None, *, authority=None):
        if guard is None:
            guard = private_json(_path(config['activated_ledger_guard']))
        common = {'format', 'startup_policy', 'reservation', 'original_source', 'command_member', 'owner_token_file'}
        self.format = guard.get('format') if isinstance(guard, dict) else None
        modes = {FORMAT: 'task_id', CREATE_FORMAT: 'task', REPORT_FORMAT: 'report'}
        mode_field = modes.get(self.format) if isinstance(self.format, str) else None
        if (mode_field is None or set(guard) != common | {mode_field}
                or not isinstance(guard['original_source'], dict)):
            raise ValueError('business_writer_http_guard_invalid')
        activation, transfer, holder, self.admission = authority or task_authority(config, guard)
        self.source = dict(local_holder=holder, original_source=guard['original_source'])
        self.worker = None
        if self.format == REPORT_FORMAT:
            report = _worker_report(guard['report'])
            self.worker = report['node']
            if sum(peer.get('role') == 'worker' and peer.get('node') == self.worker
                   for peer in config['peers']) != 1:
                raise ValueError('business_writer_worker_report_peer_required')
            self._configure(activation, transfer, guard['reservation'], report, inspect_worker_report,
                            commit_worker_report, '/v1/task/update')
            self.identity = dict(id=report['task_id'], operation_id=guard['reservation']['operation_id'],
                                 update_id=report['update_id'], epoch=report['epoch'])
            self.payload = dict(self.identity, **{key: report[key] for key in ('checkpoint', 'result', 'status')})
        elif self.format == CREATE_FORMAT:
            task = guard['task']
            self._configure(activation, transfer, guard['reservation'], task, inspect_task_create,
                            commit_task_create, '/v1/tasks')
            self.identity = dict(id=task['task_id'], request_id=task['request_id'],
                                 operation_id=guard['reservation']['operation_id'])
            self.payload = dict(self.identity, input=task['input'], required=task['required'], context=task['context'])
        else:
            self._configure(activation, transfer, guard['reservation'], guard['task_id'], inspect_task_pause,
                            ActivatedLedger.commit_reserved_task_pause, '/v1/task/control')
            self.identity = dict(id=guard['task_id'], operation_id=guard['reservation']['operation_id'])
            self.payload = dict(self.identity, command='pause')

    def _configure(self, activation, transfer, reservation, value, inspect, commit, route):
        self.operation = activation, transfer, reservation, value
        self.inspect = inspect
        self.commit = commit
        self.route = route
        self.previous = self.inspect(*self.operation, **self.source)

    def dispatch(self, method, path, payload, peer):
        control = path == self.route
        settle = path == '/v1/task/settle'
        allowed = peer.get('role') == 'operator' and (self.worker is None or not control)
        if self.worker is not None and peer.get('role') == 'worker' and peer.get('node') == self.worker:
            allowed = True
        if not allowed or method != 'POST' or not (control or settle or path == '/v1/task/status'):
            raise PermissionError('business_writer_http_route_not_authorized')
        if digest(payload) != digest(self.payload if control else self.identity):
            raise ValueError('business_writer_http_original_operation_required')
        if settle:
            return self.settle()
        try:
            if control:
                result = self.commit(*self.operation, **self.source, **self.admission)
            else:
                result = self.inspect(*self.operation, **self.source)
            if self.format != FORMAT and result['status'] == 'unknown':
                result.update(self.identity)
            return dict(result, format=self.format)
        except (OSError, sqlite3.Error, ValueError) as error:
            operation_id = self.identity['operation_id']
            reason = ('majority_reservation_unconfirmed'
                      if str(error) == 'business_writer_mutation_unconfirmed:' + operation_id
                      else 'activated_ledger_operation_unavailable')
            identity = self.identity if self.format != FORMAT else {'operation_id': operation_id}
            return dict(identity, format=self.format, status='unknown', reason=reason)

    def settle(self):
        # The original read pins the SQLite file and checks its terminal receipt.
        # An absent or started-only receipt cannot release the Raft reservation.
        activation, transfer, reservation, _ = self.operation
        settlement_id = 'task-settle-' + digest([reservation['role'], reservation['group'],
                                                  reservation['scope'], reservation['operation_id']])
        response = dict(self.identity, format=SETTLEMENT_FORMAT, settlement_operation_id=settlement_id)
        try:
            outcome = self.inspect(*self.operation, **self.source)
            if outcome['status'] not in ('committed', 'not_executed'):
                return dict(response, status='unknown', reason='original_outcome_unconfirmed')
            command = dict(reservation, format=SETTLE, operation_id=settlement_id,
                           reservation_operation_id=reservation['operation_id'], outcome=outcome['status'],
                           evidence_sha256=outcome['evidence_sha256'])
            confirmed = confirm_replica_mutation(transfer, command, **self.admission)
            if confirmed['status'] != 'settlement_confirmed' or confirmed['receipt'] != activation['receipt']:
                raise ValueError('business_writer_current_settlement_required')
        except (OSError, sqlite3.Error, ValueError):
            return dict(response, status='unknown', reason='majority_settlement_unconfirmed')
        return dict(response, status='settled', outcome=outcome['status'], receipt=confirmed['command_receipt'])


ActivatedTaskPause = ActivatedTaskMutation


class ActivatedLedgerGuards:
    """Route fixed operations and enrolled admissions on one activated ledger."""

    def __init__(self, config):
        from .business_writer_task_admission import ActivatedTaskAdmission, INTAKE_FORMAT, INTAKE_ROUTES
        from .business_writer_worker_claim import ActivatedWorkerClaim, CLAIM, HTTP_FORMAT, RECEIPT, SETTLE_ROUTE
        from .business_writer_worker_admission import ActivatedWorkerAdmission, WORKER_INTAKE_FORMAT, WORKER_ROUTE
        self.worker_route = WORKER_ROUTE
        self.claim_routes = (CLAIM, RECEIPT, SETTLE_ROUTE)
        self.workers = None
        self.intake_routes = INTAKE_ROUTES
        self.intake = None
        self.claims = {}
        self.tasks = {}
        policy = config['activated_ledger_guard']
        paths = policy if isinstance(policy, list) else [policy]
        if not 1 <= len(paths) <= 64:
            raise ValueError('business_writer_http_guard_count_invalid')
        self.single = None
        original = None
        for path in paths:
            guard = private_json(_path(path))
            if not isinstance(guard, dict):
                raise ValueError('business_writer_http_guard_invalid')
            if guard.get('format') in (INTAKE_FORMAT, WORKER_INTAKE_FORMAT):
                if guard['format'] == INTAKE_FORMAT and self.intake is None:
                    admission = self.intake = ActivatedTaskAdmission(config, guard)
                elif guard['format'] == WORKER_INTAKE_FORMAT and self.workers is None:
                    admission = self.workers = ActivatedWorkerAdmission(config, guard)
                else:
                    raise ValueError('business_writer_http_guard_binding_conflict')
                binding = admission.authority[:2]
                if original is not None and binding != original:
                    raise ValueError('business_writer_http_guard_binding_conflict')
                original = binding
                continue
            if guard.get('format') == HTTP_FORMAT:
                mount = ActivatedWorkerClaim(config, guard)
                mounts, key = self.claims, mount.identity['claim_id']
            else:
                mount = ActivatedTaskMutation(config, guard)
                mounts, key = self.tasks, mount.identity['operation_id']
            activation, transfer, _, _ = mount.operation
            binding = (activation, transfer)
            if original is None:
                original = binding
            if binding != original or key in self.claims or key in self.tasks:
                raise ValueError('business_writer_http_guard_binding_conflict')
            mounts[key] = mount
            if len(paths) == 1:
                self.single = mount

    def dispatch(self, method, path, payload, peer):
        if self.single is not None:
            return self.single.dispatch(method, path, payload, peer)
        if not isinstance(payload, dict) or method != 'POST':
            raise PermissionError('business_writer_http_route_not_authorized')
        if path == '/v1/activated-task/steer' and self.workers is not None:
            key = payload.get('request_id')
            if not isinstance(key, str) or key in self.tasks or key in self.claims:
                raise PermissionError('business_writer_http_original_operation_required')
            return self.workers.dispatch(method, path, payload, peer)
        if (self.workers is not None and peer.get('node') in self.workers.native_tasks
                and path in (self.claim_routes[0], '/v1/task/update')):
            raise PermissionError('business_writer_worker_activation_required')
        if path == self.worker_route and self.workers is not None:
            path, payload = self.workers.unwrap(payload, peer)
            if path in ('/v1/session', '/v1/steering', '/v1/agent/action'):
                key = payload.get('operation_id')
                if not isinstance(key, str) or key in self.tasks or key in self.claims:
                    raise PermissionError('business_writer_http_original_operation_required')
                return self.workers.dispatch(method, path, payload, peer)
        if path in self.claim_routes:
            mounts, key = self.claims, payload.get('claim_id')
        elif path in ('/v1/tasks', '/v1/task/update', '/v1/task/control', '/v1/task/status', '/v1/task/settle'):
            mounts, key = self.tasks, payload.get('operation_id')
        else:
            raise PermissionError('business_writer_http_route_not_authorized')
        if isinstance(key, str):
            if key in mounts:
                return mounts[key].dispatch(method, path, payload, peer)
            if key not in self.claims and key not in self.tasks:
                if self.intake is not None and path in self.intake_routes and 'request_id' in payload:
                    return self.intake.dispatch(method, path, payload, peer)
                if self.workers is not None and (path in self.claim_routes or 'update_id' in payload):
                    return self.workers.dispatch(method, path, payload, peer)
        raise PermissionError('business_writer_http_original_operation_required')
