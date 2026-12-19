from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from threading import Barrier
import unittest
from unittest.mock import patch

from assistant_mesh import business_writer_commit as commit
from assistant_mesh.business_journal import PREFIX, digest
from assistant_mesh.business_recovery import prepare_recovery
from assistant_mesh.business_writer_activation import ActivatedLedger, activate_ledger
from assistant_mesh.business_writer_grant import _expected
from assistant_mesh.business_writer_handoff import assemble_transfer, sign_source, sign_target
from assistant_mesh.business_writer_reservation import RESERVE
from assistant_mesh.business_writer_seal import REQUEST, seal_writer
from assistant_mesh.store import Store
from tests import test_business_replication as replication


class ReservedCommitTests(unittest.TestCase):
    def test_commit_race_and_interrupted_original_on_activated_sqlite(self):
        fixture = replication.BusinessReplicationTests('test_recover_only_verified_rows_from_the_sealed_source')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        for task in ('cancel', 'race'):
            fixture.store.create_task('Reserved ' + task, task_id=task)
        fixture.baseline()
        fixture.seal()
        template = fixture.template()
        plan = dict(operation_id='original-handoff', group='sqlite-fixture', scope='business', source_holder='source',
                    next_owner='target', previous=dict(owner=None, epoch=0, head=dict(index=0, sha256='0' * 64)),
                    external_dependencies_manifest_sha256=digest({}), retained_effects_sha256=digest(fixture.unknown))
        source_key, target_key = (fixture.root / name for name in ('source', 'target'))
        for key in (source_key, target_key):
            subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)], check=True)
        source = sign_source(plan, fixture.store.path, source_key)
        candidate = fixture.root / 'candidate.db'
        prepare_recovery(fixture.replica.path, template, candidate, source['body']['evidence']['checkpoint'])
        target = sign_target(plan, source, source_key.with_suffix('.pub'), fixture.replica.path, template, candidate, target_key)
        handoff = (plan, source, target, source_key.with_suffix('.pub'), target_key.with_suffix('.pub'))
        transfer = assemble_transfer(*handoff)
        _, grant = _expected(transfer, dict(index=1, term=1))
        writer = fixture.root / 'writer'
        writer.mkdir(mode=0o700)
        boundary = dict(format='amita-quorum-digest/1', operation_id='activate', index=2, term=1,
                        digest=digest(['activate', digest(transfer)]))
        with patch('assistant_mesh.business_writer_activation.confirm_grant',
                   return_value=dict(receipt=grant, members=[1, 2], barrier=boundary)):
            activation = activate_ledger(*handoff, fixture.replica.path, template, candidate, writer, {}, fixture.unknown, {})
        grants = dict(voters={}, command_member=1, owner_token_file=None, local_holder='target')

        def command(task_id):
            return dict(format=RESERVE, operation_id='original-pause-' + task_id, group=plan['group'], scope=plan['scope'],
                        role='replica_writer', grant=grant['grant'], mutation_sha256=digest(dict(format=commit.PAUSE, task_id=task_id)))

        def admitted(_transfer, reservation, *args, **kwargs):
            return dict(receipt=grant, status='reservation_confirmed', replica_writer_reservation=reservation['operation_id'],
                        command_receipt=dict(reservation, format='amita-replica-writer-reservation-receipt/1',
                                             status='applied', index=3, term=1, request_sha256=digest(reservation)),
                        members=[1, 2], barrier=dict(boundary, operation_id='reserve-barrier', index=4,
                            digest=digest(['reserve-barrier', digest(transfer), digest(reservation)])))

        def run(task):
            return ActivatedLedger.commit_reserved_task_pause(activation, transfer, command(task), task, **grants)

        def inspect(task):
            return commit.inspect_task_pause(activation, transfer, command(task), task, local_holder='target')

        pins = {task: commit.capture_task_pause_source(activation, transfer, command(task), task, local_holder='target')
                for task in ('child', 'original', 'cancel', 'race', 'other')}
        database = Path(activation['database'])
        stale_copy = fixture.root / 'stale-activated-copy.db'
        shutil.copy2(database, stale_copy)

        def prevent(task):
            return ActivatedLedger.prevent_reserved_task_pause(activation, transfer, command(task), task,
                                                               original_source=pins[task], **grants)

        self.assertEqual(inspect('child')['status'], 'unknown')
        with self.assertRaisesRegex(ValueError, 'binding_conflict'):
            ActivatedLedger.commit_reserved_task_pause(activation, transfer, command('child'), 'child',
                                                       **dict(grants, local_holder='source'))
        rendezvous = Barrier(2)

        def racing(*args, **kwargs):
            rendezvous.wait(timeout=5)
            return admitted(*args, **kwargs)

        with patch.object(commit, 'confirm_replica_mutation', side_effect=racing), \
                patch.object(Store, '_control_task_in_db', wraps=Store._control_task_in_db) as transition:
            with ThreadPoolExecutor(max_workers=2) as workers:
                results = list(workers.map(run, ['child', 'child']))
            self.assertEqual(transition.call_count, 1)
        recorded = inspect('child')
        self.assertIn(recorded, results)
        self.assertEqual(recorded['evidence_sha256'], digest(recorded['receipt']))
        with patch.object(commit, 'confirm_replica_mutation', side_effect=AssertionError('historical replay contacted a voter')):
            self.assertEqual(run('child'), recorded)
            self.assertEqual(prevent('child'), recorded)

        # A copied pre-mutation ledger under the same canonical pathname has
        # the same historical activation and no rows for the committed child.
        retained_db = fixture.root / 'retained-original.db'
        database.rename(retained_db)
        try:
            stale_copy.rename(database)
            with self.assertRaisesRegex(ValueError, 'original_source_file_required'):
                prevent('child')
        finally:
            retained_db.replace(database)

        # Exit the process after the task update but before its receipt insert
        # and COMMIT. The separately durable original start survives SQLite recovery.
        original_record = commit._record

        def interrupt(db, key, value):
            if value['format'] == commit.COMMITTED:
                os._exit(73)
            original_record(db, key, value)

        pid = os.fork()
        if pid == 0:
            try:
                with patch.object(commit, 'confirm_replica_mutation', side_effect=admitted), patch.object(commit, '_record', interrupt):
                    run('original')
            finally:
                os._exit(74)
        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        self.assertEqual(os.WEXITSTATUS(status), 73)
        with patch.object(commit, 'confirm_replica_mutation', side_effect=AssertionError('unknown was retried')), \
                patch.object(Store, '_control_task_in_db', side_effect=AssertionError('unknown reran the mutation')):
            self.assertEqual(run('original'), dict(status='unknown', operation_id='original-pause-original'))
            self.assertEqual(inspect('original'), run('original'))
            self.assertEqual(prevent('original'), run('original'))
        with closing(sqlite3.connect(Path(activation['database']).as_uri() + '?mode=ro', uri=True)) as db:
            self.assertEqual(dict(db.execute('SELECT id,status FROM tasks')), {
                'child': 'paused', 'original': 'needs_review', 'cancel': 'pending', 'race': 'pending'})
            self.assertEqual(db.execute("SELECT COUNT(*) FROM agent_actions WHERE id LIKE 'raft-start-%'").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM agent_actions WHERE id LIKE 'raft-commit-%'").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM " + PREFIX +
                "events WHERE table_name='agent_actions' AND operation='upsert'").fetchone()[0], 3)

        with patch.object(commit, 'confirm_replica_mutation', side_effect=ValueError('quorum unavailable')):
            with self.assertRaisesRegex(ValueError, 'quorum unavailable'):
                prevent('cancel')
        self.assertEqual(inspect('cancel')['status'], 'unknown')
        with patch.object(commit, 'confirm_replica_mutation', side_effect=admitted):
            terminal = prevent('cancel')
        self.assertEqual(terminal['status'], 'not_executed')
        self.assertEqual(terminal['receipt']['source'], pins['cancel'])
        self.assertEqual(terminal['evidence_sha256'], digest(terminal['receipt']))
        with patch.object(commit, 'confirm_replica_mutation', side_effect=AssertionError('terminal was resubmitted')), \
                patch.object(Store, '_control_task_in_db', side_effect=AssertionError('excluded mutation ran')):
            self.assertEqual(run('cancel'), terminal)
            self.assertEqual(prevent('cancel'), terminal)
            self.assertEqual(inspect('cancel'), terminal)

        with patch.object(commit, 'confirm_replica_mutation', side_effect=racing), \
                patch.object(Store, '_control_task_in_db', wraps=Store._control_task_in_db) as transition:
            with ThreadPoolExecutor(max_workers=2) as workers:
                peers = [workers.submit(call, 'race') for call in (run, prevent)]
                results = [p.result() for p in peers]
            final = inspect('race')
            self.assertIn(final, results)
            self.assertIn(final['status'], ('committed', 'not_executed'))
            self.assertTrue(all(r == final or r['status'] == 'unknown' for r in results))
            self.assertEqual(transition.call_count, int(final['status'] == 'committed'))
        self.assertEqual(prevent('race'), final)
        self.assertEqual(run('race'), final)
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
            statuses = dict(db.execute("SELECT id,status FROM tasks WHERE id IN ('cancel','race')"))
            self.assertEqual(statuses['cancel'], 'pending')
            self.assertEqual(statuses['race'], 'paused' if final['status'] == 'committed' else 'pending')
        original = activation['original_position']
        seal_writer(activation['database'], dict(format=REQUEST, operation_id='next-handoff', source_holder='target',
                    authority=original['authority'], incarnation=original['incarnation'], generation=original['generation'] + 1,
                    manifest_sha256=original['manifest_sha256'], meta_keys=fixture.config['meta_keys']))
        self.assertEqual(inspect('child'), recorded)
        self.assertEqual(run('child'), recorded)
        with self.assertRaisesRegex(ValueError, 'business_writer_sealed'):
            run('other')
        with self.assertRaisesRegex(ValueError, 'business_writer_sealed'):
            prevent('other')
        self.assertEqual(prevent('cancel'), terminal)
