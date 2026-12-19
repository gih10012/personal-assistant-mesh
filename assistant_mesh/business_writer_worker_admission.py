"""On-demand claims and reports for explicitly enrolled activated-ledger Workers."""
import sqlite3
import time
from functools import partial

from .business_checkpoint import _read_snapshot
from .business_journal import digest
from .business_writer_commit import REPORT, _worker_report, capture_worker_report_source
from .business_writer_http import ActivatedTaskMutation, REPORT_FORMAT
from .business_writer_handoff import _hash
from .business_writer_worker_native import (
    AGENT, ENQUEUE, STEERING, coordinate_request, operator_request, peek_steering,
)
from .business_writer_seal import _identifier, _integer
from .business_writer_task_admission import ActivatedAdmission
from .business_writer_worker_claim import (
    ActivatedWorkerClaim, HTTP_FORMAT, PENDING, SETTLE_ROUTE, _pin_claim, capture_worker_claim_source,
    validate_worker,
)
from .business_writer_worker_session import (
    COVERAGE, ROUTE as SESSION_ROUTE, SessionMutation, capture_session, download, session_mutation,
)
from .enrollment import _private_directory
from .store import Store
from .worker_claim_receipts import (
    CLAIM, FORMAT, NEW_ID_WINDOW, RECEIPT, _reconciliation_phase, parse_claim, read_receipt,
)


WORKER_INTAKE_FORMAT = 'amita-business-writer-http-worker-intake/1'
WORKER_ROUTE = '/v1/activated-worker'
REPORT_IDENTITY = {'id', 'operation_id', 'update_id', 'epoch'}
REPORT_CONTENT = {'checkpoint', 'status', 'result'}


