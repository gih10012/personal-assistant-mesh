"""Opt-in transport for a rolling Worker's original claims and fenced reports."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import secrets
import time

from .business_journal import digest
from .business_writer_commit import COMMITTED, NOT_EXECUTED, REPORT, _worker_report
from .business_writer_handoff import _hash
from .business_writer_http import REPORT_FORMAT, SETTLEMENT_FORMAT
from .business_writer_reservation import RESERVE_FIELDS, SETTLE, SETTLE_FIELDS, _matches
from .business_writer_seal import _identifier, _integer
from .business_writer_worker_admission import REPORT_CONTENT, REPORT_IDENTITY, WORKER_ROUTE
from .business_writer_worker_claim import SETTLEMENT_FORMAT as CLAIM_SETTLEMENT, SETTLE_ROUTE
from .business_writer_worker_native import AGENT, STEERING, coordinate_request, coordination_id, native_digest
from .business_writer_worker_session import ROUTE as SESSION_ROUTE, selection, session_mutation, update_id
from .config import private_json
from .enrollment import _private_directory
from .enrollment_bootstrap import _write_new_private
from .phone_owner import atomic_private
from .worker_claim_receipts import CLAIM, FORMAT, RECEIPT, confirm

UPDATE = '/v1/task/update'
STATUS = '/v1/task/status'
REPORT_SETTLE = '/v1/task/settle'


class ActivatedWorkerClient:
    """ClaimGate persists each poll first. Report files contain identities and digests only."""

    def __init__(self, config, client):
        policy = config['activated_worker']
        self.node = config.get('node_id')
        if (config.get('durable_worker_claims') is not True or not _identifier(self.node)
                or not isinstance(policy, dict) or set(policy) - {
                    'activation_sha256', 'report_directory', 'codex_sessions', 'native_task_sha256'}
                or ('native_task_sha256' in policy and (
                    not _hash(policy['native_task_sha256']) or policy.get('codex_sessions') is not True))
                or type(policy.get('codex_sessions', False)) is not bool
                or not _hash(policy.get('activation_sha256')) or not isinstance(policy.get('report_directory'), str)):
            raise ValueError('activated_worker_explicit_binding_required')
        self.directory = _private_directory(Path(policy['report_directory']), create=False)
        if any((p / '.git').exists() for p in (self.directory, *self.directory.parents)):
            raise ValueError('activated_worker_private_directory_required')
        self.binding = dict(worker_node=self.node, activation_sha256=policy['activation_sha256'])
        if policy.get('codex_sessions'):
            self.binding['codex_sessions'] = True
        self.guarded_sessions = policy.get('codex_sessions', False)
        self.native_task = policy.get('native_task_sha256')
        if self.native_task:
            self.binding['native_task_sha256'] = self.native_task
        self.client = client
        self.assignment = self.pending = None
        self.settled_claim = None

    def _send(self, route, payload):
        answer = self.client.request(WORKER_ROUTE, dict(self.binding, route=route, request=payload))
        if not isinstance(answer, dict):
            raise ValueError('activated_worker_response_invalid')
        return answer

    def request(self, route, body=None):
        if route == '/v1/heartbeat':
            # Worker.tick always follows this with an admitted poll or a
            # checkpoint. Neither presence nor a lease is granted here.
            return None
        if route in (CLAIM, RECEIPT):
            return self._claim(route, body)
        if route == UPDATE:
            return self._update(body)
        if route == SESSION_ROUTE and self.guarded_sessions:
            return self._session(body)
        if route in (AGENT, STEERING) and self.native_task:
            return self._coordinate(route, body)
        raise ValueError('activated_worker_route_unavailable')

    def _settle(self, result, identity):
        claim = 'claim_id' in identity
        original = identity['claim_id' if claim else 'operation_id']
        if result.get('settlement') == 'settled':
            receipt = result.get('settlement_receipt')
            settlement_id = result.get('settlement_operation_id')
        else:
            reply = self._send(SETTLE_ROUTE if claim else REPORT_SETTLE, identity)
            if (reply.get('format') != (CLAIM_SETTLEMENT if claim else SETTLEMENT_FORMAT)
                    or reply.get('status') != 'settled' or reply.get('outcome') != result['status']
                    or any(reply.get(k) != v for k, v in identity.items())
                    or (claim and reply.get('worker_node') != self.node)):
                raise ValueError('activated_worker_settlement_unconfirmed')
            receipt, settlement_id = reply.get('receipt'), reply.get('settlement_operation_id')
        if not isinstance(receipt, dict):
            raise ValueError('activated_worker_settlement_receipt_required')
        command = {k: receipt.get(k) for k in RESERVE_FIELDS | SETTLE_FIELDS}
        command['format'] = SETTLE
        prefix = 'worker-claim-settle-' if claim else 'task-settle-'
        expected = prefix + digest([command['role'], command['group'], command['scope'], original])
        if (settlement_id != expected or command['operation_id'] != expected
                or result.get('settlement_operation_id', expected) != expected
                or command['reservation_operation_id'] != original or command['outcome'] != result['status']
                or (not claim and command['mutation_sha256'] != result['receipt']['binding']['mutation_sha256'])
                or command['evidence_sha256'] != result['evidence_sha256'] or not _matches(command, receipt)):
            raise ValueError('activated_worker_settlement_binding_changed')
        return settlement_id

    def _claim(self, route, body):
        if route == CLAIM and (self.assignment or self.pending):
            raise ValueError('activated_worker_assignment_unsettled')
        claim_id = body['claim_id']
        reply = self._send(route, body)
        if (reply.get('format') != FORMAT or reply.get('claim_id') != claim_id
                or reply.get('worker_node') != self.node or reply.get('status') != 'committed'
                or not _hash(reply.get('evidence_sha256'))):
            raise ValueError('activated_worker_claim_unconfirmed')
        if route == RECEIPT:
            if (reply.get('replayed') is not True or reply.get('task') is not None
                    or not isinstance(reply.get('receipt'), dict) or reply['receipt'].get('claim_id') != claim_id):
                raise ValueError('activated_worker_claim_readback_invalid')
            observed = (claim_id, reply['evidence_sha256'])
            if observed != self.settled_claim:
                self._settle(reply, dict(claim_id=claim_id))
                self.settled_claim = observed
            if (self.assignment and self.assignment['claim_id'] == claim_id
                    and reply.get('phase') == 'assignment_fenced'):
                self.assignment = None
            return reply
        task = confirm(reply, claim_id)
        self._settle(reply, dict(claim_id=claim_id))
        self.settled_claim = (claim_id, reply['evidence_sha256'])
        if task is not None:
            if (not isinstance(task, dict) or task.get('node') != self.node or not _identifier(task.get('id'))
                    or not _integer(task.get('epoch'), 1) or task.get('status') != 'running'
                    or type(task.get('deadline')) not in (float, int) or not task['deadline'] > time.time()):
                raise ValueError('activated_worker_assignment_invalid')
            if self.native_task and (reply.get('native_task_sha256') != self.native_task
                    or native_digest(task) != self.native_task or task['epoch'] != 1
                    or task.get('parent_id') or task.get('children') or task.get('sessions')
                    or task.get('checkpoint') != {'wait_children_requested': False}
                    or task['context'] != {'session_scope': task.get('scope')}):
                raise ValueError('activated_worker_native_task_changed')
            self.assignment = dict(id=task['id'], epoch=task['epoch'], claim_id=claim_id)
            if self.guarded_sessions:
                scope = (task.get('execution_resource') or {}).get('native_scope', task['scope'])
                selected = selection(scope, task['sessions'].get('codex'))
                self.assignment.update(task_scope=task['scope'], selection_sha256=selected)
        return reply

    def _coordinate(self, route, body):
        if (self.pending or not self.assignment or not isinstance(body, dict)
                or body.get('task_id') != self.assignment['id'] or body.get('epoch') != self.assignment['epoch']):
            raise ValueError('activated_worker_original_assignment_required')
        fields = set(body) - {'task_id', 'epoch'}

        def call(action, payload):
            key = coordination_id(self.assignment['claim_id'], action, payload)
            request = dict(self.assignment, action=action, payload=payload, update_id=key, operation_id=key,
                           native_task_sha256=self.native_task)
            del request['selection_sha256']
            mutation = coordinate_request(route, request, self.node)
            if action == 'peek':
                return self._send(route, request)
            return self._submit(route, {k: request[k] for k in REPORT_IDENTITY}, request, mutation)

        if route == AGENT:
            if (fields != {'action', 'call_id', 'arguments'} or body['action'] != 'children'
                    or body['arguments'] != {}):
                raise ValueError('activated_worker_agent_action_unavailable')
            return call('children', {'call_id': body['call_id']})
        if fields == {'id', 'state'}:
            return call('ack', dict(id=body['id'], state=body['state']))
        if fields:
            raise ValueError('activated_worker_steering_request_invalid')
        reply = call('peek', {})
        if reply.get('claim_id') != self.assignment['claim_id'] or 'pending' not in reply:
            raise ValueError('activated_worker_steering_unconfirmed')
        if reply['pending'] is None:
            return {'steering': None}
        return call('take', {'id': reply['pending']})

    def _session(self, body):
        if (self.pending or not self.assignment or not isinstance(body, dict)
                or set(body) - {'task_id', 'epoch', 'action', 'payload', 'call_id'}
                or body.get('task_id') != self.assignment['id'] or body.get('epoch') != self.assignment['epoch']
                or body.get('action') not in ('upload', 'download', 'commit')
                or not isinstance(body.get('payload'), dict)):
            raise ValueError('activated_worker_original_assignment_required')
        action = body['action']
        if self.native_task and action == 'commit' and body['payload'].get('parts') == 0:
            action = 'guard'
        key = update_id(self.assignment['claim_id'], action, body['payload'])
        request = dict(self.assignment, operation_id=body.get('call_id', key), update_id=key,
                       action=action, payload=body['payload'])
        if self.native_task:
            request.update(native_task_sha256=self.native_task)
        mutation = session_mutation(request, self.node)
        if body['action'] == 'download':
            reply = self._send(SESSION_ROUTE, request)
            if (reply.get('update_id') != key or reply.get('selection_sha256') != request['selection_sha256']
                    or 'data' not in reply):
                raise ValueError('activated_worker_session_download_unconfirmed')
            return {'data': reply['data']}
        identity = {k: request[k] for k in REPORT_IDENTITY}
        return self._submit(SESSION_ROUTE, identity, request, mutation)

    def _path(self, operation_id):
        if not _identifier(operation_id):
            raise ValueError('activated_worker_operation_id_invalid')
        return self.directory / (digest(operation_id) + '.json')

    def _update(self, body):
        if (self.pending or not self.assignment or not isinstance(body, dict)
                or set(body) - REPORT_IDENTITY - REPORT_CONTENT or body.get('id') != self.assignment['id']
                or ('operation_id' in body) != ('update_id' in body)
                or body.get('epoch') != self.assignment['epoch']):
            raise ValueError('activated_worker_original_assignment_required')
        identity = {k: body[k] for k in REPORT_IDENTITY if k in body}
        for key in ('operation_id', 'update_id'):
            if key not in identity:
                identity[key] = secrets.token_hex(16)
        payload = dict(identity, **{key: body.get(key) for key in REPORT_CONTENT})
        report = _worker_report(dict(format=REPORT, task_id=identity['id'], epoch=identity['epoch'],
                                     node=self.node, update_id=identity['update_id'], notification_mode='private',
                                     **{key: payload[key] for key in REPORT_CONTENT}))
        if self.native_task:
            report['native_task_sha256'] = self.native_task
        return self._submit(UPDATE, identity, payload, report)

    def _submit(self, route, identity, payload, report):
        path = self._path(identity['operation_id'])
        intent = dict(self.binding, identity=identity, claim_id=self.assignment['claim_id'],
                      mutation_sha256=digest(report), status='unknown')
        if route in (SESSION_ROUTE, AGENT, STEERING):
            intent.update(session_action=payload['action'], task_scope=payload['task_scope'])
        # Exclusive, fsynced before the only submission. Even the original
        # Worker's exception-path failure report must not replace a lost ACK.
        self.pending = identity
        _write_new_private(path, intent)
        try:
            response = self._send(route, payload)
        except OSError:
            response = self._send(STATUS, identity)
            self._record(path, intent, response)
            if route == UPDATE and payload['status'] is None:
                # Historical evidence is never a fresh lease to continue work.
                raise ValueError('activated_worker_checkpoint_ack_lost') from None
        else:
            self._record(path, intent, response)
        if response['status'] != 'committed':
            raise ValueError('activated_worker_report_not_committed')
        if route in (AGENT, STEERING) and payload['action'] != 'ack':
            # A historical receipt never authorizes native delivery.
            output = response.get('coordination')
            if (not isinstance(output, dict)
                    or (route == AGENT and (not isinstance(output.get('tasks'), list)
                        or type(output.get('wait_requested')) is not bool))
                    or (route == STEERING and ((output.get('steering') or {}).get('id') != payload['payload']['id']
                        or output['steering'].get('state') != 'pending'))):
                raise ValueError('activated_worker_fresh_coordination_required')
            self.pending = None
            return output
        self.pending = None
        if route == UPDATE and payload['status'] is not None:
            self.assignment = None
        return response['receipt']['result']

    def _record(self, path, intent, response):
        identity = intent['identity']
        status = response.get('status')
        receipt = response.get('receipt')
        if (response.get('format') != REPORT_FORMAT or status not in ('committed', 'not_executed')
                or not isinstance(receipt, dict) or receipt.get('outcome') != status
                or receipt.get('format') != (COMMITTED if status == 'committed' else NOT_EXECUTED)
                or response.get('evidence_sha256') != digest(receipt)):
            raise ValueError('activated_worker_report_unconfirmed')
        expected = dict(task_id=identity['id'], operation_id=identity['operation_id'], epoch=identity['epoch'],
                        update_id=identity['update_id'], node=self.node, mutation_sha256=intent['mutation_sha256'],
                        activation_sha256=self.binding['activation_sha256'])
        result = dict(id=identity['id'], epoch=identity['epoch'], update_id=identity['update_id'],
                      node=self.node, ok=True)
        if 'session_action' in intent:
            expected.update(session_action=intent['session_action'], task_scope=intent['task_scope'])
            if intent['session_action'] == 'commit':
                result.update(saved=True, artifact_saved=True, scope=intent['task_scope'])
            if intent['session_action'] == 'guard':
                result.update(saved=True, artifact_saved=False, scope=intent['task_scope'])
        binding = receipt.get('binding')
        if (not isinstance(binding, dict) or digest({k: binding.get(k) for k in expected}) != digest(expected)
                or (status == 'committed' and digest(receipt.get('result')) != digest(result))
                or intent.get('evidence_sha256', response['evidence_sha256']) != response['evidence_sha256']):
            raise ValueError('activated_worker_report_binding_changed')
        try:
            settlement_id = self._settle(response, identity)
        except (OSError, ValueError):
            self._save(path, dict(intent, outcome=status, settlement='unknown',
                                  evidence_sha256=response['evidence_sha256']))
            raise
        record = dict(intent, status=status, settlement='settled', settlement_operation_id=settlement_id,
                      evidence_sha256=response['evidence_sha256'])
        self._save(path, record)
        return record

    def _save(self, path, record):
        # A delayed CLI reconciliation must never overwrite a confirmed result.
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            previous = private_json(path)
            if (previous['identity'] != record['identity']
                    or previous.get('evidence_sha256', record['evidence_sha256']) != record['evidence_sha256']):
                raise ValueError('activated_worker_report_binding_changed')
            if previous['status'] == 'unknown':
                atomic_private(path, record)
        finally:
            os.close(fd)

    def reconcile_report(self, operation_id):
        """Inspect and settle only. No task grant or report ACK is issued by this method."""
        path = self._path(operation_id)
        intent = private_json(path)
        if (any(intent.get(k) != v for k, v in self.binding.items())
                or set(intent['identity']) != REPORT_IDENTITY or intent['identity']['operation_id'] != operation_id):
            raise ValueError('activated_worker_original_report_required')
        if intent['status'] != 'unknown':
            return intent
        return self._record(path, intent, self._send(STATUS, intent['identity']))


def main():
    from .worker import Client
    parser = argparse.ArgumentParser(description='Reconcile one original activated Worker claim or report.')
    parser.add_argument('--config', required=True)
    original = parser.add_mutually_exclusive_group(required=True)
    original.add_argument('--operation-id', '--call-id')
    original.add_argument('--claim-id')
    args = parser.parse_args()
    config = private_json(args.config)
    worker = ActivatedWorkerClient(config, Client(config))
    try:
        if args.claim_id is not None:
            result = worker.request(RECEIPT, dict(claim_id=args.claim_id, reconcile=True))
        else:
            result = worker.reconcile_report(args.operation_id)
    except (OSError, ValueError):
        print(json.dumps(dict(status='unknown', claim_id=args.claim_id, operation_id=args.operation_id)))
        raise SystemExit(1) from None
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
