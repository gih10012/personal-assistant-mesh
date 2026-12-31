"""An isolated operator, SQLite ledger, private inbox and synthetic lightweight node."""
import contextlib
import io
import json
from pathlib import Path
import time
from unittest import TestCase
from unittest.mock import patch

from assistant_mesh import rescue_files as files
from assistant_mesh.rescue_file_rpc import CHUNK, ControlSource
from assistant_mesh.server import API
from assistant_mesh.store import Conflict
from tests.test_rescue_file_rpc import ExportFixture
from tests.test_rescue_members import INVITE, OWNER, decision, publication


class ReceiverFixture(ExportFixture):
    def setUp(self):
        super().setUp()
        self.dest = self.root / 'inbox'
        self.dest.mkdir(mode=0o700)
        self.result = self.dest / (self.op + '-note')
        self.part = self.dest / ('.' + self.result.name + '.part')
        self.control = self.private('control', dict(mesh_id='mesh', node_id='authority', target_node_id='peer',
                                                   token_file=self.token, control_url='https://unused.invalid'))
        self.policy = dict(manifest=self.spec, directory=str(self.dest),
                           routes=dict(primary=dict(kind='wifi', control=self.control)))
        self.config = dict(database=str(self.root / 'local'), peers=[], node_id='authority',
                           rescue=dict(owner_binding='owner', mesh_id='mesh'),
                           rescue_files={'peer': {'note': self.policy}})
        self.owner = self.private('server', self.config)
        self.local = API(self.config)
        self.remote = API(self.target)
        self.members = self.local.rescue
        cap = dict(capability_id='file.read', action='note', expires_at=int(time.time()) + 600)
        self.members.dispatch('invite', dict(INVITE, **cap), peer=OWNER)
        self.members.register(publication(**cap), decision(**cap))
        self.grant = dict(cap, node_id='peer', version=2, request_id='grant')
        self.reads = []

    def allow(self):
        self.members.dispatch('grant', self.grant, peer=OWNER)

    def call(self, mode='fetch'):
        return files.execute(self.owner, mode, 'peer', self.op, file_id='note' if mode == 'fetch' else None)

    def request(self, path, body, **options):
        self.reads.append((body['offset'], body['count']))
        return self.remote.dispatch('POST', path, body, self.peer)

    def interrupt(self):
        def cut(path, body, **options):
            if body['offset']:
                raise ConnectionError('test interruption')
            return self.request(path, body)
        with patch('assistant_mesh.worker.Client.request', side_effect=cut):
            report = self.call()
        self.assertEqual(report['state'], 'partial')
        self.assertEqual(report['offset'], CHUNK)
        self.assertFalse(self.result.exists())
        self.assertEqual(self.part.read_bytes(), self.body[:CHUNK])