class ActivatedWorkerAdmission(ActivatedAdmission):
    def __init__(self, config, guard):
        optional = {'codex_session_workers', 'codex_native_tasks'} & set(guard)
        super().__init__(config, guard, policy_format=WORKER_INTAKE_FORMAT, extra_fields={'workers'} | optional)
        workers = guard['workers']
        if not isinstance(workers, dict) or not workers:
            raise ValueError('business_writer_worker_intake_policy_invalid')
        self.workers = {}
        for node, capabilities in workers.items():
            validate_worker(node, capabilities)
            if sum(p.get('role') == 'worker' and p.get('node') == node for p in config['peers']) != 1:
                raise ValueError('business_writer_worker_intake_peer_required')
            self.workers[node] = list(capabilities)
        self.session_workers = guard.get('codex_session_workers', [])
        if (not isinstance(self.session_workers, list)
                or any(not _identifier(node) or node not in self.workers for node in self.session_workers)
                or len(set(self.session_workers)) != len(self.session_workers)):
            raise ValueError('activated_worker_session_enrollment_required')
        self.native_tasks = guard.get('codex_native_tasks', {})
        if (not isinstance(self.native_tasks, dict)
                or any(node not in self.session_workers or not _hash(pin) for node, pin in self.native_tasks.items())):
            raise ValueError('activated_worker_native_task_binding_required')
        with _read_snapshot(self.database) as db:
            manifest = _pin_claim(db, self.database, self.authority[0], self.inode, historical=True)
            if self.session_workers:
                self._private_storage()
                if not COVERAGE <= set(manifest['tables']):
                    raise ValueError('activated_worker_session_storage_unavailable')
                if self.native_tasks and 'steering' not in manifest['tables']:
                    raise ValueError('activated_worker_steering_not_replicated')

    def _private_storage(self):
        _private_directory(self.database.parent, create=False)
        if any((p / '.git').exists() for p in self.database.parents):
            raise ValueError('activated_worker_session_private_database_required')

    def unwrap(self, envelope, peer):
        # A misdirected poll must never look like a valid legacy claim. Check
        # the intended activation and authenticated identity before admission.
        if (set(envelope) - {'codex_sessions', 'native_task_sha256'} != {'worker_node', 'activation_sha256', 'route', 'request'}
                or peer.get('role') != 'worker' or peer.get('node') not in self.workers
                or peer['node'] != envelope['worker_node']
                or ('native_task_sha256' in envelope and (not _hash(envelope['native_task_sha256'])
                    or envelope.get('codex_sessions') is not True
                    or envelope['native_task_sha256'] != self.native_tasks.get(peer['node'])))
                or (envelope['route'] in (AGENT, STEERING) and 'native_task_sha256' not in envelope)
                or ('codex_sessions' in envelope and (envelope['codex_sessions'] is not True
                                                       or peer['node'] not in self.session_workers))
                or (envelope['route'] == SESSION_ROUTE and envelope.get('codex_sessions') is not True)
                or envelope['activation_sha256'] != digest(self.authority[0])
                or envelope['route'] not in (CLAIM, RECEIPT, SETTLE_ROUTE, SESSION_ROUTE, AGENT, STEERING, '/v1/task/update',
                                             '/v1/task/status', '/v1/task/settle')
                or not isinstance(envelope['request'], dict)
                or ('native_task_sha256' in envelope['request']
                    and envelope['request']['native_task_sha256'] != envelope.get('native_task_sha256'))
                or (peer['node'] in self.native_tasks
                    and envelope['route'] in (CLAIM, SESSION_ROUTE, '/v1/task/update')
                    and 'native_task_sha256' not in envelope)):
            raise PermissionError('business_writer_worker_activation_required')
        if envelope.get('codex_sessions') and envelope['route'] == CLAIM:
            self._private_storage()
        if 'native_task_sha256' in envelope and envelope['route'] in (CLAIM, SESSION_ROUTE, AGENT, STEERING):
            return envelope['route'], dict(envelope['request'], native_task_sha256=envelope['native_task_sha256'])
        return envelope['route'], envelope['request']

    def dispatch(self, method, path, payload, peer):
        claim = path in (CLAIM, RECEIPT, SETTLE_ROUTE)
        node = peer.get('node')
        enrolled = peer.get('role') == 'worker' and node in self.workers
        operator = peer.get('role') == 'operator' and path in ('/v1/task/status', '/v1/task/settle', ENQUEUE)
        if method != 'POST' or not (enrolled or operator):
            raise PermissionError('business_writer_worker_intake_peer_required')
        if path == ENQUEUE:
            if not operator:
                raise PermissionError('activated_worker_operator_required')
            node, payload = operator_request(self, payload)
        if claim:
            return self._claim(path, payload, peer)
        if path in (SESSION_ROUTE, AGENT, STEERING, ENQUEUE):
            if node not in self.session_workers:
                raise PermissionError('activated_worker_session_enrollment_required')
            self._private_storage()
            if path == SESSION_ROUTE:
                mutation = session_mutation(payload, node)
            else:
                mutation = coordinate_request(path, payload, node)
                if mutation['action'] == 'peek':
                    return peek_steering(self, mutation, payload['payload'])
            if mutation['action'] == 'download':
                return download(self, mutation, payload['payload'])
            identity = {key: payload[key] for key in REPORT_IDENTITY}
            capture = partial(capture_session, payload=payload['payload'])
            intent = self._intent(identity['operation_id'], identity, 'session', mutation, capture)
            if intent['identity'] != identity or digest(intent.get('session')) != digest(mutation):
                raise ValueError('activated_worker_session_original_call_required')
            return self._dispatch(SessionMutation, (intent, payload), path, payload, peer,
                                  dict(identity, format=REPORT_FORMAT, status='unknown'))
        if path not in ('/v1/task/update', '/v1/task/status', '/v1/task/settle'):
            raise PermissionError('business_writer_worker_intake_route_not_authorized')
        return self._report(path, payload, peer)

    def _claim(self, path, payload, peer):
        node, claim_id = peer['node'], payload['claim_id']
        issued, task_digest = parse_claim(claim_id)
        submit = path == CLAIM
        reconcile = path == RECEIPT and payload.get('reconcile') is True
        fields = {'claim_id'}
        if submit and node in self.native_tasks:
            if payload.get('native_task_sha256') != self.native_tasks[node]:
                raise PermissionError('activated_worker_native_task_binding_required')
            fields.add('native_task_sha256')
        if submit and task_digest:
            fields.update(('task_id', 'source_epoch'))
        if reconcile:
            fields.add('reconcile')
        if set(payload) != fields:
            raise ValueError('business_writer_worker_claim_original_identity_required')
        mutation = dict(payload, format=PENDING, worker_node=node, capabilities=self.workers[node]) if submit else None
        identity = dict(claim_id=claim_id, worker_node=node)
        unknown = dict(identity, format=FORMAT, status='unknown', receipt=None, task=None, replayed=False)
        # Old IDs can only read their original outcome. Do not persist a new
        # request from an expired or future-dated poll.
        fresh = submit and abs(time.time() - issued) <= NEW_ID_WINDOW
        intent = self._intent(claim_id, identity, 'claim', mutation if fresh else None, capture_worker_claim_source)
        if intent is None:
            result = unknown
            if path == RECEIPT:
                # The previous writer's replicated evidence never grants work
                # and cannot settle a reservation on the new writer.
                with _read_snapshot(self.database) as db:
                    _pin_claim(db, self.database, self.authority[0], self.inode, historical=True)
                    previous = read_receipt(db, node, claim_id)
                    if previous is not None:
                        result = dict(unknown, status='recorded', receipt=previous, replayed=True)
        else:
            if intent.get('identity') != identity or intent.get('claim', {}).get('worker_node') != node:
                raise PermissionError('business_writer_worker_claim_peer_required')
            if submit and digest(intent['claim']) != digest(mutation):
                raise ValueError('business_writer_worker_intake_original_intent_changed')
            guard = dict(self.guard, format=HTTP_FORMAT, claim=intent['claim'], reservation=intent['reservation'],
                         original_source=intent['original_source'])
            result = self._dispatch(ActivatedWorkerClaim, guard, path, {'claim_id': claim_id} if reconcile else payload,
                                    peer, unknown)
        if reconcile:
            with _read_snapshot(self.database) as db:
                _pin_claim(db, self.database, self.authority[0], self.inode, historical=True)
                store = Store.__new__(Store)
                store.clock = time.time
                result['phase'] = _reconciliation_phase(store, db, node, result['receipt'])
        return result

    def _report(self, path, payload, peer):
        submit = path == '/v1/task/update'
        if (set(payload) != (REPORT_IDENTITY | REPORT_CONTENT if submit else REPORT_IDENTITY)
                or not all(_identifier(payload[key]) for key in REPORT_IDENTITY - {'epoch'})
                or not _integer(payload['epoch'], 1)):
            raise ValueError('business_writer_worker_report_original_identity_required')
        identity = {key: payload[key] for key in REPORT_IDENTITY}
        report = _worker_report(dict(format=REPORT, task_id=identity['id'], node=peer['node'],
                                      update_id=identity['update_id'], epoch=identity['epoch'],
                                      notification_mode='private',
                                      **{key: payload[key] for key in REPORT_CONTENT})) if submit else None
        if submit and peer['node'] in self.native_tasks:
            report['native_task_sha256'] = self.native_tasks[peer['node']]
        intent = self._intent(identity['operation_id'], identity, 'report', report, self._capture_report)
        unknown = dict(identity, format=REPORT_FORMAT, status='unknown')
        if intent is None:
            return unknown
        if not submit and 'session' in intent:
            enqueue = intent['session'].get('coordination_route') == ENQUEUE
            if (intent['identity'] != identity or (enqueue and peer['role'] != 'operator')
                    or (not enqueue and (peer['role'] != 'worker' or peer['node'] != intent['session']['node']
                                         or peer['node'] not in self.session_workers))):
                raise PermissionError('activated_worker_session_original_call_required')
            return self._dispatch(SessionMutation, (intent, payload), path, payload, peer, unknown)
        if ('report' not in intent or intent['report']['node'] not in self.workers
                or (peer['role'] == 'worker' and intent['report']['node'] != peer['node'])):
            raise PermissionError('business_writer_worker_report_peer_required')
        if intent['identity'] != identity or (submit and digest(report) != digest(intent['report'])):
            raise ValueError('business_writer_worker_intake_original_intent_changed')
        guard = dict(self.guard, format=REPORT_FORMAT, report=intent['report'], reservation=intent['reservation'],
                     original_source=intent['original_source'])
        return self._dispatch(ActivatedTaskMutation, guard, path, payload, peer, unknown)

    def _capture_report(self, activation, transfer, reservation, report, *, local_holder):
        # Check the assignment before reserving. The commit transaction also
        # checks the live lease and Leader epoch, including any concurrent fence.
        with _read_snapshot(self.database) as db:
            _pin_claim(db, self.database, activation, self.inode)
            if not db.execute('SELECT 1 FROM worker_claim_receipts WHERE node=? AND task_id=? AND task_epoch=?',
                              (report['node'], report['task_id'], report['epoch'])).fetchone():
                raise PermissionError('business_writer_worker_report_assignment_required')
        return capture_worker_report_source(activation, transfer, reservation, report, local_holder=local_holder)

    def _dispatch(self, mount, guard, path, payload, peer, unknown):
        try:
            operation = mount(self.config, guard, authority=self.authority)
        except (OSError, sqlite3.Error, ValueError):
            return dict(unknown, reason='activated_ledger_operation_unavailable')
        result = operation.dispatch('POST', path, payload, peer)
        if (path in (CLAIM, SESSION_ROUTE, AGENT, STEERING, ENQUEUE, '/v1/task/update') and operation.previous['status'] == 'unknown'
                and result['status'] in ('committed', 'not_executed')):
            settlement = operation.settle()
            result.update(settlement=settlement['status'], settlement_operation_id=settlement['settlement_operation_id'])
            if settlement['status'] == 'settled':
                result['settlement_receipt'] = settlement['receipt']
            if path == CLAIM and result.get('task') and result['task']['deadline'] <= time.time():
                result.update(task=None, replayed=True)
        return result
