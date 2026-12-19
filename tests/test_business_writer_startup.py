"""Read-only startup checks using a real signed/activated SQLite handoff."""
import copy
from contextlib import contextmanager, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
from queue import Queue
import shutil
import sqlite3
import subprocess
import sys
from threading import Thread
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from assistant_mesh import business_writer_commit as commit
from assistant_mesh import business_writer_startup as startup
from assistant_mesh import business_writer_worker_claim as worker_claim
from assistant_mesh.business_journal import PREFIX, canonical, digest
from assistant_mesh.business_recovery import prepare_recovery
from assistant_mesh.business_writer_activation import activate_ledger
from assistant_mesh.business_writer_grant import Client, _expected
from assistant_mesh.business_writer_handoff import assemble_transfer, sign_source, sign_target
from assistant_mesh.business_writer_http import CREATE_FORMAT as HTTP_CREATE_FORMAT, FORMAT as HTTP_FORMAT, REPORT_FORMAT
from assistant_mesh.business_writer_reservation import RESERVE
from assistant_mesh.business_writer_task_admission import INTAKE_FORMAT
from assistant_mesh.server import API, serve
from assistant_mesh.worker_claim_receipts import CLAIM, RECEIPT, exact_claim_id, record_receipt
from tests.test_business_replication import BusinessReplicationTests


