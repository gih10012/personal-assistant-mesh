"""Synthetic credentials and pipes only. Never invoke an SSH client or daemon."""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import TestCase, skipUnless
from unittest.mock import patch

from assistant_mesh import rescue_sftp as sftp
from assistant_mesh.rescue_file_rpc import CHUNK, ControlSource
from assistant_mesh.store import Conflict
from tests.test_rescue_files import ReceiverFixture
from tests.test_rescue_members import OWNER
from tests.test_rescue_ssh import host_pin


SERVER = '/usr/lib/openssh/sftp-server'
openssh = skipUnless(os.access(SERVER, os.X_OK), 'optional local OpenSSH SFTP server binary')


class SFTPTests(ReceiverFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.identity = self.private('identity', b'inert metadata only')
        self.pins = self.private('host-pins', host_pin())
        cfg = self.private('policy', (
            'Host approved\n HostName device.invalid\n HostKeyAlias approved\n User synthetic\n'
            f' UserKnownHostsFile {self.pins}\n GlobalKnownHostsFile none\n UpdateHostKeys no\n'
            f' IdentitiesOnly yes\n IdentityFile {self.identity}\n'))
        self.settings = dict(ssh_config=cfg, ssh_alias='approved', path=self.source)
        self.policy['routes'] = dict(backup=dict(kind='ssh', sftp=self.settings))
        self.private('server', self.config)
        self.marker = self.root / 'launches'
        env = patch.dict(os.environ, {'PATH': str(self.root)}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.fake(f'os.execv({SERVER!r}, ["sftp-server", "-R"])')

    def fake(self, body):
        fake = self.root / 'ssh'
        args = ['-F', self.settings['ssh_config'], '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                '-o', 'ConnectTimeout=10', '-s', '--', 'approved', 'sftp']
        fake.write_text(f'#!{sys.executable}\nimport os, sys\n'
                        f'if sys.argv[1:] != {args!r}: sys.exit(90)\n'
                        f'with open({str(self.marker)!r}, "ab") as f: f.write(b".")\n' + body + '\n')
        fake.chmod(0o700)

    def adapter(self, settings=None, guard=lambda: None):
        adapter = sftp.SFTPSource(settings or self.settings, self.spec, self.op, guard)
        self.addCleanup(adapter.close)
        return adapter

    def cli(self, mode, *options, expect=0):
        result = subprocess.run([sys.executable, '-m', 'assistant_mesh.rescue_files', '--config', self.owner,
                                 mode, '--node-id', 'peer', '--operation-id', self.op, *options],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, expect, (result.stdout, result.stderr))
        self.assertFalse(result.stderr)
        for private in [str(self.root), 'device.invalid', 'approved', self.spec['sha256'], 'private-test-bytes']:
            self.assertNotIn(private, result.stdout)
        return json.loads(result.stdout)

    def test_constructor_and_bad_requests_do_not_connect(self):
        adapter = self.adapter()
        self.assertEqual(adapter.endpoint, ('device.invalid', 22))
        self.assertEqual(adapter.stamp, self.adapter().stamp)
        adapter.close()
        for path in ['relative', '//else', '/a/./b', '/a/../b', '/a/b/', '/a\nb', '/a\0b', '/x'*33]:
            with self.assertRaises(ValueError):
                self.adapter(dict(self.settings, path=path))
        for args in [(False, 5), (-1, 3), (0, True), (1, 0), (0, CHUNK+1), (len(self.body), 1)]:
            with self.assertRaises(ValueError):
                adapter.read(*args)
        with self.assertRaises(ValueError):
            self.adapter(dict(self.settings, argv=['disallowed']))
        with self.assertRaises(PermissionError):
            self.call()
        self.assertFalse(self.marker.exists())

    def test_pin_rotation_before_launch_or_guard_refusal_prevents_transport(self):
        adapter = self.adapter()
        self.private('host-pins', host_pin(b'y'))
        with self.assertRaises(PermissionError):
            adapter.read(0, 0)
        self.assertNotEqual(self.adapter().stamp, adapter.stamp)
        with self.assertRaises(PermissionError):
            self.adapter(guard=lambda: self.fail_closed()).read(0, 0)
        self.assertFalse(self.marker.exists())

    @staticmethod
    def fail_closed():
        raise PermissionError('synthetic revoke')

    def test_malformed_version_oversized_and_unmatched_replies_are_bounded(self):
        for packet in [b'\x00\x00\x00\x05\x02\x00\x00\x00\x04', b'\xff'*4,
                       b'\x00\x00\x00\x05\x67\x00\x00\x00\x03']:
            self.fake(f'os.write(1, {packet!r})')
            adapter = self.adapter()
            with self.assertRaises(ValueError):
                adapter.read(0, 0)
            self.assertIsNone(adapter._child)

    def test_hung_process_and_connection_loss_cleanup(self):
        self.fake('import time; time.sleep(30)')
        adapter = self.adapter()
        with patch.object(sftp, '_TIMEOUT', 0.1), self.assertRaises(TimeoutError):
            adapter.read(0, 0)
        self.assertIsNone(adapter._child)
        self.fake('sys.exit(255)')
        self.allow()
        self.assertEqual(self.call()['state'], 'not_submitted')
        self.assertFalse(self.part.exists())

    @openssh
    def test_real_subsystem_cli_multiple_chunks_and_idempotent_status(self):
        self.allow()
        report = self.cli('fetch', '--file-id', 'note')
        self.assertEqual(report['state'], 'finished')
        self.assertEqual(report['offset'], len(self.body))
        self.assertEqual(self.result.read_bytes(), self.body)
        self.assertEqual(self.result.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.cli('file-status'), report)
        self.assertEqual(self.cli('fetch', '--file-id', 'note'), report)
        self.assertEqual(self.marker.read_bytes(), b'.')
        self.assertEqual(Path(self.source).read_bytes(), self.body)

    @openssh
    def test_sftp_symlink_parent_symlink_leaf_and_source_replacement(self):
        alias = self.root / 'alias'
        alias.symlink_to(self.root)
        leaf = self.root / 'leaf'
        leaf.symlink_to(self.source)
        for path in [alias / 'document', leaf, self.root]:
            with self.assertRaises(PermissionError):
                self.adapter(dict(self.settings, path=str(path))).read(0, 0)
        source = self.adapter()
        self.assertEqual(source.read(0, 0), b'')
        self.assertEqual(source.read(759, CHUNK), self.body[759:759+CHUNK])
        self.private('document', b'short')
        with self.assertRaises(PermissionError):
            source.read(CHUNK, CHUNK)

    @openssh
    def test_wrong_digest_cannot_publish(self):
        self.allow()
        self.private('document', b'x' * len(self.body))
        with self.assertRaises(Conflict):
            self.call()
        self.assertFalse(self.result.exists())
        self.call('cancel')
        self.assertFalse(self.part.exists())

    @openssh
    def test_identity_change_and_owner_revoke_between_blocks(self):
        self.allow()
        source = self.adapter()
        source.read(0, 0)
        self.private('identity', 'different inert metadata')
        with self.assertRaises(PermissionError):
            source.read(0, 5)
        read = sftp.SFTPSource.read

        def revoke(source, offset, count):
            if offset:
                self.members.dispatch('leave', dict(request_id='exit', node_id='peer', version=3), peer=OWNER)
            return read(source, offset, count)
        with patch.object(sftp.SFTPSource, 'read', revoke):
            with self.assertRaises(PermissionError):
                self.call()
        self.assertFalse(self.result.exists())
        self.assertEqual(self.part.read_bytes(), self.body[:CHUNK])
        self.assertEqual(self.call('file-status')['offset'], CHUNK)

    @openssh
    def test_sftp_interruption_resumes_via_control_using_the_same_receipt(self):
        self.allow()
        read = sftp.SFTPSource.read

        def disconnect(source, offset, count):
            if offset:
                raise ConnectionError('synthetic loss')
            return read(source, offset, count)
        with patch.object(sftp.SFTPSource, 'read', disconnect):
            report = self.call()
        self.assertEqual(report['state'], 'partial')
        self.assertEqual(report['offset'], CHUNK)
        self.policy['routes'] = dict(local=dict(kind='wifi', control=self.control))
        self.private('server', self.config)
        with patch('assistant_mesh.worker.Client.request', side_effect=self.request):
            result = self.call('resume')
        self.assertEqual(result['operation_id'], report['operation_id'])
        self.assertEqual(result['state'], 'finished')
        self.assertEqual([start for start, size in self.reads if size], [CHUNK, CHUNK*2])
        self.assertEqual(self.result.read_bytes(), self.body)

    @openssh
    def test_live_automatic_fallback_between_distinct_authenticated_transports(self):
        self.allow()
        self.policy['routes']['control'] = dict(kind='wifi', control=self.start())
        self.private('server', self.config)
        attempts = []

        def wrap(read):
            def record(source, offset, count):
                if count:
                    attempts.append((type(source), offset))
                    if len(attempts) == 1:
                        raise ConnectionError('lost first range')
                return read(source, offset, count)
            return record
        with patch.object(ControlSource, 'read', wrap(ControlSource.read)), patch.object(
                sftp.SFTPSource, 'read', wrap(sftp.SFTPSource.read)):
            report = self.call()
        self.assertEqual(report['state'], 'finished')
        self.assertEqual(self.result.read_bytes(), self.body)
        self.assertEqual([offset for _, offset in attempts], [0, 0, CHUNK, 2*CHUNK])
        self.assertNotEqual(attempts[0][0], attempts[1][0])
        self.assertEqual(self.marker.read_bytes(), b'.')

    @openssh
    def test_zero_byte_source_and_opaque_unicode_path(self):
        import hashlib
        self.allow()
        self.settings['path'] = self.private('empty 文档 $', b'')
        self.spec.update(size=0, sha256=hashlib.sha256(b'').hexdigest())
        self.private('server', self.config)
        self.assertEqual(self.call()['state'], 'finished')
        self.assertEqual(self.result.read_bytes(), b'')
