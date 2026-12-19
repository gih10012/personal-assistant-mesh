"""Exact-position additive upgrades over disposable ledgers, without a row copy."""
import contextlib
import copy
import json
import types
import unittest
from unittest.mock import patch

from assistant_mesh.business_journal import ACK_PROTOCOL, Journal, PREFIX, digest, seal
from assistant_mesh.business_replica import Replica, ReplicaConflict, pull
from assistant_mesh.business_replica_api import attach
from assistant_mesh.business_replica_service import acknowledge_committed, save_private
from tests import test_business_replication as fixtures


class BusinessEmptyTableUpgradeTests(unittest.TestCase):
    def setUp(self):
        fixtures.BusinessReplicationTests.setUp(self)
        self.addCleanup(self.journal.close)
        # Match an existing generation-two passive receiver with real event
        # receipts, a large BLOB and original ambiguous business identities.
        self.journal.refresh()
        fixtures.BusinessReplicationTests.baseline(self)
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET result='last original result' WHERE id='original'")
        self.replica.apply(fixtures.BusinessReplicationTests.changes(self), 'source-authority')
        self.prior = self.position()

    def position(self):
        info = self.journal.status()
        state = self.replica.state(info['authority'], info['incarnation'])
        return dict(authority=state['authority'], incarnation=state['incarnation'],
                    generation=state['generation'], cursor=state['cursor'], manifest_sha256=state['manifest']['sha256'])

    def prepare(self, nonempty=False):
        with self.store.transaction() as db:
            db.execute('CREATE TABLE phone_screen_probes(operation_id TEXT PRIMARY KEY,request TEXT NOT NULL)')
            if nonempty:
                db.execute("INSERT INTO phone_screen_probes VALUES('original-probe','original request')")
        self.next_config = copy.deepcopy(self.config)
        self.next_config['tables'].append('phone_screen_probes')
        self.api = types.SimpleNamespace(store=self.store, dispatch=lambda *args: 'incumbent')
        self.next_journal = attach(self.api, self.next_config)
        self.addCleanup(self.next_journal.close)
        self.reader = dict(role='replica_reader', node='replica-node', capabilities=['business.replica.read'])
        self.requests = []

        def request(path, payload):
            self.requests.append((path, copy.deepcopy(payload)))
            return self.api.dispatch('POST', path, payload, self.reader)
        self.client = types.SimpleNamespace(request=request)

    def refresh(self, prior=None):
        return self.api.dispatch('POST', '/v1/business-replica/refresh-empty-tables',
                                 dict(prior=prior or self.prior), {'role': 'operator'})

    def retained(self):
        with self.replica.transaction() as db:
            return {table: [tuple(row) for row in db.execute('SELECT * FROM ' + table + ' ORDER BY 1,2,3')]
                    for table in ('replica_rows', 'replica_receipts', 'replica_snapshot_receipts')}

    def test_authenticated_durable_witness_and_metadata_only_upgrade_then_new_events(self):
        retained = self.retained()
        self.prepare()
        for peer in (self.reader, dict(self.reader, role='worker'), {'role': 'viewer'}):
            with self.assertRaises(PermissionError):
                self.api.dispatch('POST', '/v1/business-replica/refresh-empty-tables', dict(prior=self.prior), peer)
        witness = self.refresh()
        self.assertEqual(self.prior['generation'] + 1, witness['generation'])
        self.assertEqual({'phone_screen_probes': 0}, witness['empty_tables'])
        self.assertEqual(self.prior, witness['prior'])
        self.assertEqual(witness, self.refresh())  # original request after response loss
        restarted = Journal(self.store, self.next_config)
        restarted.install()
        self.assertEqual(witness, restarted.empty_table_upgrade(self.prior))
        result = pull(self.client, self.replica, self.prior['authority'])
        self.assertEqual(witness['generation'], result['generation'])
        self.assertTrue(result['caught_up_to_observed_head'])
        self.assertEqual(retained, self.retained())
        self.assertFalse(any(path.endswith('/snapshot') for path, _ in self.requests))
        self.assertEqual([], self.replica.query(result['authority'], result['incarnation'], 'phone_screen_probes')['rows'])
        self.assertEqual(self.blob, self.replica.query(result['authority'], result['incarnation'], 'session_chunks')['rows'][0]['value']['body'])
        with self.store.transaction() as db:
            db.execute("INSERT INTO phone_screen_probes VALUES('original-probe','original request')")
        result = pull(self.client, self.replica, self.prior['authority'])
        self.assertGreater(result['cursor'], self.prior['cursor'])
        self.assertTrue(self.replica.apply(witness, self.prior['authority'])['duplicate'])
        reopened = Replica(self.replica.path)
        self.assertTrue(reopened.apply(witness, self.prior['authority'])['duplicate'])
        self.assertEqual(result, dict(reopened.state(result['authority'], result['incarnation']),
                                     ack_protocol=ACK_PROTOCOL, retained_after=0))
        changed = copy.deepcopy(witness)
        changed['redundancy'] = 'conflicting replay'
        changed.pop('sha256')
        seal(changed)
        with self.assertRaisesRegex(ReplicaConflict, 'empty_table_replay_conflict'):
            reopened.apply(changed, self.prior['authority'])
        self.assertFalse(result['execution_authorized'])

    def test_every_prior_scope_field_is_exact_and_failure_keeps_original_capture(self):
        self.prepare()
        for key, value in dict(authority='other-group', incarnation='other-incarnation',
                               generation=self.prior['generation'] + 1, cursor=self.prior['cursor'] + 1,
                               manifest_sha256='0' * 64).items():
            with self.subTest(field=key):
                with self.assertRaisesRegex(ValueError, 'prior_mismatch'):
                    self.refresh(dict(self.prior, **{key: value}))
                self.assertEqual(self.prior['generation'], self.next_journal.status()['generation'])
        with self.store.transaction() as db:
            self.assertEqual(0, db.execute('SELECT COUNT(*) FROM ' + PREFIX + 'empty_table_upgrades').fetchone()[0])
            db.execute("UPDATE tasks SET result='after refused upgrade' WHERE id='original'")
        status = self.next_journal.status()
        page = self.journal.export(self.prior['cursor'], self.prior['incarnation'], self.prior['generation'])
        self.assertEqual(status['head'], page['cursor'])
        self.assertEqual({'tasks'}, {record['table'] for record in page['records']})

    def test_nonempty_new_table_requires_the_existing_full_snapshot(self):
        self.prepare(nonempty=True)
        with self.assertRaisesRegex(ValueError, 'not_empty'):
            self.refresh()
        self.assertEqual(self.prior['generation'], self.next_journal.status()['generation'])
        self.next_journal.refresh()
        self.assertEqual('bootstrap_required', self.next_journal.empty_table_upgrade(self.prior)['status'])
        result = pull(self.client, self.replica, self.prior['authority'])
        self.assertTrue(any(path.endswith('/snapshot') for path, _ in self.requests))
        rows = self.replica.query(result['authority'], result['incarnation'], 'phone_screen_probes')['rows']
        self.assertEqual('original-probe', rows[0]['value']['operation_id'])
        original = next(row['value'] for row in self.replica.query(result['authority'], result['incarnation'], 'tasks')['rows']
                        if row['value']['id'] == 'original')
        self.assertEqual(self.unknown, json.loads(original['checkpoint']))

    def test_ordinary_refresh_does_not_offer_the_fast_path_even_for_empty_additions(self):
        self.prepare()
        self.next_journal.refresh()
        pull(self.client, self.replica, self.prior['authority'])
        self.assertTrue(any(path.endswith('/snapshot') for path, _ in self.requests))
        with self.replica.transaction() as db:
            self.assertEqual(0, db.execute('SELECT COUNT(*) FROM replica_empty_table_receipts').fetchone()[0])

    def test_old_schema_meta_policy_dependencies_or_capture_changes_are_refused(self):
        self.prepare()
        variants = []
        changed_meta = copy.deepcopy(self.next_config)
        changed_meta['meta_keys'].append('another_business_key')
        variants.append(changed_meta)
        changed_exclusions = copy.deepcopy(self.next_config)
        changed_exclusions['excluded'][next(iter(changed_exclusions['excluded']))] = 'changed exclusion'
        variants.append(changed_exclusions)
        for config in variants:
            with self.assertRaisesRegex(ValueError, 'incompatible'):
                self.next_journal.refresh_empty_tables(self.prior, config)
        with patch('assistant_mesh.business_journal.DEPENDENCIES', ('changed_dependency',)):
            with self.assertRaisesRegex(ValueError, 'incompatible'):
                self.refresh()
        with self.store.transaction() as db:
            db.execute('ALTER TABLE tasks ADD COLUMN changed TEXT')
        with self.assertRaisesRegex(ValueError, 'incompatible'):
            self.refresh()
        with self.store.transaction() as db:
            db.execute('ALTER TABLE tasks DROP COLUMN changed')
            db.execute('DROP TRIGGER ' + PREFIX + 'tasks_insert')
        with self.assertRaisesRegex(ValueError, 'capture_mismatch'):
            self.refresh()
        self.assertEqual(self.prior['generation'], self.next_journal.status()['generation'])

    def test_replica_rejects_resealed_prior_manifest_and_nonempty_witness_changes(self):
        self.prepare()
        witness = self.refresh()
        retained = self.retained()
        variants = []
        for key, value in dict(authority='other-group', incarnation='other-incarnation',
                               generation=self.prior['generation'] + 1, cursor=self.prior['cursor'] + 1,
                               manifest_sha256='0' * 64).items():
            changed = copy.deepcopy(witness)
            changed['prior'][key] = value
            variants.append(changed)
        for field in ('meta_keys', 'external_dependencies'):
            changed = copy.deepcopy(witness)
            changed['manifest'][field].append('changed')
            variants.append(changed)
        changed = copy.deepcopy(witness)
        changed['manifest']['tables']['tasks']['columns'][0]['type'] = 'changed'
        variants.append(changed)
        changed = copy.deepcopy(witness)
        changed['empty_tables']['phone_screen_probes'] = 1
        variants.append(changed)
        for changed in variants:
            changed['manifest'].pop('sha256')
            seal(changed['manifest'])
            changed.pop('sha256')
            seal(changed)
            with self.assertRaises(ReplicaConflict):
                self.replica.apply(changed, self.prior['authority'])
            self.assertEqual(self.prior, self.position())
            self.assertEqual(retained, self.retained())

    def test_local_staging_mismatch_falls_back_to_snapshot(self):
        self.prepare()
        self.refresh()
        with self.replica.transaction() as db:
            db.execute('INSERT INTO replica_snapshots VALUES(?,?,?,?,?,?,?)',
                       (self.prior['authority'], self.prior['incarnation'], 'unfinished-original',
                        self.prior['generation'], 0, self.prior['cursor'], '{}'))
        result = pull(self.client, self.replica, self.prior['authority'])
        self.assertTrue(result['caught_up_to_observed_head'])
        self.assertTrue(any(path.endswith('/snapshot') for path, _ in self.requests))

    def test_pruned_boundary_requires_snapshot_instead_of_a_stale_witness(self):
        self.prepare()
        self.refresh()
        self.next_journal.configure_retention(['replica-node'], keep_events=1, batch=2000)
        with self.store.transaction() as db:
            for index in range(3):
                db.execute('INSERT INTO phone_screen_probes VALUES(?,?)', (str(index), 'original request'))
        current = self.next_journal.status()
        payload = dict(authority=current['authority'], incarnation=current['incarnation'],
                       generation=current['generation'], cursor=current['head'],
                       manifest_sha256=current['manifest']['sha256'])
        payload['receipt_id'] = digest(payload)
        self.next_journal.acknowledge('replica-node', payload)
        self.assertGreater(self.next_journal.status()['retained_after'], self.prior['cursor'])
        self.assertEqual('bootstrap_required', self.next_journal.empty_table_upgrade(self.prior)['status'])
        result = pull(self.client, self.replica, self.prior['authority'])
        self.assertTrue(result['caught_up_to_observed_head'])
        self.assertTrue(any(path.endswith('/snapshot') for path, _ in self.requests))

    def test_source_interruption_rolls_back_generation_triggers_and_witness_together(self):
        self.prepare()
        original_description = self.next_journal._description

        def interrupted_description(db):
            if self.next_journal._state(db)['generation'] != self.prior['generation']:
                raise OSError('interruption before durable source witness')
            return original_description(db)

        with patch.object(self.next_journal, '_description', interrupted_description):
            with self.assertRaises(OSError):
                self.refresh()
        self.assertEqual(self.prior['generation'], self.next_journal.status()['generation'])
        with self.store.transaction() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM ' + PREFIX + 'empty_table_upgrades').fetchone())
            db.execute("UPDATE tasks SET result='after interrupted source upgrade' WHERE id='original'")
        page = self.journal.export(self.prior['cursor'], self.prior['incarnation'], self.prior['generation'])
        self.assertGreater(page['cursor'], self.prior['cursor'])

    def test_apply_interruption_rolls_back_and_ack_follows_durable_replay(self):
        self.prepare()
        witness = self.refresh()
        original_transaction = self.replica.transaction

        @contextlib.contextmanager
        def interrupted_transaction():
            with original_transaction() as db:
                yield db
                if db.execute('SELECT 1 FROM replica_empty_table_receipts').fetchone():
                    raise OSError('interruption before durable application')

        with patch.object(self.replica, 'transaction', interrupted_transaction):
            with self.assertRaises(OSError):
                pull(self.client, self.replica, self.prior['authority'])
        self.assertEqual(self.prior, self.position())
        with original_transaction() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM replica_empty_table_receipts').fetchone())
        self.assertFalse(any(path.endswith('/ack') for path, _ in self.requests))
        result = pull(self.client, self.replica, self.prior['authority'])
        state = self.root / 'service-state'
        state.mkdir(mode=0o700)
        save_private(state / 'last-sync.json', result)
        actual_request = self.client.request

        def acknowledge(path, payload):
            if path.endswith('/ack'):
                self.assertEqual(witness['generation'], Replica(self.replica.path).state(
                    self.prior['authority'], self.prior['incarnation'])['generation'])
                self.assertEqual(result, json.loads((state / 'last-sync.json').read_text()))
                self.assertEqual(payload, json.loads((state / 'pending-ack.json').read_text())['ack'])
            return actual_request(path, payload)

        self.client.request = acknowledge
        self.assertEqual('acknowledged', acknowledge_committed(self.client, result, state)['status'])


if __name__ == '__main__':
    unittest.main()