class ReceiverTests(ReceiverFixture, TestCase):
    def test_cli_real_loopback_original_number_and_private_result(self):
        self.policy['routes']['primary']['control'] = self.start()
        self.private('server', self.config)
        self.allow()
        args = ['--config', self.owner, 'fetch', '--node-id', 'peer',
                '--operation-id', self.op, '--file-id', 'note']
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(files.main(args), 0)
        value = json.loads(out.getvalue())
        self.assertEqual(value['state'], 'finished')
        self.assertEqual(value['offset'], len(self.body))
        self.assertEqual(self.result.read_bytes(), self.body)
        self.assertEqual(self.result.stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.part.exists())
        self.assertNotIn(str(self.root), out.getvalue())
        self.assertEqual(self.members.inspect('peer')['in_flight'], [])
        with self.local.store.transaction() as db:
            progress = files.progress_view(db, 'peer', 1)
            self.assertEqual(progress['state'], 'finished')
            self.assertEqual(progress['operation_id'], self.op)
            self.assertIsNone(files.progress_view(db, 'peer', 2))
            self.assertNotIn('file_id', progress)
            self.assertNotIn('sha256', json.dumps(progress))
        self.members.dispatch('leave', dict(node_id='peer', request_id='leave', version=3), peer=OWNER)
        with patch('assistant_mesh.worker.Client.request') as send:
            self.assertEqual(self.call(), value)
            self.assertEqual(self.call('file-status'), value)
            self.assertEqual(self.call('resume'), value)
            send.assert_not_called()

    def test_no_business_grant_no_probe_even_for_authorized_peer(self):
        with patch('assistant_mesh.worker.Client.request') as send:
            with self.assertRaises(PermissionError):
                self.call()
            send.assert_not_called()
        self.assertEqual(self.call('file-status')['state'], 'missing')

    def test_interrupted_resume_rechecks_prefix_and_never_restarts_on_fetch(self):
        self.allow()
        self.interrupt()
        with self.part.open('ab') as target:
            target.write(b'uncommitted')
        self.reads.clear()
        with patch('assistant_mesh.worker.Client.request', side_effect=self.request):
            self.assertEqual(self.call()['state'], 'partial')
            self.assertEqual(self.reads, [])
            self.assertEqual(self.call('resume')['state'], 'finished')
        self.assertEqual([p for p, n in self.reads if n], [CHUNK, 2*CHUNK])
        self.assertEqual(self.result.read_bytes(), self.body)

    def test_different_source_or_bad_partial_fails_before_network(self):
        self.allow()
        self.interrupt()
        with patch('assistant_mesh.worker.Client.request') as send:
            self.policy['manifest'] = dict(self.spec, sha256='f'*64)
            self.private('server', self.config)
            with self.assertRaises(Conflict):
                self.call('resume')
            self.policy['manifest'] = self.spec
            self.private('server', self.config)
            self.part.write_bytes(b'x' * CHUNK)
            with self.assertRaises(Conflict):
                self.call('resume')
            send.assert_not_called()
        self.assertFalse(self.result.exists())

    def test_exit_during_read_stops_before_next_chunk_or_publication(self):
        self.allow()

        def revoke(path, body, **kwargs):
            data = self.request(path, body)
            if body['offset'] == CHUNK:
                self.members.dispatch('revoke', dict(node_id='peer', version=3, request_id='out'), peer=OWNER)
            return data
        with patch('assistant_mesh.worker.Client.request', side_effect=revoke):
            with self.assertRaises(PermissionError):
                self.call()
            with self.assertRaises(PermissionError):
                self.call('resume')
        self.assertEqual([p for p, n in self.reads if n], [0, CHUNK])
        self.assertEqual(self.call('file-status')['offset'], CHUNK)
        self.assertFalse(self.result.exists())
        self.assertEqual(self.call('cancel')['state'], 'cancelled')
        self.assertFalse(self.part.exists())
        self.assertEqual(self.members.inspect('peer')['in_flight'], [])

    def test_no_overwrite_no_alias_substitution_or_symlink(self):
        self.allow()
        self.result.symlink_to(self.source)
        with patch('assistant_mesh.worker.Client.request', side_effect=self.request):
            with self.assertRaises(Conflict):
                self.call()
        self.assertEqual(Path(self.source).read_bytes(), self.body)
        self.assertEqual(self.members.inspect('peer')['in_flight'], [])
        self.result.unlink()
        self.interrupt()
        with self.assertRaises(Conflict):
            files.execute(self.owner, 'fetch', 'peer', self.op, file_id='another')
        self.part.unlink()
        self.part.symlink_to(self.source)
        with self.assertRaises(Conflict):
            self.call('resume')

    def test_crash_after_publish_before_commit_finishes_without_redownloading(self):
        self.allow()
        with patch('assistant_mesh.worker.Client.request', side_effect=self.request), patch.object(
                files._Transfer, '_finish', side_effect=RuntimeError('synthetic stop')):
            with self.assertRaisesRegex(RuntimeError, 'synthetic stop'):
                self.call()
        self.assertEqual(self.result.read_bytes(), self.body)
        self.assertEqual(self.call('file-status')['state'], 'partial')
        with patch('assistant_mesh.worker.Client.request') as send:
            self.assertEqual(self.call('resume')['state'], 'finished')
            send.assert_not_called()
        self.assertEqual(self.members.inspect('peer')['in_flight'], [])

    def test_invalid_chunk_never_published_and_drain_can_resolve(self):
        self.allow()
        with patch.object(ControlSource, 'read', side_effect=lambda x, n: b'x'*n):
            with self.assertRaises(Conflict):
                self.call()
        self.assertFalse(self.result.exists())
        self.members.dispatch('drain', dict(node_id='peer', version=3, request_id='drain'), peer=OWNER)
        self.assertEqual(self.call('cancel')['state'], 'cancelled')
        self.assertEqual(self.members.inspect('peer')['state'], 'paused')

    def test_no_available_path_no_reservation_and_concurrent_fetch_is_fenced(self):
        self.allow()
        with patch('assistant_mesh.worker.Client.request', side_effect=TimeoutError):
            self.assertEqual(self.call()['state'], 'not_submitted')
        self.assertEqual(self.call('file-status')['state'], 'missing')
        with files.inbox(self.policy['directory'], self.spec, self.op):
            with self.assertRaisesRegex(Conflict, 'busy'):
                self.call()

    def test_published_before_exit_can_settle_locally_without_grant_or_path_proof(self):
        self.allow()
        with patch('assistant_mesh.worker.Client.request', side_effect=self.request), patch.object(
                files._Transfer, '_finish', side_effect=RuntimeError('power loss')):
            with self.assertRaises(RuntimeError):
                self.call()
        self.members.dispatch('leave', dict(node_id='peer', version=3, request_id='exit'), peer=OWNER)
        with patch('assistant_mesh.worker.Client.request') as send, patch.object(
                files.RescuePaths, 'record_receipt') as record:
            self.assertEqual('finished', self.call('resume')['state'])
            self.assertEqual(self.result.read_bytes(), self.body)
            self.assertEqual([], self.members.inspect('peer')['in_flight'])
            self.assertEqual('left', self.members.inspect('peer')['state'])
            send.assert_not_called()
            record.assert_not_called()

    def test_drain_after_link_only_recovers_exact_published_inode(self):
        self.allow()
        with patch('assistant_mesh.worker.Client.request', side_effect=self.request), patch.object(
                files._Transfer, '_finish', side_effect=RuntimeError('power loss')):
            with self.assertRaises(RuntimeError):
                self.call()
        self.members.dispatch('drain', dict(node_id='peer', version=3, request_id='drain'), peer=OWNER)
        original = self.dest / 'moved'
        self.result.rename(original)
        with self.assertRaises(PermissionError):
            self.call('resume')
        self.result.write_bytes(self.body)
        self.result.chmod(0o600)
        with self.assertRaises(Conflict):
            self.call('resume')
        original.replace(self.result)
        self.assertEqual('finished', self.call('resume')['state'])
        self.assertEqual('paused', self.members.inspect('peer')['state'])

    def test_retry_initial_checkpoint_crash_cannot_overwrite_private_files(self):
        self.allow()
        with patch('assistant_mesh.worker.Client.request', side_effect=self.request):
            with patch.object(files._Transfer, '_save', side_effect=RuntimeError('power loss')):
                with self.assertRaises(RuntimeError):
                    self.call()
            self.assertEqual(self.call('file-status')['state'], 'missing')
            self.assertEqual(self.part.read_bytes(), b'')
            self.part.write_bytes(b'unrelated')
            with self.assertRaises(Conflict):
                self.call()
            self.assertEqual(self.part.read_bytes(), b'unrelated')
            self.part.write_bytes(b'')
            self.assertEqual(self.call()['state'], 'finished')
            self.assertEqual(self.result.read_bytes(), self.body)
