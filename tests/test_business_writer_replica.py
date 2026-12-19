"""Read-only HTTP replication from disposable signed, activated ledgers."""
import copy
import hashlib
import json
from pathlib import Path
from queue import Queue
import shutil
import sqlite3
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from assistant_mesh import business_writer_commit as commit
from assistant_mesh import business_writer_replica as serving
from assistant_mesh.business_journal import PREFIX, canonical, digest
from assistant_mesh.business_replica import Replica, pull
from assistant_mesh.business_writer_http import FORMAT as PAUSE_FORMAT
from assistant_mesh.business_writer_reservation import RESERVE
from assistant_mesh.server import API, serve
from assistant_mesh.worker import Client
from tests import test_business_writer_startup as startup


@unittest.skipUnless(shutil.which('ssh-keygen'), 'OpenSSH signing is required')
class ActivatedReplicaTests(unittest.TestCase):
    def setUp(self):
        self.fixture = startup.BusinessWriterStartupTests('test_operator_command_uses_the_live_grant_protocol')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.database = self.fixture.root, self.fixture.database
        self.activation = json.loads(Path(self.fixture.config['activation']).read_text())
        self.operator = self.save('reader-operator.token', 'test operator ' + '0' * 32)
        self.owner = self.save('reader-owner.token', 'test owner ' + '0' * 32)
        self.tokens = {node: self.save(node + '.token', 'test reader ' + node + '0' * 32)
                       for node in ('replica-one', 'replica-two')}
        voters = {'voters': [dict(member=m, control_url='http://127.0.0.1:' + str(8000 + m),
                                   token_file=self.operator) for m in (1, 2)]}
        Path(self.fixture.config['voter_config']).write_text(canonical(voters))
        self.policy = self.save('reader-startup.json', canonical(self.fixture.config))
        self.reservation = dict(format=RESERVE, operation_id='reader-pause', role='replica_writer',
                                group=self.fixture.proposal['group'], scope=self.fixture.proposal['scope'],
                                grant=self.fixture.config['sole_live_grant'],
                                mutation_sha256=digest(dict(format=commit.PAUSE, task_id='child')))
        original = commit.capture_task_pause_source(self.activation, self.fixture.proposal,
                                                    self.reservation, 'child', local_holder='target')
        guard = dict(format=PAUSE_FORMAT, startup_policy=self.policy, task_id='child',
                     reservation=self.reservation, original_source=original, command_member=1,
                     owner_token_file=self.owner)
        self.guard = self.save('reader-guard.json', canonical(guard))
        self.replica_policy = dict(format=serving.FORMAT, startup_policy=self.policy,
                                  original_source=serving.capture_replica_source(self.policy))
        self.replica_policy_path = self.save('reader-policy.json', canonical(self.replica_policy))
        self.peers = [dict(role='operator', token_file=self.operator)] + [
            dict(role='replica_reader', node=node, token_file=token, capabilities=['business.replica.read'])
            for node, token in self.tokens.items()]
        self.config = dict(port=0, database=str(self.database), node_id='target', peers=self.peers,
                           activated_ledger_guard=self.guard, activated_ledger_replica=self.replica_policy_path)

    def save(self, name, content):
        path = self.root / name
        path.write_text(content)
        path.chmod(0o600)
        return str(path)

    def start(self):
        ready = Queue()
        thread = Thread(target=serve, args=(self.config,), kwargs={'ready': lambda server, api, channel:
                        ready.put((server, api, channel))}, daemon=True)
        thread.start()
        server, api, channel = ready.get(timeout=5)
        self.assertIsNone(channel)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        url = 'http://127.0.0.1:' + str(server.server_port)
        return api, {node: Client(dict(control_url=url, token_file=token)) for node, token in self.tokens.items()}, Client(
            dict(control_url=url, token_file=self.operator))

    def test_real_reader_bootstraps_blob_and_follows_guarded_pause_without_ack_or_store_startup(self):
        before = hashlib.sha256(self.database.read_bytes()).hexdigest()
        with patch('assistant_mesh.store.Store.__init__', side_effect=AssertionError('Store constructor forbidden')):
            api, clients, operator = self.start()
            reader = clients['replica-one']
            status = reader.request('/v1/business-replica/status', {})
            self.assertNotIn('ack_protocol', status)
            self.assertNotIn('empty_table_upgrade_protocol', status)
            self.assertTrue(status['replica_source_read_only'])
            self.assertEqual(digest(self.activation), status['writer_activation_sha256'])
            replica = Replica(self.root / 'new-passive.db')
            synced = pull(reader, replica, status['authority'], pages=100)
            self.assertTrue(synced['caught_up_to_observed_head'])
            self.assertIsNone(synced['ack_protocol'])
            chunks = replica.query(status['authority'], status['incarnation'], 'session_chunks')['rows']
            self.assertEqual(self.fixture.fixture.blob, chunks[0]['value']['body'])
            original = next(row['value'] for row in replica.query(status['authority'], status['incarnation'], 'tasks')['rows']
                            if row['value']['id'] == 'original')
            self.assertEqual(self.fixture.fixture.unknown, json.loads(original['checkpoint']))
            # Final reference-mode pages close SQLite but retain admitted BLOBs.
            begun = reader.request('/v1/business-replica/snapshot', dict(action='begin', blob_mode='references'))
            page = reader.request('/v1/business-replica/snapshot', dict(action='page', snapshot_id=begun['snapshot_id'],
                                  after=0, limit=500))
            self.assertTrue(page['done'])
            blob_hash = hashlib.sha256(self.fixture.fixture.blob).hexdigest()
            blob = reader.request('/v1/business-replica/snapshot', dict(action='blob', snapshot_id=begun['snapshot_id'], sha256=blob_hash))
            self.assertEqual(len(self.fixture.fixture.blob), blob['size'])
            with self.assertRaises(HTTPError):
                clients['replica-two'].request('/v1/business-replica/snapshot', dict(action='blob', snapshot_id=begun['snapshot_id'], sha256=blob_hash))
            reader.request('/v1/business-replica/snapshot', dict(action='end', snapshot_id=begun['snapshot_id']))
            for route in ('ack', 'configure-retention', 'refresh', 'suspend', 'refresh-empty-tables', 'empty-table-upgrade'):
                with self.subTest(route=route), self.assertRaises(HTTPError) as denied:
                    reader.request('/v1/business-replica/' + route, {})
                self.assertEqual(403, denied.exception.code)
            for route in ('/v1/task/status', '/v1/tasks', '/v1/worker-claim', '/v1/status', '/v1/resource/action'):
                with self.subTest(route=route), self.assertRaises(HTTPError) as denied:
                    reader.request(route, {})
                self.assertEqual(403, denied.exception.code)
            with self.assertRaises(HTTPError) as denied:
                operator.request('/v1/business-replica/status', {})
            self.assertEqual(403, denied.exception.code)
            self.assertEqual(before, hashlib.sha256(self.database.read_bytes()).hexdigest())
            admission = dict(status='reservation_confirmed', receipt=self.activation['receipt'], members=[1, 2],
                             replica_writer_reservation=self.reservation['operation_id'], command_receipt={}, barrier={})
            with patch('assistant_mesh.business_writer_commit.confirm_replica_mutation', return_value=admission):
                outcome = operator.request('/v1/task/control', dict(id='child', operation_id='reader-pause', command='pause'))
            self.assertEqual('committed', outcome['status'])
            followed = pull(reader, replica, status['authority'], pages=100)
            self.assertGreater(followed['cursor'], synced['cursor'])
            child = next(row['value'] for row in replica.query(status['authority'], status['incarnation'], 'tasks')['rows']
                         if row['value']['id'] == 'child')
            self.assertEqual('paused', child['status'])
            self.assertFalse(api.activated_ledger_replica.journal.snapshots)

    def test_replacement_invalidates_source_and_releases_existing_snapshots(self):
        api = API(self.config)
        self.addCleanup(api.activated_ledger_replica.close)
        peer = self.peers[1]
        api.dispatch('POST', '/v1/business-replica/snapshot', {'action': 'begin'}, peer)
        original = self.root / 'original-writer.db'
        copied = self.root / 'copied-writer.db'
        shutil.copy2(self.database, copied)
        self.database.rename(original)
        copied.rename(self.database)
        with self.assertRaisesRegex(ValueError, 'original_source_required'):
            api.dispatch('POST', '/v1/business-replica/status', {}, peer)
        self.assertFalse(api.activated_ledger_replica.journal.snapshots)
        with self.assertRaisesRegex(ValueError, 'original_source_required'):
            serving.ActivatedReplica(self.config)

    def test_changed_trigger_rejects_pages_from_an_earlier_snapshot(self):
        # Journal mode is an explicit writer choice, never a reader-mount write.
        with sqlite3.connect(self.database) as db:
            db.execute('PRAGMA journal_mode=WAL')
        api = API(self.config)
        self.addCleanup(api.activated_ledger_replica.close)
        peer = self.peers[1]
        snapshot = api.dispatch('POST', '/v1/business-replica/snapshot', {'action': 'begin'}, peer)
        with sqlite3.connect(self.database) as db:
            db.execute('DROP TRIGGER ' + PREFIX + 'tasks_update')
        with self.assertRaisesRegex(ValueError, 'coverage_incomplete'):
            api.dispatch('POST', '/v1/business-replica/snapshot', dict(action='page', snapshot_id=snapshot['snapshot_id'], after=0), peer)
        self.assertFalse(api.activated_ledger_replica.journal.snapshots)

    def test_writer_enabled_wal_keeps_baseline_stable_while_guarded_pause_advances(self):
        with sqlite3.connect(self.database) as db:
            db.execute('PRAGMA journal_mode=WAL')
        api = API(self.config)
        self.addCleanup(api.activated_ledger_replica.close)
        peer = self.peers[1]
        route = '/v1/business-replica/'
        start = api.dispatch('POST', route + 'snapshot', {'action': 'begin'}, peer)
        admission = dict(status='reservation_confirmed', receipt=self.activation['receipt'], members=[1, 2],
                         replica_writer_reservation=self.reservation['operation_id'], command_receipt={}, barrier={})
        with patch('assistant_mesh.business_writer_commit.confirm_replica_mutation', return_value=admission):
            outcome = api.dispatch('POST', '/v1/task/control',
                                   dict(id='child', operation_id='reader-pause', command='pause'), self.peers[0])
        self.assertEqual('committed', outcome['status'])
        page = api.dispatch('POST', route + 'snapshot', dict(action='page', snapshot_id=start['snapshot_id'],
                            after=0, limit=500), peer)
        self.assertTrue(page['done'])
        passive = Replica(self.root / 'concurrent-passive.db')
        passive.apply(page, start['authority'])
        baseline = next(row['value'] for row in passive.query(start['authority'], start['incarnation'], 'tasks')['rows']
                        if row['value']['id'] == 'child')
        self.assertEqual('pending', baseline['status'])
        changes = api.dispatch('POST', route + 'export', dict(after=start['baseline_cursor'],
                               incarnation=start['incarnation'], generation=start['generation']), peer)
        passive.apply(changes, start['authority'])
        followed = next(row['value'] for row in passive.query(start['authority'], start['incarnation'], 'tasks')['rows']
                        if row['value']['id'] == 'child')
        self.assertEqual('paused', followed['status'])
        api.dispatch('POST', route + 'snapshot', dict(action='end', snapshot_id=start['snapshot_id']), peer)

    def test_replica_policy_accepts_same_activation_as_the_task_intake_guard(self):
        # a7776a0's intake mount has no predeclared reservation/operation. The
        # reader binds its startup activation without depending on guard type.
        pin = self.replica_policy['original_source']
        intents = self.root / 'private-intents'
        intents.mkdir(mode=0o700)
        intake = dict(format='amita-business-writer-http-task-intake/1', startup_policy=self.policy,
                      command_member=1, owner_token_file=self.owner, intent_directory=str(intents),
                      ledger_file={key: pin[key] for key in ('device', 'inode', 'activation_sha256')})
        policy = self.save('replica-intake-guard.json', canonical(intake))
        reader = serving.ActivatedReplica(dict(self.config, activated_ledger_guard=[self.guard, policy]))
        self.addCleanup(reader.close)
        response = reader.dispatch('POST', '/v1/business-replica/status', {}, self.peers[1])
        self.assertEqual(pin['activation_sha256'], response['writer_activation_sha256'])

    def test_opt_in_and_guard_activation_binding_and_read_only_sqlite_adapter(self):
        legacy = dict(self.config)
        legacy.pop('activated_ledger_replica')
        api = API(legacy)
        self.assertFalse(hasattr(api, 'activated_ledger_replica'))
        with self.assertRaises(PermissionError):
            api.dispatch('POST', '/v1/business-replica/status', {}, self.peers[1])
        reader = serving.ActivatedReplica(self.config)
        self.addCleanup(reader.close)
        with reader.journal.store.transaction() as db:
            self.assertEqual(1, db.execute('PRAGMA query_only').fetchone()[0])
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("UPDATE tasks SET result='forbidden' WHERE id='child'")
        wrong = copy.deepcopy(self.fixture.config)
        wrong['activation_sha256'] = '0' * 64
        policy = self.save('different-guard-startup.json', canonical(wrong))
        guard = json.loads(Path(self.guard).read_text())
        guard['startup_policy'] = policy
        mismatch = dict(self.config, activated_ledger_guard=self.save('different-guard.json', canonical(guard)))
        with self.assertRaisesRegex(ValueError, 'guard_binding_conflict'):
            serving.ActivatedReplica(mismatch)
        for method, route in (('GET', '/v1/business-replica/status'), ('POST', '/v1/business-replica/status?x=1'),
                              ('POST', '/v1/business-replica/status#x')):
            with self.subTest(route=route), self.assertRaises(PermissionError):
                reader.dispatch(method, route, {}, self.peers[1])


if __name__ == '__main__':
    unittest.main()
