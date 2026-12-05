"""Read-only startup checks using a real signed/activated SQLite handoff."""
import copy
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import unittest
from unittest.mock import patch

from assistant_mesh import business_writer_startup as startup
from assistant_mesh.business_journal import PREFIX, canonical, digest
from assistant_mesh.business_recovery import prepare_recovery
from assistant_mesh.business_writer_activation import activate_ledger
from assistant_mesh.business_writer_grant import Client, _expected
from assistant_mesh.business_writer_handoff import assemble_transfer, sign_source, sign_target
from tests.test_business_replication import BusinessReplicationTests


@unittest.skipUnless(shutil.which('ssh-keygen'), 'OpenSSH signing is required')
class BusinessWriterStartupTests(unittest.TestCase):
    def setUp(self):
        fixture = BusinessReplicationTests('test_recover_only_verified_rows_from_the_sealed_source')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.root = fixture.root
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

    def fingerprint(self):
        return hashlib.sha256(self.database.read_bytes()).hexdigest()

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