@unittest.skipUnless(shutil.which('ssh-keygen'), 'OpenSSH signing is required')
class BusinessWriterStartupTests(unittest.TestCase):
    def setUp(self):
        fixture = BusinessReplicationTests('test_recover_only_verified_rows_from_the_sealed_source')
        fixture.setUp(claim_receipts=True)
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.root = fixture.root
        for task_id in ('other-eligible', 'guarded-claim'):
            fixture.store.create_task(task_id, task_id=task_id, context={'session_scope': task_id})
        self.old_claim = exact_claim_id('original')
        with fixture.store.transaction() as db:
            record_receipt(db, 'fixture-worker', self.old_claim, None, fixture.store.clock())
        fixture.baseline()
        fixture.seal()
        template = fixture.template()
        dependencies, retained = {'fixture': 'dependency receipts'}, fixture.unknown
        plan = dict(operation_id='original-handoff', group='startup-fixture', scope='business-fixture',
                    source_holder='source', next_owner='target',
                    previous=dict(owner=None, epoch=0, head=dict(index=0, sha256='0' * 64)),
                    external_dependencies_manifest_sha256=digest(dependencies), retained_effects_sha256=digest(retained))
        source_key, target_key = (self.root / name for name in ('source-key', 'target-key'))
        for key in (source_key, target_key):
            subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)], check=True, timeout=15)
        source_pub, target_pub = (key.with_suffix('.pub') for key in (source_key, target_key))
        source = sign_source(plan, fixture.store.path, source_key)
        candidate = self.root / 'candidate.db'
        prepare_recovery(fixture.replica.path, template, candidate, source['body']['evidence']['checkpoint'])
        target = sign_target(plan, source, source_pub, fixture.replica.path, template, candidate, target_key)
        proposal = assemble_transfer(plan, source, target, source_pub, target_pub)
        self.grant, receipt = _expected(proposal, {'index': 1, 'term': 1})
        self.proposal = proposal
        operation_id = 'original-activation-barrier'
        confirmation = dict(receipt=receipt, members=[1, 2], barrier=dict(
            format='amita-quorum-digest/1', operation_id=operation_id,
            digest=digest([operation_id, digest(proposal)]), index=2, term=1))
        writer = self.root / 'writer'
        writer.mkdir(mode=0o700)
        with patch('assistant_mesh.business_writer_activation.confirm_grant', return_value=confirmation):
            proof = activate_ledger(plan, source, target, source_pub, target_pub, fixture.replica.path,
                                    template, candidate, writer, dependencies, retained, {})
        self.database = Path(proof['database'])
        self.config = dict(format=startup.CONFIG, holder='target', database=str(self.database),
            source_public_key=str(source_pub), target_public_key=str(target_pub),
            activation_sha256=digest(proof), sole_live_grant=receipt['grant'])
        for name, value in dict(plan=plan, source=source, target=target, activation=proof,
                                dependencies=dependencies, retained_effects=retained,
                                voter_config={'voters': []}).items():
            path = self.root / (name + '.json')
            path.write_text(canonical(value))
            path.chmod(0o600)
            self.config[name] = str(path)
        self.current = copy.deepcopy(confirmation)
        self.current['barrier']['operation_id'] = 'new-startup-barrier'
        self.current['barrier']['index'] = 3
        self.current['barrier']['digest'] = digest(['new-startup-barrier', digest(proposal)])

    def test_guarded_worker_claim_preserves_the_original_receipt_and_lease(self):
        def save(name, value):
            path = self.root / name
            path.write_text(value)
            path.chmod(0o600)
            return str(path)

        node = 'fixture-worker'
        worker_token = save('claim-worker', 'test worker ' + '0' * 32)
        other_token = save('claim-other', 'test other worker ' + '0' * 32)
        operator_token = save('claim-operator', 'test operator ' + '0' * 32)
        owner_token = save('claim-voter-owner', 'test voter owner ' + '0' * 32)
        voters = dict(voters=[dict(member=m, control_url='http://127.0.0.1:' + str(8000 + m),
                                   token_file=operator_token) for m in (1, 2)])
        Path(self.config['voter_config']).write_text(canonical(voters))
        policy = save('claim-startup.json', canonical(self.config))
        activation = json.loads(Path(self.config['activation']).read_text())

        def operation(task_id, claim_id=None):
            mutation = dict(format=worker_claim.MUTATION, claim_id=claim_id or exact_claim_id(task_id),
                            task_id=task_id, worker_node=node, source_epoch=0, capabilities=['leader'])
            reservation = dict(format=RESERVE, operation_id=mutation['claim_id'], grant=self.config['sole_live_grant'],
                               mutation_sha256=digest(mutation),
                               **{key: self.proposal[key] for key in ('role', 'group', 'scope')})
            original = worker_claim.capture_worker_claim_source(activation, self.proposal, reservation, mutation,
                                                               local_holder='target')
            return reservation, mutation, original

        def admitted(reservation):
            barrier = 'claim-majority-barrier'
            return dict(status='reservation_confirmed', receipt=activation['receipt'], members=[1, 2],
                        replica_writer_reservation=reservation['operation_id'],
                        command_receipt=dict(reservation, format='amita-replica-writer-reservation-receipt/1',
                                             index=3, term=1, status='applied', request_sha256=digest(reservation)),
                        barrier=dict(format='amita-quorum-digest/1', operation_id=barrier, index=4, term=1,
                                     digest=digest([barrier, digest(self.proposal), digest(reservation)])))

        reservation, mutation, original = operation('guarded-claim')
        body = {key: mutation[key] for key in ('task_id', 'source_epoch', 'claim_id')}
        lookup = dict(claim_id=body['claim_id'])
        guard = save('worker-claim-guard.json', canonical(dict(
            format=worker_claim.HTTP_FORMAT, startup_policy=policy, claim=mutation, reservation=reservation,
            original_source=original, command_member=1, owner_token_file=owner_token)))
        report = dict(format=commit.REPORT, task_id=body['task_id'], update_id='finish-guarded-claim',
                      epoch=1, node=node, checkpoint={'answer':'Worker result'}, result='Worker result',
                      status='completed', notification_mode='private')
        report_reservation = dict(reservation, operation_id='report-guarded-claim', mutation_sha256=digest(report))
        report_source = commit.capture_worker_report_source(activation, self.proposal, report_reservation,
                                                            report, local_holder='target')
        report_guard = save('worker-report-guard.json', canonical(dict(
            format=REPORT_FORMAT, startup_policy=policy, report=report, reservation=report_reservation,
            original_source=report_source, command_member=1, owner_token_file=owner_token)))
        report_id = dict(id=body['task_id'], epoch=1, update_id=report['update_id'],
                         operation_id=report_reservation['operation_id'])
        config = dict(port=0, database=str(self.database), activated_ledger_guard=[guard, report_guard], peers=[
            dict(role='worker', node=node, token_file=worker_token),
            dict(role='worker', node='another-worker', token_file=other_token),
            dict(role='operator', token_file=operator_token)])
        unconfirmed = ValueError('business_writer_mutation_unconfirmed:' + body['claim_id'])
        ready = Queue()
        before = self.fingerprint()
        with patch('assistant_mesh.server.Store', side_effect=AssertionError('unfenced Store opened')), \
                patch('assistant_mesh.server._start_channel', side_effect=AssertionError('channel started')), \
                patch.object(worker_claim, 'confirm_replica_mutation',
                             side_effect=[unconfirmed, admitted(reservation)]) as confirm:
            thread = Thread(target=serve, args=(config, lambda server, *_: ready.put(server)), daemon=True)
            thread.start()
            server = ready.get(timeout=5)
            try:
                url = 'http://127.0.0.1:' + str(server.server_port)
                worker, other, operator = (Client(dict(control_url=url, token_file=token))
                                           for token in (worker_token, other_token, operator_token))
                for client, route, payload, code in (
                        (other, CLAIM, body, 403), (other, RECEIPT, lookup, 403),
                        (operator, CLAIM, body, 403), (worker, '/v1/claim', {}, 403),
                        (worker, CLAIM, dict(body, task_id='other-eligible'), 400),
                        (worker, CLAIM, dict(body, source_epoch=1), 400),
                        (worker, RECEIPT, dict(claim_id=self.old_claim), 403)):
                    with self.assertRaises(HTTPError) as denied:
                        client.request(route, payload)
                    self.assertEqual(denied.exception.code, code)
                self.assertEqual('unknown', worker.request(RECEIPT, lookup)['status'])
                self.assertEqual('unknown', worker.request(worker_claim.SETTLE_ROUTE, lookup)['status'])
                confirm.assert_not_called()
                failed = worker.request(CLAIM, body)
                self.assertIsNone(failed['task'])
                self.assertIsNone(failed['receipt'])
                self.assertEqual(failed['reason'], 'majority_reservation_unconfirmed')
                self.assertEqual(self.fingerprint(), before)
                with self.assertRaises(ValueError):
                    worker_claim.confirm_worker_claim(failed, worker_node=node, **body)

                fresh = worker.request(CLAIM, body)
                assignment = worker_claim.confirm_worker_claim(fresh, worker_node=node, **body)
                self.assertEqual((assignment['id'], assignment['node'], assignment['epoch']), ('guarded-claim', node, 1))
                readback = worker.request(RECEIPT, lookup)
                self.assertEqual(fresh['receipt'], readback['receipt'])
                self.assertEqual(fresh['evidence_sha256'], readback['evidence_sha256'])
                self.assertTrue(readback['replayed'])
                self.assertIsNone(readback['task'])
                self.assertEqual(readback, worker.request(CLAIM, body))
                with self.assertRaises(ValueError):
                    worker_claim.confirm_worker_claim(readback, worker_node=node, **body)
                self.assertEqual(confirm.call_count, 2)

                def settle(transfer, command, **kwargs):
                    self.assertEqual(self.proposal, transfer)
                    self.assertEqual(body['claim_id'], command['reservation_operation_id'])
                    self.assertEqual(fresh['evidence_sha256'], command['evidence_sha256'])
                    return dict(status='settlement_confirmed', receipt=activation['receipt'], command_receipt=command)

                with patch.object(worker_claim, 'confirm_replica_mutation', side_effect=settle):
                    self.assertEqual('settled', worker.request(worker_claim.SETTLE_ROUTE, lookup)['status'])
                report_body = dict(report_id, **{key: report[key] for key in ('checkpoint', 'result', 'status')})
                with patch.object(commit, 'confirm_replica_mutation', return_value=admitted(report_reservation)):
                    completed = worker.request('/v1/task/update', report_body)
                self.assertEqual('committed', completed['status'])
                self.assertEqual(completed, operator.request('/v1/task/status', report_id))
            finally:
                server.shutdown()
                thread.join(timeout=5)

        with sqlite3.connect(self.database.as_uri() + '?mode=ro', uri=True) as db:
            self.assertEqual(('completed', 1, node), db.execute("SELECT status,epoch,node FROM tasks "
                                                             "WHERE id='guarded-claim'").fetchone())
            self.assertEqual(('pending', 0), db.execute("SELECT status,epoch FROM tasks "
                                                       "WHERE id='other-eligible'").fetchone())
            self.assertEqual(('needs_review', canonical(self.fixture.unknown)), db.execute(
                "SELECT status,checkpoint FROM tasks WHERE id='original'").fetchone())
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM " + PREFIX + "events "
                "WHERE table_name='worker_claim_receipts'").fetchone()[0])

        old_reservation, old_mutation, old_source = operation('original', self.old_claim)
        before = self.fingerprint()
        with patch.object(worker_claim, 'confirm_replica_mutation', side_effect=AssertionError('legacy receipt replayed')):
            old = worker_claim.commit_worker_claim(activation, self.proposal, old_reservation, old_mutation,
                local_holder='target', original_source=old_source, voters=voters, command_member=1,
                owner_token_file=Path(owner_token))
        self.assertEqual('recorded', old['status'])
        self.assertEqual(self.old_claim, old['receipt']['claim_id'])
        self.assertEqual(self.fingerprint(), before)

        pending, intended, pin = operation('other-eligible')
        args = activation, self.proposal, pending, intended
        source = dict(local_holder='target', original_source=pin)
        admission = dict(voters=voters, command_member=1, owner_token_file=Path(owner_token))

        def interrupted(db, key, value):
            if value['format'] == commit.COMMITTED:
                raise sqlite3.OperationalError('failed to commit claim receipt')
            commit._record(db, key, value)

        with patch.object(worker_claim, 'confirm_replica_mutation', return_value=admitted(pending)), \
                patch.object(worker_claim, '_record', side_effect=interrupted):
            with self.assertRaises(sqlite3.OperationalError):
                worker_claim.commit_worker_claim(*args, **source, **admission)
        with patch.object(worker_claim, 'confirm_replica_mutation', side_effect=AssertionError('unknown was replayed')):
            self.assertEqual(dict(status='unknown'), worker_claim.inspect_worker_claim(*args, **source))
            self.assertEqual(dict(status='unknown'), worker_claim.commit_worker_claim(*args, **source, **admission))
        with sqlite3.connect(self.database.as_uri() + '?mode=ro', uri=True) as db:
            self.assertEqual(('pending', 0), db.execute("SELECT status,epoch FROM tasks "
                                                       "WHERE id='other-eligible'").fetchone())
            self.assertIsNone(db.execute('SELECT 1 FROM worker_claim_receipts WHERE claim_id=?',
                                         (pending['operation_id'],)).fetchone())

    def test_operator_command_uses_the_live_grant_protocol(self):
        policy = self.root / 'startup-policy.json'
        policy.write_text(canonical(self.config))
        policy.chmod(0o600)
        token = self.root / 'voter-token'
        token.write_text('synthetic-operator-token-' + '0' * 32)
        token.chmod(0o600)
        voters = [dict(member=member, control_url='http://127.0.0.1:' + str(8000 + member),
                       token_file=str(token)) for member in (1, 2)]
        Path(self.config['voter_config']).write_text(canonical(dict(voters=voters)))
        barriers = []

        def request(client, path, body, *, timeout):
            self.assertEqual('/raft/manage', path)
            self.assertEqual(client.parsed_url.port, 8000 + body['member'])
            if body['action'] == 'propose':
                barriers.append(body['proposal'])
                return {'status': 'submitted_not_commit_receipt'}
            self.assertEqual('status', body['action'])
            receipts = {self.proposal['operation_id']: self.current['receipt']}
            applied = 2
            if barriers:
                barrier = barriers[0]
                applied = 3
                receipts[barrier['operation_id']] = dict(digest=barrier['digest'], index=applied, term=1)
            return dict(format='amita-raft-status/1', group=body['group'], scope=body['scope'], member=body['member'],
                        owner_read_consistency='local_durable_applied', enabled=True, core_closed=False, hold=None,
                        leader_hint=1, term=1, persisted_commit=applied, applied=applied,
                        replica_writer=self.grant, receipts=receipts)

        before = self.fingerprint()
        with patch.object(Client, 'request', autospec=True, side_effect=request):
            with redirect_stdout(io.StringIO()) as output:
                status = startup.main(['--config', str(policy)])
        self.assertEqual(0, status)
        result = json.loads(output.getvalue())
        self.assertEqual('preflight_only', result['status'])
        self.assertFalse(result['startup_authorized'])
        self.assertEqual(1, len(barriers))
        self.assertEqual(barriers[0]['operation_id'], result['current_confirmation']['barrier']['operation_id'])
        self.assertEqual([1, 2], result['current_confirmation']['members'])
        self.assertEqual(before, self.fingerprint())

        policy.chmod(0o644)
        with patch.object(Client, 'request', side_effect=AssertionError('invalid policy reached a voter')):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(2, startup.main(['--config', str(policy)]))
        denied = json.loads(output.getvalue())
        self.assertEqual('denied', denied['status'])
        self.assertEqual('business_writer_startup_private_file_required', denied['reason'])

    def test_cached_barrier_or_incomplete_majority_stays_closed(self):
        cached = json.loads(Path(self.config['activation']).read_text())
        cached = {key: cached[key] for key in ('receipt', 'barrier', 'members')}
        for confirmation, reason in ((cached, 'current_barrier_not_fresh'),
                                     (dict(self.current, members=[1, 1]), 'current_majority_invalid')):
            with self.subTest(reason=reason), patch.object(startup, 'confirm_grant', return_value=confirmation):
                with self.assertRaisesRegex(ValueError, reason):
                    startup.preflight(self.config)

    def test_guarded_operator_http_pause_preserves_the_original_operation(self):
        def save(name, value):
            path = self.root / name
            path.write_text(value)
            path.chmod(0o600)
            return str(path)

        operator = save('http-operator', 'test operator ' + '0' * 32)
        viewer = save('http-viewer', 'test viewer ' + '0' * 32)
        owner = save('voter-owner', 'test owner ' + '0' * 32)
        voters = dict(voters=[dict(member=member, control_url='http://127.0.0.1:' + str(8000 + member),
                                   token_file=operator) for member in (1, 2)])
        Path(self.config['voter_config']).write_text(canonical(voters))
        policy = save('http-startup-policy.json', canonical(self.config))
        activation = json.loads(Path(self.config['activation']).read_text())
        role, group, scope = (self.proposal[key] for key in ('role', 'group', 'scope'))
        identity = dict(id='child', operation_id='original-http-pause')
        reservation = dict(format=RESERVE, role=role, group=group, scope=scope, grant=self.config['sole_live_grant'],
                           operation_id=identity['operation_id'], mutation_sha256=digest(dict(format=commit.PAUSE, task_id='child')))
        source = commit.capture_task_pause_source(activation, self.proposal, reservation, 'child', local_holder='target')
        guard = save('http-guard.json', canonical(dict(format=HTTP_FORMAT, startup_policy=policy, task_id='child',
                     reservation=reservation, original_source=source, command_member=1, owner_token_file=owner)))
        config = dict(port=0, peers=[dict(role='operator', token_file=operator), dict(role='viewer', token_file=viewer)],
                      database=str(self.database))
        copied = self.root / 'copy-of-activated.db'
        shutil.copy2(self.database, copied)
        reservation_receipt = dict(reservation, format='amita-replica-writer-reservation-receipt/1',
                                   index=3, term=1, status='applied', request_sha256=digest(reservation))
        barrier = dict(format='amita-quorum-digest/1', operation_id='http-barrier', index=4, term=1,
                       digest=digest(['http-barrier', digest(self.proposal), digest(reservation)]))
        admission = dict(receipt=activation['receipt'], status='reservation_confirmed',
                         replica_writer_reservation=identity['operation_id'], command_receipt=reservation_receipt,
                         members=[1, 2], barrier=barrier)
        uncertain = ValueError('business_writer_mutation_unconfirmed:' + identity['operation_id'])
        ready = Queue()
        with patch('assistant_mesh.server.Store', side_effect=AssertionError('unfenced Store opened')), \
                patch('assistant_mesh.server._start_channel', side_effect=AssertionError('channel started')), \
                patch.object(commit, 'confirm_replica_mutation', side_effect=[uncertain, admission]) as confirm:
            for path in (self.database, copied):
                with self.assertRaisesRegex(ValueError, 'activated_guard_required'):
                    API(dict(config, database=str(path)))
            config['activated_ledger_guard'] = guard
            thread = Thread(target=serve, args=(config, lambda server, *_: ready.put(server)), daemon=True)
            thread.start()
            server = ready.get(timeout=5)
            try:
                url = 'http://127.0.0.1:' + str(server.server_port)
                operator_client = Client(dict(control_url=url, token_file=operator))
                viewer_client = Client(dict(control_url=url, token_file=viewer))
                pause = dict(identity, command='pause')
                control, status = '/v1/task/control', '/v1/task/status'
                for client, path, body, code in (
                        (viewer_client, control, pause, 403), (viewer_client, status, identity, 403),
                        (operator_client, control, dict(pause, command='resume'), 400),
                        (operator_client, control, dict(pause, operation_id='wrong-original'), 400),
                        (operator_client, control, dict(pause, id='original'), 400),
                        (operator_client, '/v1/notify', {}, 403)):
                    with self.assertRaises(HTTPError) as denied:
                        client.request(path, body)
                    self.assertEqual(denied.exception.code, code)
                unknown = dict(format=HTTP_FORMAT, status='unknown', operation_id=identity['operation_id'])
                self.assertEqual(operator_client.request(status, identity), unknown)
                with patch('assistant_mesh.business_writer_http.confirm_replica_mutation') as settle:
                    denied = operator_client.request('/v1/task/settle', identity)
                    self.assertEqual(denied['reason'], 'original_outcome_unconfirmed')
                    settle.assert_not_called()
                confirm.assert_not_called()
                self.assertEqual(operator_client.request(control, pause),
                                 dict(unknown, reason='majority_reservation_unconfirmed'))
                self.assertEqual(operator_client.request(status, identity), unknown)
                cli_config = save('http-client.json', canonical(dict(control_url=url, token_file=operator)))
                def cli(command):
                    return subprocess.run((sys.executable, '-m', 'assistant_mesh.cli', '--config', cli_config,
                        command, '--task-id', identity['id'], '--operation-id', identity['operation_id']),
                        text=True, capture_output=True, timeout=10, check=True)
                committed = json.loads(cli('task-pause').stdout)
                self.assertEqual(committed['status'], 'committed')
                self.assertEqual(committed['receipt']['result'], dict(id='child', status='paused'))
                self.assertEqual(committed['receipt']['binding']['operation_id'], identity['operation_id'])
                self.assertEqual(committed['evidence_sha256'], digest(committed['receipt']))
                self.assertEqual(operator_client.request(status, identity), committed)
                self.assertEqual(operator_client.request(control, pause), committed)
                self.assertEqual(json.loads(cli('task-status').stdout), committed)
                self.assertEqual(json.loads(cli('task-pause').stdout), committed)
                self.assertEqual(confirm.call_count, 2)
                confirm.assert_called_with(self.proposal, reservation, voters, command_member=1,
                                           owner_token_file=Path(owner), timeout=15)

                settlements = []
                def reconcile(proposal, command, **configuration):
                    self.assertEqual(self.proposal, proposal)
                    self.assertEqual(1, configuration['command_member'])
                    self.assertEqual('amita-replica-writer-settle/1', command['format'])
                    self.assertEqual(identity['operation_id'], command['reservation_operation_id'])
                    self.assertEqual(committed['evidence_sha256'], command['evidence_sha256'])
                    self.assertEqual('committed', command['outcome'])
                    settlements.append(command)
                    if len(settlements) == 1:
                        raise TimeoutError()
                    return dict(status='settlement_confirmed', receipt=activation['receipt'],
                                command_receipt=dict(command, status='applied', index=5, term=1))
                with patch('assistant_mesh.business_writer_http.confirm_replica_mutation', side_effect=reconcile):
                    first = operator_client.request('/v1/task/settle', identity)
                    final = operator_client.request('/v1/task/settle', identity)
                self.assertEqual('unknown', first['status'])
                self.assertEqual('settled', final['status'])
                self.assertEqual(first['settlement_operation_id'], final['settlement_operation_id'])
                self.assertEqual(settlements[0], settlements[1])
                self.assertEqual(committed, operator_client.request(status, identity))

                # Reusing the same activation output with an older file cannot
                # replay a committed pause or provide its historical response.
                self.database.rename(self.root / 'original-activated.db')
                copied.replace(self.database)
                unavailable = dict(unknown, reason='activated_ledger_operation_unavailable')
                self.assertEqual(operator_client.request(status, identity), unavailable)
                self.assertEqual(operator_client.request(control, pause), unavailable)
                self.assertEqual(confirm.call_count, 2)
            finally:
                server.shutdown()
                thread.join(timeout=5)
            with self.assertRaisesRegex(ValueError, 'original_source_file_required'):
                API(config)

    def fingerprint(self):
        return hashlib.sha256(self.database.read_bytes()).hexdigest()

    def test_guarded_worker_report_binds_worker_epoch_and_completes_once(self):
        def save(name, value):
            path = self.root / name
            path.write_text(value)
            path.chmod(0o600)
            return str(path)

        worker = {'role': 'worker', 'node': 'original-worker'}
        worker_token = save('report-worker', 'fixture worker ' + '0' * 32)
        operator = save('report-operator', 'fixture operator ' + '0' * 32)
        voters = {'voters': [dict(member=member, control_url='http://127.0.0.1:' + str(8000 + member),
                                   token_file=operator) for member in (1, 2)]}
        Path(self.config['voter_config']).write_text(canonical(voters))
        policy = save('report-policy.json', canonical(self.config))
        activation = json.loads(Path(self.config['activation']).read_text())
        with sqlite3.connect(self.database) as db:
            db.execute('PRAGMA recursive_triggers=ON')
            deadline = time.time() + 60
            db.execute('UPDATE leader SET node=?,epoch=2,deadline=?', (worker['node'], deadline))
            db.execute("UPDATE tasks SET status='running',node=?,epoch=4,leader_epoch=2,deadline=? WHERE id='child'",
                       (worker['node'], deadline))

        def mount(update_id, epoch):
            report = dict(format=commit.REPORT, task_id='child', update_id=update_id, epoch=epoch,
                          node=worker['node'], checkpoint={'answer': 'Fixture result'}, result='Fixture result',
                          status='completed', notification_mode='private')
            reservation = dict({key: self.proposal[key] for key in ('role', 'group', 'scope')}, format=RESERVE,
                               operation_id='op-' + update_id, mutation_sha256=digest(report),
                               grant=self.config['sole_live_grant'])
            source = commit.capture_worker_report_source(activation, self.proposal, reservation, report,
                                                         local_holder='target')
            guard = save(update_id + '.json', canonical(dict(format=REPORT_FORMAT, startup_policy=policy,
                         report=report, reservation=reservation, original_source=source, command_member=1,
                         owner_token_file=operator)))
            api = API(dict(port=0, peers=[dict(worker, token_file=worker_token),
                                         dict(role='operator', token_file=operator)],
                           activated_ledger_guard=guard))
            identity = dict(id=report['task_id'], update_id=update_id, epoch=epoch,
                            operation_id=reservation['operation_id'])
            admission = dict(status='reservation_confirmed', receipt=activation['receipt'],
                             replica_writer_reservation=reservation['operation_id'], command_receipt=reservation,
                             members=[1, 2], barrier=self.current['barrier'])
            payload = dict(identity, **{key: report[key] for key in ('checkpoint', 'result', 'status')})
            return api, identity, payload, admission

        api, identity, payload, admission = mount('original-finish', 4)
        route = '/v1/task/update'
        with patch.object(commit, 'confirm_replica_mutation',
                          side_effect=[TimeoutError(), admission]) as confirm:
            with self.assertRaises(PermissionError):
                api.dispatch('POST', route, payload, dict(worker, node='foreign-worker'))
            with self.assertRaises(PermissionError):
                api.dispatch('POST', route, payload, {'role': 'operator'})
            with self.assertRaises(ValueError):
                api.dispatch('POST', route, dict(payload, result='altered'), worker)
            self.assertEqual('unknown', api.dispatch('POST', route, payload, worker)['status'])
            with sqlite3.connect(self.database) as db:
                self.assertEqual(('running', None), db.execute("SELECT status,result FROM tasks WHERE id='child'").fetchone())
            committed = api.dispatch('POST', route, payload, worker)
            self.assertEqual('committed', committed['status'])
            self.assertEqual(dict(ok=True, id='child', node=worker['node'], epoch=4, update_id='original-finish'),
                             committed['receipt']['result'])
            self.assertEqual(committed, api.dispatch('POST', route, payload, worker))
            self.assertEqual(committed, api.dispatch('POST', '/v1/task/status', identity, {'role': 'operator'}))
            self.assertEqual(2, confirm.call_count)
        with sqlite3.connect(self.database) as db:
            self.assertEqual(('completed', 'Fixture result'),
                             db.execute("SELECT status,result FROM tasks WHERE id='child'").fetchone())

        stale, stale_id, stale_body, stale_admission = mount('stale-report', 3)
        with patch.object(commit, 'confirm_replica_mutation', return_value=stale_admission):
            excluded = stale.dispatch('POST', route, stale_body, worker)
        self.assertEqual('not_executed', excluded['status'])
        self.assertEqual(excluded, stale.dispatch('POST', '/v1/task/status', stale_id, worker))

    def test_enrolled_operator_intake_persists_each_original_task_before_reservation(self):
        def save(name, value):
            path = self.root / name
            path.write_text(value)
            path.chmod(0o600)
            return str(path)

        operator = save('intake-operator', 'fixture operator ' + '0' * 32)
        owner = save('intake-voters-owner', 'fixture voter owner ' + '0' * 32)
        viewers = {'role': 'viewer'}
        peer = {'role': 'operator'}
        voters = {'voters': [dict(member=member, control_url='http://127.0.0.1:' + str(8000 + member),
                                   token_file=operator) for member in (1, 2)]}
        Path(self.config['voter_config']).write_text(canonical(voters))
        activation = json.loads(Path(self.config['activation']).read_text())
        policy = save('intake-startup.json', canonical(self.config))
        directory = self.root / 'intents'
        directory.mkdir(mode=0o700)
        stat = self.database.stat()
        ledger_file = dict(device=stat.st_dev, inode=stat.st_ino, activation_sha256=digest(activation))
        guard = save('intake-guard.json', canonical(dict(format=INTAKE_FORMAT, startup_policy=policy, command_member=1,
                     owner_token_file=owner, intent_directory=str(directory), ledger_file=ledger_file)))
        config = dict(port=0, peers=[dict(peer, token_file=operator)], activated_ledger_guard=guard,
                      database=str(self.database))
        identity = dict(id='new-on-active-receiver', operation_id='original-intake-op', request_id='original-intake-request')
        payload = dict(identity, input='Private exact owner task', required=['leader'], context={})
        unknown = dict(identity, format=HTTP_CREATE_FORMAT, status='unknown')
        path = directory / (digest(identity['operation_id']) + '.json')
        confirms = []

        def reserve(transfer, reservation, configured_voters, **options):
            self.assertEqual(self.proposal, transfer)
            self.assertEqual(voters, configured_voters)
            self.assertEqual(1, options['command_member'])
            self.assertEqual(0o600, path.stat().st_mode & 0o777)
            intent = json.loads(path.read_text())
            self.assertEqual(identity, intent['identity'])
            self.assertEqual(reservation, intent['reservation'])
            confirms.append(reservation)
            if len(confirms) == 1:
                raise ValueError('business_writer_mutation_unconfirmed:' + identity['operation_id'])
            return dict(receipt=activation['receipt'], status='reservation_confirmed', members=[1, 2],
                        command_receipt=reservation, barrier=self.current['barrier'],
                        replica_writer_reservation=identity['operation_id'])

        with patch.object(commit, 'confirm_replica_mutation', side_effect=reserve):
            api = API(config)
            self.assertEqual(unknown, api.dispatch('POST', '/v1/task/status', identity, peer))
            with self.assertRaises(PermissionError):
                api.dispatch('POST', '/v1/tasks', payload, viewers)
            self.assertFalse(path.exists())
            self.assertEqual(dict(unknown, reason='majority_reservation_unconfirmed'),
                             api.dispatch('POST', '/v1/tasks', payload, peer))
            api = API(config)
            with self.assertRaisesRegex(ValueError, 'original_intent_changed'):
                api.dispatch('POST', '/v1/tasks', dict(payload, input='Different content'), peer)
            with patch('assistant_mesh.business_writer_http.confirm_replica_mutation',
                       return_value=dict(receipt=activation['receipt'], status='settlement_confirmed',
                                         command_receipt={'fixture': 'confirmed'})) as settle:
                result = api.dispatch('POST', '/v1/tasks', payload, peer)
            self.assertEqual(('committed', 'settled'), (result['status'], result['settlement']))
            self.assertEqual(result['evidence_sha256'], settle.call_args.args[1]['evidence_sha256'])
            self.assertEqual(result['receipt'], api.dispatch('POST', '/v1/task/status', identity, peer)['receipt'])
            self.assertEqual(confirms[0], confirms[1])

        moved = self.database.with_name('original-live.db')
        self.database.rename(moved)
        shutil.copy2(moved, self.database)
        with self.assertRaisesRegex(ValueError, 'original_ledger_required'):
            API(config)
        remote = dict(payload, id='new-after-copy', operation_id='new-op-after-copy', request_id='new-receipt')
        with self.assertRaisesRegex(ValueError, 'original_ledger_required'):
            api.dispatch('POST', '/v1/tasks', remote, peer)

    @contextmanager
    def _enrolled_workers(self, *, codex_sessions=False, native_task=None):
        from assistant_mesh.business_writer_worker_admission import WORKER_INTAKE_FORMAT
        from assistant_mesh.business_writer_reservation import FORMATS, SETTLE

        def save(name, value):
            path = self.root / name
            path.write_text(value)
            path.chmod(0o600)
            return str(path)

        tokens = {name: save(name, name + '0' * 32) for name in ('operator', 'worker', 'other', 'outsider', 'owner')}
        voters = dict(voters=[dict(member=m, control_url='http://127.0.0.1:' + str(8000 + m),
                                   token_file=tokens['operator']) for m in (1, 2)])
        Path(self.config['voter_config']).write_text(canonical(voters))
        activation = json.loads(Path(self.config['activation']).read_text())
        directory = self.root / 'intents'
        directory.mkdir(mode=0o700)
        stat = self.database.stat()
        common = dict(startup_policy=save('startup.json', canonical(self.config)), command_member=1,
                      intent_directory=str(directory), owner_token_file=tokens['owner'],
                      ledger_file=dict(device=stat.st_dev, inode=stat.st_ino, activation_sha256=digest(activation)))
        peers = {name: dict(role='worker', node=name, token_file=tokens[name])
                 for name in ('worker', 'other', 'outsider')}
        peers['operator'] = dict(role='operator', token_file=tokens['operator'])
        policy = dict(common, format=WORKER_INTAKE_FORMAT, workers={'worker': ['compute'], 'other': ['read']})
        if codex_sessions:
            policy['codex_session_workers'] = ['worker']
        if native_task:
            policy['codex_native_tasks'] = {'worker': native_task}
        config = dict(port=0, database=str(self.database), peers=list(peers.values()),
                      activated_ledger_guard=[save('roots.json', canonical(dict(common, format=INTAKE_FORMAT))),
                                              save('workers.json', canonical(policy))])
        with self.assertRaisesRegex(ValueError, 'worker_intake_peer_required'):
            API(dict(config, peers=list(peers.values()) + [dict(peers['worker'], token_file=tokens['owner'])]))
        calls = []
        lost = {'report'}
        def majority(transfer, command, *args, **kwargs):
            self.assertEqual(transfer, self.proposal)
            original = command.get('reservation_operation_id', command['operation_id'])
            intent = json.loads((directory / (digest(original) + '.json')).read_text())
            calls.append(command)
            if command['format'] == SETTLE:
                if original in lost:
                    lost.remove(original)
                    raise TimeoutError()
                receipt = dict(command, format=FORMATS[SETTLE], status='applied', index=4 + len(calls),
                               term=1, request_sha256=digest(command))
                return dict(receipt=activation['receipt'], status='settlement_confirmed', command_receipt=receipt)
            self.assertEqual(command, intent['reservation'])
            return dict(receipt=activation['receipt'], status='reservation_confirmed', members=[1, 2],
                        command_receipt=command, barrier=self.current['barrier'], replica_writer_reservation=original)

        ready = Queue()
        with patch.object(commit, 'confirm_replica_mutation', side_effect=majority), \
                patch.object(worker_claim, 'confirm_replica_mutation', side_effect=majority), \
                patch('assistant_mesh.business_writer_http.confirm_replica_mutation', side_effect=majority):
            thread = Thread(target=serve, args=(config, lambda server, *_: ready.put(server)), daemon=True)
            thread.start()
            server = ready.get(timeout=5)
            try:
                url = 'http://127.0.0.1:' + str(server.server_port)
                worker, other, outsider, operator = (Client(dict(control_url=url, token_file=tokens[name]))
                    for name in ('worker', 'other', 'outsider', 'operator'))
                yield worker, other, outsider, operator, config, peers, calls, lost, digest(activation)
            finally:
                server.shutdown()
                thread.join(timeout=5)

    def test_enrolled_workers_claim_new_work_and_report_on_the_original_receiver(self):
        with self._enrolled_workers() as (worker, other, outsider, operator, config, peers, calls, _, _):
            create = dict(id='fresh', request_id='fresh-request', operation_id='fresh-create',
                          input='New work', required=['compute'], context={'session_scope': 'fresh'})
            self.assertEqual('settled', operator.request('/v1/tasks', create)['settlement'])
            poll = dict(claim_id='c1-{}-{}'.format(int(time.time()), 'a' * 32))
            report = dict(id='fresh', operation_id='report', epoch=1, update_id='finish')
            body = dict(report, status='completed', checkpoint={'done': True}, result='Done')
            update, status, settle = '/v1/task/update', '/v1/task/status', '/v1/task/settle'
            for client, route, payload, code in (
                    (worker, CLAIM, dict(poll, capabilities=['leader']), 400),
                    (worker, CLAIM, dict(poll, worker_node='other'), 400),
                    (operator, CLAIM, poll, 403), (outsider, CLAIM, poll, 403),
                    (worker, '/v1/claim', {}, 403), (worker, update, body, 403)):
                with self.assertRaises(HTTPError) as denied:
                    client.request(route, payload)
                self.assertEqual(code, denied.exception.code)
            self.assertEqual(2, len(calls))
            self.assertEqual('unknown', worker.request(RECEIPT, poll)['status'])
            empty = dict(claim_id=exact_claim_id('fresh'), source_epoch=0, task_id='fresh')
            response = other.request(CLAIM, empty)
            self.assertEqual(('committed', 'settled', None),
                             (response['status'], response['settlement'], response['task']))
            self.assertEqual('empty', other.request(RECEIPT, dict(claim_id=empty['claim_id'], reconcile=True))['phase'])
            fresh = worker.request(CLAIM, poll)
            self.assertEqual(('committed', 'settled'), (fresh['status'], fresh['settlement']))
            task = worker_claim.confirm(fresh, poll['claim_id'])
            self.assertEqual(('fresh', 1, 'worker'), (task['id'], task['epoch'], task['node']))
            for route, payload in ((RECEIPT, poll), (CLAIM, poll), (update, body)):
                with self.assertRaises(HTTPError) as denied:
                    other.request(route, payload)
                self.assertEqual(403, denied.exception.code)
            saved = len(calls)
            restarted = API(config)
            replay = restarted.dispatch('POST', CLAIM, poll, peers['worker'])
            self.assertTrue(replay['replayed'])
            self.assertIsNone(replay['task'])
            self.assertEqual(fresh['receipt'], replay['receipt'])
            self.assertEqual(replay, worker.request(RECEIPT, poll))
            self.assertEqual(saved, len(calls))

            result = worker.request(update, body)
            self.assertEqual(('committed', 'unknown'), (result['status'], result['settlement']))
            self.assertEqual(result['receipt'], operator.request(status, report)['receipt'])
            saved = len(calls)
            self.assertEqual(result['receipt'], restarted.dispatch('POST', update, body, peers['worker'])['receipt'])
            with self.assertRaises(HTTPError) as denied:
                worker.request(update, dict(body, result='changed'))
            self.assertEqual(400, denied.exception.code)
            self.assertEqual(saved, len(calls))
            self.assertEqual('settled', worker.request(settle, report)['status'])
            self.assertEqual(calls[-1], calls[-2])
            self.assertEqual('assignment_fenced', worker.request(RECEIPT, dict(poll, reconcile=True))['phase'])
            stale = worker.request(update, dict(body, update_id='stale', operation_id='stale', result='changed'))
            self.assertEqual(('not_executed', 'settled'), (stale['status'], stale['settlement']))
            with sqlite3.connect(self.database) as db:
                self.assertEqual(('completed', 'Done', 1), db.execute(
                    "SELECT status,result,attempts FROM tasks WHERE id='fresh'").fetchone())
                self.assertEqual(('pending', 0), db.execute(
                    "SELECT status,epoch FROM tasks WHERE id='other-eligible'").fetchone())

    def test_rolling_worker_uses_pinned_intake_and_reconciles_original_report_after_restart(self):
        from types import SimpleNamespace
        from assistant_mesh.business_writer_worker_admission import WORKER_ROUTE
        from assistant_mesh.business_writer_worker_client import ActivatedWorkerClient, UPDATE, STATUS, REPORT_SETTLE
        from assistant_mesh.rolling_worker import ClaimGate
        from assistant_mesh.worker import Worker
        from tests.test_rolling_runtime import _Session

        reports = self.root / 'private-reports'
        reports.mkdir(mode=0o700)
        with self._enrolled_workers() as (client, _, _, operator, _, _, calls, lost, pin):
            config = dict(node_id='worker', durable_worker_claims=True,
                          activated_worker=dict(activation_sha256=pin, report_directory=str(reports)))
            session = _Session()
            with self.assertRaisesRegex(ValueError, 'native_history_and_coordination_unavailable'):
                ClaimGate.for_worker(Worker(config, client=client), session)
            with self.assertRaises(HTTPError) as denied:
                client.request(WORKER_ROUTE, dict(worker_node='worker', activation_sha256='0' * 64,
                    route=CLAIM, request=dict(claim_id='c1-{}-{}'.format(int(time.time()), '0' * 32))))
            self.assertEqual(403, denied.exception.code)
            self.assertFalse(calls)
            operator.request('/v1/tasks', dict(id='original-core', operation_id='create-core',
                request_id='core-request', input='Work', required=['compute'], context={'session_scope': 'core'}))
            submitted = []
            identity = dict(id='original-core', epoch=1, operation_id='core-report-op', update_id='original-update')

            def dispatch(route, envelope):
                self.assertEqual(WORKER_ROUTE, route)
                action, body = envelope['route'], envelope['request']
                submitted.append((action, body))
                if action == CLAIM:
                    self.assertEqual(('admit', {'claim': body['claim_id']}), session.actions[-1])
                    lost.add(body['claim_id'])  # first settlement reply is lost
                if action == UPDATE:
                    intent = json.loads((reports / (digest(body['operation_id']) + '.json')).read_text())
                    self.assertEqual('unknown', intent['status'])
                    self.assertEqual({k: body[k] for k in identity}, intent['identity'])
                    self.assertEqual(submitted[0][1]['claim_id'], intent['claim_id'])
                if action == STATUS:
                    raise TimeoutError('status unavailable')
                response = client.request(route, envelope)
                if action == UPDATE and body['status'] == 'completed':
                    raise TimeoutError('lost final acknowledgement')
                return response

            core = SimpleNamespace(config=config, client=SimpleNamespace(request=dispatch))
            gate = ClaimGate.for_worker(core, session)
            worker = Worker(config, client=gate)
            worker.tick(force=True)
            worker.current = gate.request('/v1/claim', {})['task']
            self.assertEqual('original-core', worker.current['id'])
            self.assertEqual([CLAIM, worker_claim.SETTLE_ROUTE], [item[0] for item in submitted])
            worker.current['checkpoint']['operation_id'] = 'original-native-id'
            worker.tick(force=True, require_ack=True)
            self.assertEqual('original-native-id', gate.task['checkpoint']['operation_id'])
            final = dict(identity, checkpoint={'side_effect_started': False}, status='completed', result='Private answer')
            with self.assertRaises(TimeoutError):
                gate.request(UPDATE, final)
            self.assertTrue(gate.unknown)
            with self.assertRaises(ValueError):
                gate.request(UPDATE, dict(id='original-core', epoch=1, status='needs_review'))
            self.assertEqual(identity, submitted[-1][1])
            self.assertEqual([UPDATE, UPDATE, STATUS], [item[0] for item in submitted[2:]])
            path = reports / (digest('core-report-op') + '.json')
            self.assertEqual('unknown', json.loads(path.read_text())['status'])
            self.assertNotIn('Private answer', path.read_text())
            lost.add('core-report-op')
            with self.assertRaisesRegex(ValueError, 'settlement_unconfirmed'):
                ActivatedWorkerClient(config, client).reconcile_report('core-report-op')
            pending = json.loads(path.read_text())
            self.assertEqual(('unknown', 'committed', 'unknown'),
                             (pending['status'], pending['outcome'], pending['settlement']))
            saved = len(calls)
            with patch.object(client, 'request', wraps=client.request) as observed:
                reconciled = ActivatedWorkerClient(config, client).reconcile_report('core-report-op')
                self.assertEqual([(STATUS, identity), (REPORT_SETTLE, identity)],
                    [(call.args[1]['route'], call.args[1]['request']) for call in observed.call_args_list])
            self.assertEqual(('committed', 'settled'), (reconciled['status'], reconciled['settlement']))
            self.assertEqual(pending['evidence_sha256'], reconciled['evidence_sha256'])
            self.assertEqual(calls[-1], calls[-2])
            self.assertEqual(saved + 1, len(calls))
            self.assertEqual('core-report-op', calls[-1]['reservation_operation_id'])
            with sqlite3.connect(self.database) as db:
                self.assertEqual(('completed', 'Private answer', 1), db.execute(
                    "SELECT status,result,attempts FROM tasks WHERE id='original-core'").fetchone())

    def test_activated_worker_native_history_prefix_and_call_reconciliation(self):
        from types import SimpleNamespace
        from assistant_mesh import sessions
        from assistant_mesh.business_writer_worker_client import UPDATE, STATUS
        from assistant_mesh.business_writer_worker_admission import WORKER_ROUTE
        from assistant_mesh.rolling_worker import ClaimGate
        from tests.test_rolling_runtime import _Session

        reports = self.root / 'private-session-reports'
        reports.mkdir(mode=0o700)
        thread = '01a116fc-8aae-7001-a0e2-07a1073c5bcb'
        scope = 'test-session-scope'
        with self._enrolled_workers(codex_sessions=True) as (client, other, _, operator, _, _, calls, _, pin):
            config = dict(node_id='worker', durable_worker_claims=True,
                          activated_worker=dict(activation_sha256=pin, report_directory=str(reports), codex_sessions=True))
            writes, readbacks = [], []

            def request(route, envelope):
                body = envelope['request']
                if envelope['route'] == '/v1/session' and body['action'] != 'download':
                    writes.append(body)
                if envelope['route'] == STATUS:
                    readbacks.append(body['operation_id'])
                reply = client.request(route, envelope)
                if envelope['route'] == '/v1/session' and body['action'] == 'commit':
                    raise TimeoutError('committed session response lost')
                return reply

            def claim(name):
                operator.request('/v1/tasks', dict(id=name, operation_id='create-' + name,
                    request_id='request-' + name, input='Private task', required=['compute'], context={'session_scope': scope}))
                core = SimpleNamespace(config=config, client=SimpleNamespace(request=request))
                gate = ClaimGate.for_worker(core, _Session())
                task = gate.request('/v1/claim', {})['task']
                self.assertEqual(name, task['id'])
                return gate, task

            def checkpoint(gate, task, turn):
                state = dict(harness='codex', thread_id=thread, turn_id=turn, codex_node='worker')
                gate.request(UPDATE, dict(id=task['id'], epoch=task['epoch'], checkpoint=state))
                return state

            def events(turn):
                return ''.join(canonical(dict(type='event_msg', payload=dict(type=kind, turn_id=turn))) + '\n'
                               for kind in ('task_started', 'task_complete')).encode()

            meta = (canonical(dict(type='session_meta', payload=dict(id=thread, timestamp='2026-12-10T01:02:03Z'))) + '\n').encode()
            history = meta + events('first-turn') + (canonical(dict(type='compacted', data=os.urandom(78000).hex())) + '\n').encode()
            source = self.root / 'private-original.jsonl'
            source.write_bytes(history)
            source.chmod(0o600)
            gate, task = claim('first-native')
            state = checkpoint(gate, task, 'first-turn')
            ack = sessions.save(gate, task, 'worker', 'codex', state, source)
            self.assertTrue(ack['saved'] and ack['artifact_saved'])
            self.assertEqual(scope, ack['scope'])
            self.assertEqual([writes[-1]['operation_id']], readbacks)
            self.assertGreaterEqual(len(writes), 3)
            for call in writes:
                path = self.root / 'intents' / (digest(call['operation_id']) + '.json')
                mutation = json.loads(path.read_text())['session']
                self.assertEqual(digest(call['payload']), mutation['payload_sha256'])
                self.assertNotIn('payload', mutation)
            gate.request(UPDATE, dict(id=task['id'], epoch=task['epoch'], status='completed',
                                      checkpoint={'side_effect_started': False}))
            gate, task = claim('second-native')
            restored = Path(sessions.restore(gate, task, self.root / 'sessions'))
            self.assertEqual(history, restored.read_bytes())
            self.assertEqual(0o600, restored.stat().st_mode & 0o777)
            before = len(calls)
            bad = dict(writes[0], action='download', payload=dict(part=0, harness='codex'))
            with self.assertRaises(HTTPError) as denied:
                other.request(WORKER_ROUTE, dict(gate.binding, worker_node='other', route='/v1/session', request=bad))
            self.assertEqual(403, denied.exception.code)
            with self.assertRaises(HTTPError):
                gate.original._send('/v1/session', dict(gate.assignment, task_scope='another-scope', action='download',
                    operation_id='foreign-read', update_id='codex-session-' + digest([gate.assignment['claim_id'], 'download', 0]),
                    payload=dict(part=0, harness='codex')))
            self.assertEqual(before, len(calls))

            state = checkpoint(gate, task, 'second-turn')
            history += events('second-turn')
            restored.write_bytes(history)
            sessions.save(gate, task, 'worker', 'codex', state, restored)
            self.assertEqual([c['operation_id'] for c in writes if c['action'] == 'commit'], readbacks)
            gate.request(UPDATE, dict(id=task['id'], epoch=task['epoch'], status='completed',
                                      checkpoint={'side_effect_started': False}))
            gate, task = claim('third-native')
            self.assertEqual(history, Path(sessions.restore(gate, task, self.root / 'sessions')).read_bytes())
            state = checkpoint(gate, task, 'third-turn')
            original = task['sessions']['codex']['artifact']
            restored.write_bytes(meta + events('third-turn'))  # Same thread, missing the original prefix.
            with self.assertRaisesRegex(ValueError, 'report_unconfirmed'):
                sessions.save(gate, task, 'worker', 'codex', state, restored)
            self.assertTrue(gate.unknown)
            self.assertFalse(any(c['operation_id'] == writes[-1]['operation_id'] for c in calls))
            with sqlite3.connect(self.database) as db:
                self.assertEqual(original, db.execute('SELECT artifact FROM native_sessions WHERE scope=?', (scope,)).fetchone()[0])

    def test_single_turn_worker_consumes_original_steer_and_seals_before_final_report(self):
        from types import SimpleNamespace
        from assistant_mesh.business_writer_worker_native import native_digest, STEERING, ENQUEUE
        from assistant_mesh.business_writer_worker_client import REPORT_SETTLE, STATUS, UPDATE
        from assistant_mesh.codex import Codex
        from assistant_mesh.rolling_worker import ClaimGate
        from assistant_mesh.worker import Worker
        from tests.test_rolling_runtime import _Session

        task = dict(id='isolated-native', input='Return a private answer', required=['compute'],
                    context={'session_scope': 'isolated-native-scope'})
        target = native_digest(task)
        reports = self.root / 'native-reports'
        reports.mkdir(mode=0o700)
        source = self.root / 'native-turn.jsonl'
        thread = '01a116fc-8aae-7001-a0e2-07a1073c5bcb'
        calls, steers = [], []
        with self._enrolled_workers(codex_sessions=True, native_task=target) as (client, _, _, operator, _, _, votes, lost, pin):
            config = dict(node_id='worker', durable_worker_claims=True, seal_plain_native_turn=True,
                          codex=dict(native_transport='unix',
                sandbox='read-only', approval_policy='never', auth_home=str(self.root), workspace=str(self.root)),
                activated_worker=dict(activation_sha256=pin, report_directory=str(reports),
                                      codex_sessions=True, native_task_sha256=target))
            for name in ('unselected', task['id']):
                operator.request('/v1/tasks', dict(task, id=name, operation_id='create-' + name,
                    request_id='request-' + name, context=dict(session_scope=name + '-scope')))

            def request(route, envelope):
                body = envelope['request']
                calls.append((envelope['route'], body))
                response = client.request(route, envelope)
                if envelope['route'] == STEERING and body['action'] == 'ack':
                    raise TimeoutError('steer acknowledgement lost')
                return response

            def enqueue():
                original = dict(activation_sha256=pin, id=task['id'], epoch=1, request_id='original-steer')
                message = dict(original, text='Include the original note')
                identity = dict(id=task['id'], epoch=1, update_id='original-steer', operation_id='original-steer')
                with self.assertRaises(HTTPError) as denied:
                    client.request(ENQUEUE, message)
                self.assertEqual(403, denied.exception.code)
                self.assertEqual('unknown', operator.request(STATUS, identity)['status'])
                lost.add('original-steer')
                issued = operator.request(ENQUEUE, message)
                self.assertEqual(('committed', 'unknown'), (issued['status'], issued['settlement']))
                self.assertEqual(dict(id='original-steer', state='queued'), issued['coordination'])
                before = len(votes)
                observed = operator.request(STATUS, identity)
                self.assertEqual(issued['receipt'], observed['receipt'])
                self.assertNotIn('coordination', observed)
                with self.assertRaises(HTTPError):
                    operator.request(ENQUEUE, dict(original, text='Conflicting note'))
                self.assertEqual(before, len(votes))
                self.assertEqual('settled', operator.request(REPORT_SETTLE, identity)['status'])
                self.assertEqual(votes[-2], votes[-1])
                self.assertEqual('settled', operator.request(ENQUEUE, dict(message, request_id='uncertain-steer',
                    text='Unconfirmed native receipt'))['settlement'])

            class Backend(Codex):
                # Exercise Codex.start/steer/finish, its actual event callbacks and
                # history checks. Only the app-server wire and process are fixtures.
                transport_name, _socket_owner_verified = 'unix', True
                auth_home = str(self.root)
                rpc_depth, _native_cleanup_forced, _reader_forced_close = 0, False, False
                turn_id = None

                def __init__(self, options, **callbacks):
                    self.config, self.tools = options, callbacks['tools']
                    self.on_activity = callbacks['on_activity']
                    self.events, self.deferred, self._rpc_pending = Queue(), [], set()
                    self.process = SimpleNamespace(poll=lambda: 0 if self.closed else None)
                    self.reader = SimpleNamespace(join=lambda **_: None, is_alive=lambda: not self.closed)
                    self.closed = False

                def rpc(self, method, params, **options):
                    if method == 'account/read':
                        return dict(account=dict(type='fixture'))
                    if method == 'account/rateLimits/read':
                        return {}
                    if method in ('thread/start', 'thread/read'):
                        return dict(thread=dict(id=thread, path=str(source), status=dict(type='idle')))
                    if method == 'thread/goal/get':
                        return dict(goal=None)
                    if method == 'turn/start':
                        with sqlite3.connect(database) as db:
                            saved = json.loads(db.execute('SELECT checkpoint FROM tasks WHERE id=?',
                                                          (task['id'],)).fetchone()[0])
                            if not saved['side_effect_started'] or saved['thread_id'] != thread:
                                raise AssertionError('missing original guard')
                        rejected = gate.original._send(UPDATE, dict(id=task['id'], epoch=1,
                            operation_id='premature', update_id='premature', status='completed',
                            checkpoint={'side_effect_started': False}, result='No artifact'))
                        if rejected['status'] != 'not_executed':
                            raise AssertionError(rejected)
                        enqueue()
                        self.events.put(dict(method='turn/started', params=dict(threadId=thread,
                            turn=dict(id='turn-1', status='inProgress'))))
                        self.events.put(dict(method='item/completed', params=dict(threadId=thread,
                            turnId='turn-1', item=dict(type='agentMessage', text='Original answer'))))
                        self.events.put(dict(method='turn/completed', params=dict(threadId=thread,
                            turn=dict(id='turn-1', status='completed'))))
                        records = [dict(type='session_meta', payload=dict(id=thread, timestamp='2026-12-13T01:02:03Z'))]
                        records += [dict(type='event_msg', payload=dict(type=kind, turn_id='turn-1'))
                                    for kind in ('task_started', 'task_complete')]
                        source.write_text(''.join(canonical(r) + '\n' for r in records))
                        source.chmod(0o600)
                        return dict(turn=dict(id='turn-1'))
                    if method == 'turn/steer':
                        steers.append(params['input'][0]['text'])
                        if len(steers) == 2:
                            raise TimeoutError('native receipt lost')
                        return dict(turnId=params['expectedTurnId'])
                    raise AssertionError(method)

                def close(self):
                    self.closed = True
                    self.events.put({'eof': True})

            database = self.database
            worker = Worker(config, client=SimpleNamespace(request=request), backend=Backend)
            session = _Session()
            gate = worker.client = ClaimGate.for_worker(worker, session)
            self.assertTrue(worker.run_once())
            gate.finish_boundary(worker)
            self.assertEqual(['Include the original note', 'Unconfirmed native receipt'], steers,
                             [(route, call.get('action'), call.get('status'),
                               (call.get('checkpoint') or {}).get('runtime_failure')) for route, call in calls])
            self.assertEqual('checkpoint', session.actions[-1][0])
            self.assertFalse(gate.unknown)
            self.assertEqual(['guard', 'upload', 'commit'], [v['action'] for route, v in calls if route == '/v1/session'])
            taken = [v for route, v in calls if route == STEERING and v['action'] == 'take']
            self.assertEqual(['original-steer', 'uncertain-steer'], [v['payload']['id'] for v in taken])
            replay = gate.original._send(STEERING, taken[0])
            self.assertNotIn('coordination', replay)
            with sqlite3.connect(self.database) as db:
                self.assertEqual(('completed', 'Original answer', 1), db.execute(
                    "SELECT status,result,attempts FROM tasks WHERE id='isolated-native'").fetchone())
                self.assertEqual(('pending', 0), db.execute(
                    "SELECT status,attempts FROM tasks WHERE id='unselected'").fetchone())
                self.assertEqual('submitted', db.execute("SELECT state FROM steering WHERE id='original-steer'").fetchone()[0])
                self.assertEqual('unknown', db.execute("SELECT state FROM steering WHERE id='uncertain-steer'").fetchone()[0])
                self.assertEqual('unknown', db.execute("SELECT state FROM steering WHERE id='steer'").fetchone()[0])
                self.assertEqual(dict(tasks=[], wait_requested=False), json.loads(db.execute(
                    "SELECT response FROM agent_actions WHERE id='isolated-native:settled:1'").fetchone()[0]))

    def test_guarded_operator_creates_the_original_root_task(self):
        def save(name, value):
            path = self.root / name
            path.write_text(value)
            path.chmod(0o600)
            return str(path)

        operator = save('create-operator', 'test operator ' + '0' * 32)
        viewer = save('create-viewer', 'test viewer ' + '0' * 32)
        owner = save('create-voter-owner', 'test owner ' + '0' * 32)
        voters = dict(voters=[dict(member=member, control_url='http://127.0.0.1:' + str(8000 + member),
                                   token_file=operator) for member in (1, 2)])
        Path(self.config['voter_config']).write_text(canonical(voters))
        policy = save('create-startup.json', canonical(self.config))
        activation = json.loads(Path(self.config['activation']).read_text())
        identity = dict(id='root-original', request_id='request-original', operation_id='create-original')
        content = dict(input='/plan Original operator task', required=['leader'], context={'option': True})
        task = dict(content, format=commit.CREATE, task_id=identity['id'], request_id=identity['request_id'])

        def reserve(mutation, operation_id):
            return dict({key: self.proposal[key] for key in ('role', 'group', 'scope')}, format=RESERVE,
                        grant=self.config['sole_live_grant'], operation_id=operation_id, mutation_sha256=digest(mutation))

        def admission(reservation):
            return dict(receipt=activation['receipt'], status='reservation_confirmed',
                        replica_writer_reservation=reservation['operation_id'], members=[1, 2],
                        command_receipt=dict(reservation, format='amita-replica-writer-reservation-receipt/1',
                                             index=3, term=1, status='applied', request_sha256=digest(reservation)),
                        barrier=dict(format='amita-quorum-digest/1', operation_id='create-barrier', index=4, term=1,
                                     digest=digest(['create-barrier', digest(self.proposal), digest(reservation)])))

        def original_source(reservation, mutation):
            return commit.capture_task_create_source(activation, self.proposal, reservation, mutation,
                                                     local_holder='target')

        reservation = reserve(task, identity['operation_id'])
        source = original_source(reservation, task)
        guard = save('create-guard.json', canonical(dict(format=HTTP_CREATE_FORMAT, startup_policy=policy, task=task,
                     reservation=reservation, original_source=source, command_member=1, owner_token_file=owner)))
        config = dict(port=0, peers=[dict(role='operator', token_file=operator), dict(role='viewer', token_file=viewer)],
                      database=str(self.database), activated_ledger_guard=guard)
        payload = dict(identity, **content)
        status = '/v1/task/status'
        unknown = dict(identity, format=HTTP_CREATE_FORMAT, status='unknown')
        uncertain = ValueError('business_writer_mutation_unconfirmed:' + identity['operation_id'])
        ready = Queue()
        before = self.fingerprint()
        with patch('assistant_mesh.server.Store', side_effect=AssertionError('unfenced Store opened')), \
                patch('assistant_mesh.server._start_channel', side_effect=AssertionError('channel started')), \
                patch.object(commit, 'confirm_replica_mutation', side_effect=[uncertain, admission(reservation)]) as confirm:
            thread = Thread(target=serve, args=(config, lambda server, *_: ready.put(server)), daemon=True)
            thread.start()
            server = ready.get(timeout=5)
            try:
                url = 'http://127.0.0.1:' + str(server.server_port)
                client = Client(dict(control_url=url, token_file=operator))
                viewed = Client(dict(control_url=url, token_file=viewer))
                for peer, body, code in ((viewed, payload, 403),
                                         (client, dict(payload, parent_id='child'), 400),
                                         (client, dict(payload, request_id='different'), 400),
                                         (client, dict(payload, context={'option': 1}), 400)):
                    with self.assertRaises(HTTPError) as denied:
                        peer.request('/v1/tasks', body)
                    self.assertEqual(denied.exception.code, code)
                self.assertEqual(client.request(status, identity), unknown)
                confirm.assert_not_called()
                self.assertEqual(client.request('/v1/tasks', payload),
                                 dict(unknown, reason='majority_reservation_unconfirmed'))
                self.assertEqual(before, self.fingerprint())

                cli_config = save('create-client.json', canonical(dict(control_url=url, token_file=operator)))
                payload_file = save('create-content.json', canonical(content))

                def cli(command, *extra):
                    return json.loads(subprocess.run(
                        (sys.executable, '-m', 'assistant_mesh.cli', '--config', cli_config, command, '--task-id',
                         identity['id'], '--request-id', identity['request_id'], '--operation-id',
                         identity['operation_id'], *extra), text=True, capture_output=True, timeout=10, check=True).stdout)

                committed = cli('task-create', '--payload-file', payload_file)
                self.assertEqual(committed['receipt']['result'],
                                 dict(id=identity['id'], request_id=identity['request_id'], status='pending'))
                self.assertEqual(committed['receipt']['binding']['mutation_sha256'], digest(task))
                self.assertEqual(committed['evidence_sha256'], digest(committed['receipt']))
                self.assertEqual(cli('task-status'), committed)
                self.assertEqual(client.request('/v1/tasks', payload), committed)
                self.assertEqual(confirm.call_count, 2)
            finally:
                server.shutdown()
                thread.join(timeout=5)

        with sqlite3.connect(self.database.as_uri() + '?mode=ro', uri=True) as db:
            row = db.execute('SELECT parent_id,input,required,context,status FROM tasks WHERE id=?',
                             (identity['id'],)).fetchone()
            self.assertEqual(row[:2], (None, content['input']))
            self.assertEqual(json.loads(row[2]), content['required'])
            self.assertEqual(json.loads(row[3]), dict(content['context'], mode='plan'))
            self.assertEqual(row[4], 'pending')
            self.assertEqual(db.execute("SELECT COUNT(*) FROM " + PREFIX +
                "events WHERE table_name='tasks' AND operation='upsert'").fetchone()[0], 1)

        for change in (dict(task_id='other-task'), dict(request_id='other-request')):
            with self.assertRaisesRegex(ValueError, 'task_create_identity_conflict'):
                modified = dict(task, **change)
                original_source(reserve(modified, 'other-operation'), modified)

        # If receipt insertion fails after the task insert, only the original
        # start and identity claims survive. No retry may recreate the task.
        interrupted = dict(task, task_id='interrupted-task', request_id='interrupted-request')
        pending = reserve(interrupted, 'interrupted-create')
        args = activation, self.proposal, pending, interrupted
        source_args = dict(local_holder='target', original_source=original_source(pending, interrupted))
        admission_args = dict(voters=voters, command_member=1, owner_token_file=owner)
        record = commit._record

        def failed_receipt(db, key, value):
            if value['format'] == commit.COMMITTED:
                raise sqlite3.OperationalError('fixture write failure')
            record(db, key, value)

        with patch.object(commit, 'confirm_replica_mutation', return_value=admission(pending)), \
                patch.object(commit, '_record', side_effect=failed_receipt):
            with self.assertRaisesRegex(sqlite3.OperationalError, 'fixture write failure'):
                commit.commit_task_create(*args, **source_args, **admission_args)
        with patch.object(commit, 'confirm_replica_mutation', side_effect=AssertionError('unknown reached a voter')):
            retained = dict(status='unknown', operation_id=pending['operation_id'])
            self.assertEqual(commit.commit_task_create(*args, **source_args, **admission_args), retained)
            self.assertEqual(commit.inspect_task_create(*args, **source_args), retained)
        with sqlite3.connect(self.database.as_uri() + '?mode=ro', uri=True) as db:
            self.assertIsNone(db.execute('SELECT id FROM tasks WHERE id=?', (interrupted['task_id'],)).fetchone())

        withdrawn = dict(task, task_id='withdrawn-task', request_id='withdrawn-request')
        pending = reserve(withdrawn, 'withdrawn-create')
        args = activation, self.proposal, pending, withdrawn
        source_args['original_source'] = original_source(pending, withdrawn)
        with patch.object(commit, 'confirm_replica_mutation', return_value=admission(pending)) as confirm:
            excluded = commit.prevent_task_create(*args, **source_args, **admission_args)
            self.assertEqual(excluded['status'], 'not_executed')
            self.assertEqual(commit.commit_task_create(*args, **source_args, **admission_args), excluded)
            confirm.assert_called_once()

    def test_verified_preflight_opens_no_writer_and_preserves_unknown_history(self):
        before = self.fingerprint()
        with patch('assistant_mesh.store.Store.__init__', side_effect=AssertionError('writer must not open')):
            with patch.object(startup, 'confirm_grant', return_value=self.current) as current:
                result = startup.preflight(self.config)
        self.assertEqual(1, current.call_count)
        self.assertEqual(before, self.fingerprint())
        self.assertEqual('preflight_only', result['status'])
        self.assertFalse(result['startup_authorized'])
        self.assertFalse(result['writer_opened'])
        self.assertEqual(self.current, result['current_confirmation'])
        with sqlite3.connect(self.database) as db:
            self.assertEqual('needs_review', db.execute("SELECT status FROM tasks WHERE id='original'").fetchone()[0])
            self.assertEqual(canonical(self.fixture.unknown), db.execute("SELECT checkpoint FROM tasks WHERE id='original'").fetchone()[0])
            self.assertEqual(self.fixture.blob, db.execute('SELECT body FROM session_chunks').fetchone()[0])

    def test_absent_explicit_policy_or_source_creates_nothing_and_never_contacts_quorum(self):
        before = self.fingerprint()
        configs = [dict(self.config, source=str(self.root / 'missing-source.json')),
                   {key: value for key, value in self.config.items() if key != 'sole_live_grant'},
                   dict(self.config, database=str(self.root / 'missing-parent' / 'absent.db'))]
        with patch.object(startup, 'confirm_grant') as current:
            for config in configs:
                with self.subTest(config=config):
                    with self.assertRaises(ValueError):
                        startup.preflight(config)
        current.assert_not_called()
        self.assertFalse((self.root / 'missing-source.json').exists())
        self.assertFalse((self.root / 'missing-parent').exists())
        self.assertEqual(before, self.fingerprint())

    def test_wrong_holder_grant_receipt_or_document_stays_closed_before_quorum(self):
        before = self.fingerprint()
        configs = [dict(self.config, holder='source'),
                   dict(self.config, activation_sha256='0' * 64),
                   dict(self.config, sole_live_grant=dict(self.config['sole_live_grant'], owner='other')),
                   dict(self.config, retained_effects=self.config['dependencies'])]
        with patch.object(startup, 'confirm_grant') as current:
            for config in configs:
                with self.subTest(config=config):
                    with self.assertRaises(ValueError):
                        startup.preflight(config)
        current.assert_not_called()
        self.assertEqual(before, self.fingerprint())

    def test_missing_current_quorum_or_superseded_grant_never_recovers_store(self):
        before = self.fingerprint()
        with patch('assistant_mesh.store.Store.__init__', side_effect=AssertionError('no recovery')):
            with patch.object(startup, 'confirm_grant', side_effect=ValueError('business_writer_fresh_applied_grant_unconfirmed')):
                with self.assertRaisesRegex(ValueError, 'unconfirmed'):
                    startup.preflight(self.config)
            superseded = copy.deepcopy(self.current)
            superseded['receipt']['grant']['owner'] = 'successor'
            with patch.object(startup, 'confirm_grant', return_value=superseded):
                with self.assertRaisesRegex(ValueError, 'current_grant_conflict'):
                    startup.preflight(self.config)
        self.assertEqual(before, self.fingerprint())

    def test_source_seal_and_changed_journal_identity_are_rejected_read_only(self):
        with patch.object(startup, 'confirm_grant') as current:
            with self.assertRaisesRegex(ValueError, 'business_writer_sealed'):
                startup.preflight(dict(self.config, database=self.fixture.store.path))
            with sqlite3.connect(self.database) as db:
                db.execute('UPDATE ' + PREFIX + 'state SET incarnation=?', ('different-incarnation',))
            changed = self.fingerprint()
            with self.assertRaisesRegex(ValueError, 'ledger_identity_conflict'):
                startup.preflight(self.config)
        current.assert_not_called()
        self.assertEqual(changed, self.fingerprint())

    def test_target_replaced_during_quorum_check_stays_closed(self):
        def replace_target(*args, **kwargs):
            substitute = self.database.with_name('substitute.db')
            shutil.copyfile(self.database, substitute)
            substitute.chmod(0o600)
            os.replace(substitute, self.database)
            return self.current
        with patch.object(startup, 'confirm_grant', side_effect=replace_target):
            with self.assertRaisesRegex(ValueError, 'database_replaced'):
                startup.preflight(self.config)
