"""Disposable sealed-source inventory and signed-transition binding fixtures."""
import contextlib
import copy
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

from assistant_mesh import business_writer_inventory as inventory
from assistant_mesh.business_journal import DEPENDENCIES, canonical, digest
from assistant_mesh.business_writer_handoff import sign_source
from assistant_mesh.business_writer_seal import sealed_checkpoint
from tests import test_business_replication as replication


class WriterInventoryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = replication.BusinessReplicationTests('test_recover_only_verified_rows_from_the_sealed_source')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        self.secrets = ['private-message-body', 'private-worker-name', 'private-claim-id',
                        'private-action-response', 'private-route-error']
        with self.fixture.store.transaction() as db:
            db.execute('''CREATE TABLE worker_claim_receipts(
                node TEXT NOT NULL,claim_id TEXT NOT NULL,task_id TEXT,task_epoch INTEGER,
                recorded_at REAL NOT NULL,PRIMARY KEY(node,claim_id))''')
            db.execute('INSERT INTO worker_claim_receipts VALUES(?,?,?,?,?)',
                       (self.secrets[1], self.secrets[2], 'original', 7, 12))
            db.execute('INSERT INTO outbox(id,fingerprint,body,status,client_id,detail,created,delivery_route) '
                       'VALUES(?,?,?,?,?,?,?,?)',
                       ('unknown-notification', 'fingerprint', self.secrets[0], 'unknown', 'client',
                        canonical({'error': self.secrets[4]}), 12, 'channel'))
            db.execute('INSERT INTO agent_actions VALUES(?,?,?)',
                       ('unknown-action', 'fingerprint', canonical({'status': 'unknown', 'result': self.secrets[3]})))
        config = copy.deepcopy(self.fixture.config)
        for table in ('worker_claim_receipts', 'outbox'):
            config['tables'].append(table)
            config['excluded'].pop(table, None)
        self.fixture.journal.refresh(config)
        self.fixture.seal()
        self.checkpoint, self.seal_hash = sealed_checkpoint(self.fixture.store.path, 'original-handoff', 'source')

    def report(self, checkpoint=None, **kwargs):
        return inventory.inventory(self.fixture.store.path, checkpoint or self.checkpoint,
                                   kwargs.get('operation_id', 'original-handoff'), kwargs.get('source_holder', 'source'))

    def test_exact_sealed_snapshot_preserves_unknown_references_without_payloads_or_writes(self):
        database = Path(self.fixture.store.path)
        before = hashlib.sha256(database.read_bytes()).hexdigest()
        with patch('assistant_mesh.store.Store.__init__', side_effect=AssertionError('Store must stay closed')):
            report = self.report()
            self.assertEqual(report, self.report())
        self.assertEqual(before, hashlib.sha256(database.read_bytes()).hexdigest())
        text = canonical(report)
        for secret in self.secrets + ['original-thread', 'original-turn', 'Full business memory', 'Full original result']:
            self.assertNotIn(secret, text)
        self.assertEqual(self.checkpoint, report['checkpoint'])
        self.assertEqual(self.seal_hash, report['source_seal_sha256'])
        task = next(row for row in report['tables']['tasks']['records']
                    if row['references']['id'] == inventory.reference('task', 'original'))
        self.assertIn('native_effect_unsettled', task['preserve'])
        self.assertIn('retain_original_attempt', task['preserve'])
        self.assertIn('retain_original_native_history', task['preserve'])
        claim = report['tables']['worker_claim_receipts']['records'][0]
        self.assertEqual(task['references']['id'], claim['references']['task_id'])
        self.assertEqual(inventory.reference('claim', self.secrets[2]), claim['references']['claim_id'])
        self.assertEqual(7, claim['task_epoch'])
        notice = report['tables']['outbox']['records'][0]
        self.assertEqual('unknown', notice['state'])
        self.assertEqual('channel', notice['delivery_route'])
        self.assertIn('reconcile_original_operation_without_replay', notice['preserve'])
        action = next(row for row in report['tables']['agent_actions']['records']
                      if row['references']['id'] == inventory.reference('action', 'unknown-action'))
        self.assertIn('reconcile_original_operation_without_replay', action['preserve'])
        self.assertEqual(1, report['tables']['session_chunks']['count'])
        self.assertNotIn('records', report['tables']['session_chunks'])
        self.assertEqual(list(DEPENDENCIES), [row['name'] for row in report['dependencies']])
        self.assertTrue(all(row['status'] == 'unverified' for row in report['dependencies']))
        self.assertIn('notification_relays', report['missing_evidence_tables'])
        for field in ('effects_closed', 'runtime_retirement_verified', 'external_dependencies_verified', 'execution_authorized', 'ha_qualified'):
            self.assertIs(False, report[field])

    def test_refuses_stale_head_typed_rows_incarnation_and_other_original_operation(self):
        for field, value in (('sealed_journal_head', self.checkpoint['sealed_journal_head'] + 1),
                             ('generation', self.checkpoint['generation'] + 1),
                             ('incarnation', 'different-source'), ('manifest_sha256', '0' * 64)):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'checkpoint_position_conflict'):
                self.report(dict(self.checkpoint, **{field: value}))
        with self.assertRaisesRegex(ValueError, 'typed_rows_conflict'):
            self.report(dict(self.checkpoint, typed_rows_sha256='0' * 64))
        for values in ({'operation_id': 'replacement'}, {'source_holder': 'replacement'}):
            with self.assertRaisesRegex(ValueError, 'original_operation_conflict'):
                self.report(**values)
        with self.assertRaisesRegex(ValueError, 'source_seal_required'):
            inventory.inventory(self.fixture.template(), self.checkpoint, 'original-handoff', 'source')

    @unittest.skipUnless(shutil.which('ssh-keygen'), 'OpenSSH signing is required')
    def test_compact_documents_bind_the_original_signed_source_and_reject_substitutions(self):
        report = self.report()
        dependencies, retained = inventory.binding_documents(report)
        self.assertEqual(digest(report), dependencies['inventory_sha256'])
        self.assertEqual(dependencies['inventory_sha256'], retained['inventory_sha256'])
        self.assertTrue(all(len(canonical(doc)) <= 65536 for doc in (dependencies, retained)))
        key = self.root / 'source-key'
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)], check=True, timeout=15)
        plan = dict(operation_id='original-handoff', group='inventory-fixture', scope='business',
                    source_holder='source', next_owner='target',
                    previous=dict(owner=None, epoch=0, head=dict(index=0, sha256='0' * 64)),
                    external_dependencies_manifest_sha256=digest(dependencies), retained_effects_sha256=digest(retained))
        source = sign_source(plan, self.fixture.store.path, key)
        checkpoint = dict(source['body']['evidence']['checkpoint'], source_holder='source',
                          source_seal_sha256=source['body']['evidence']['source_seal_sha256'])
        transfer = dict(operation_id=plan['operation_id'], checkpoint=checkpoint)
        inventory.validate_binding_documents(dependencies, retained, transfer)
        for field, value in (('operation_id', 'replacement'), ('source_holder', 'replacement'),
                             ('source_seal_sha256', '0' * 64),
                             ('checkpoint', dict(self.checkpoint, sealed_journal_head=0))):
            bad = dict(retained, **{field: value})
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'transfer_binding_conflict'):
                inventory.validate_binding_documents(dependencies, bad, transfer)
        with self.assertRaisesRegex(ValueError, 'digest_conflict'):
            inventory.validate_binding_documents(dependencies, dict(retained, inventory_sha256='0' * 64), transfer)
        with self.assertRaisesRegex(ValueError, 'authority_claim_denied'):
            inventory.validate_binding_documents(dependencies, dict(retained, effects_closed=True), transfer)
        with self.assertRaisesRegex(ValueError, 'binding_format_conflict'):
            inventory.validate_binding_documents(dependencies, [], transfer)
        inventory.validate_binding_documents({'legacy': 'evidence'}, {'legacy': 'effects'}, transfer)

    def test_cli_creates_only_private_artifacts_and_does_not_replace_original_files(self):
        output = self.root / 'inventory'
        output.mkdir(mode=0o700)
        checkpoint = self.root / 'checkpoint.json'
        checkpoint.write_text(canonical(self.checkpoint))
        args = ['--database', self.fixture.store.path, '--checkpoint', str(checkpoint),
                '--operation-id', 'original-handoff', '--source-holder', 'source', '--output-directory', str(output)]
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(0, inventory.main(args))
        summary = json.loads(stdout.getvalue())
        self.assertEqual('inventory_written', summary['status'])
        documents = {}
        for file in output.iterdir():
            self.assertEqual(0o600, file.stat().st_mode & 0o777)
            documents[file.name] = json.loads(file.read_text())
        self.assertEqual({'inventory.json', 'dependencies.json', 'retained-effects.json'}, set(documents))
        self.assertEqual(digest(documents['inventory.json']), summary['inventory_sha256'])
        self.assertEqual(digest(documents['dependencies.json']), summary['external_dependencies_manifest_sha256'])
        self.assertEqual(digest(documents['retained-effects.json']), summary['retained_effects_sha256'])
        before = {file.name: file.read_bytes() for file in output.iterdir()}
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(2, inventory.main(args))
        self.assertEqual(before, {file.name: file.read_bytes() for file in output.iterdir()})


if __name__ == '__main__':
    unittest.main()
