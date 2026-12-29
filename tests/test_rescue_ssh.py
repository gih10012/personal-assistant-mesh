"""Synthetic owner installation. The only ssh on PATH is an isolated script."""
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from assistant_mesh import rescue_local as local, rescue_ssh as ssh
from assistant_mesh.enrollment_bootstrap import EnrollmentBootstrap
from assistant_mesh.server import API
from tests.test_enrollment_bootstrap import owned_file
from tests.test_rescue_enrollment import observation, verified_journal
from tests.test_rescue_members import BINDING, INVITE, OWNER, decision, publication


OP = '2' * 32


def host_pin(char=b'x'):
    key = b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20' + char * 32
    return b'approved ssh-ed25519 ' + base64.b64encode(key) + b'\n'


class TrustedProbeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.server = self.root / 'server'
        self.ssh = self.root / 'policy'
        self.pins = self.root / 'hosts'
        self.identity = self.root / 'identity'
        self.marker = self.root / 'invocations'
        self.script = self.root / 'business-action'
        self.script.write_text('#!/bin/sh\necho invoked >> ' + str(self.marker) + '\n')
        self.script.chmod(0o700)
        self.transport = self.root / 'ssh'
        self.transport.write_text('''#!/bin/sh
[ "$1" = -F ] && [ "$2" = "''' + str(self.ssh) + '''" ] || exit 1
[ "$3 $4 $5 $6 $7 $8" = "-o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10" ] || exit 1
shift 8
[ "$1 $2" = "-- approved" ] && [ "$#" = 3 ] || exit 1
exec /bin/sh -c "$3"
''')
        self.transport.chmod(0o700)
        if shutil.which('sha256sum'):
            (self.root / 'sha256sum').symlink_to(shutil.which('sha256sum'))
        self.host = (f'Host approved\n HostName device.invalid\n HostKeyAlias approved\n User alice\n'
                     f' UserKnownHostsFile {self.pins}\n GlobalKnownHostsFile none\n UpdateHostKeys no\n'
                     f' IdentitiesOnly yes\n IdentityFile {self.identity}\n')
        owned_file(self.ssh, self.host.encode())
        owned_file(self.pins, host_pin())
        owned_file(self.identity, b'inert identity metadata only')
        self.command = dict(verification_id='check-1', argv=[str(self.script), 'private-argument'],
                            executable_sha256=hashlib.sha256(self.script.read_bytes()).hexdigest())
        self.policy = dict(device_id='device', generation=1, enabled=True, ssh_alias='approved',
                           ssh_config=str(self.ssh), commands={'space': self.command})
        self.config = dict(database=str(self.root / 'db'), node_id='authority', peers=[],
                           rescue=dict(mesh_id='mesh', owner_binding='owner'), rescue_shell={'peer': self.policy})
        self.save()
        self.service = API(self.config)
        self.members = self.service.rescue
        self.cap = dict(capability_id='shell', action='space', expires_at=int(time.time()) + 9000)
        paths = patch.dict(os.environ, {'PATH': str(self.root)})
        paths.start()
        self.addCleanup(paths.stop)

    def save(self):
        owned_file(self.server, json.dumps(self.config).encode())

    def join(self, grant=True):
        self.members.dispatch('invite', dict(INVITE, **self.cap), peer=OWNER)
        self.members.register(publication(**self.cap), decision(**self.cap))
        if grant:
            self.grant()

    def grant(self):
        self.members.dispatch('grant', dict(self.cap, node_id='peer', version=2, request_id='grant'), peer=OWNER)

    def verify(self):
        return local.verify(self.server, 'peer', 'space')

    def check(self):
        return local.check(self.server, 'peer', 'space')

    def cli(self, mode, *extra, expect=0):
        proc = subprocess.run([sys.executable, '-m', 'assistant_mesh.rescue_local', '--config', str(self.server),
                               mode, '--node-id', 'peer', '--action', 'space', *extra],
                              timeout=10, capture_output=True, text=True)
        for secret in ['approved', str(self.root), 'device.invalid', 'alice', 'private-argument',
                       self.command['executable_sha256']]:
            self.assertNotIn(secret, proc.stdout + proc.stderr)
        self.assertEqual(proc.returncode, expect, (proc.stdout, proc.stderr))
        if expect != 2:
            self.assertEqual(proc.stderr, '')
            return json.loads(proc.stdout)

    @unittest.skipUnless(shutil.which('sha256sum'), 'local digest utility needed for the isolated POSIX peer')
    def test_real_cli_with_fake_transport_permission_separation_and_original_receipt(self):
        self.join(grant=False)
        self.assertEqual(self.cli('check', expect=1)['needs'], ['verify', 'owner_grant'])
        verified = self.cli('verify')
        self.assertEqual(verified['state'], 'verified')
        self.assertLessEqual(verified['verified_until'], time.time() + 30)
        self.assertEqual(self.verify()['state'], 'not_due')
        self.assertEqual(self.check()['needs'], ['owner_grant'])
        self.cli('run', '--operation-id', OP, expect=1)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.members.inspect('peer')['in_flight'], [])
        self.grant()
        self.assertEqual(self.cli('check')['state'], 'ready')
        self.assertEqual(self.cli('run', '--operation-id', OP)['state'], 'finished')
        self.assertEqual(self.cli('run', '--operation-id', OP)['state'], 'finished')
        self.assertEqual(self.marker.read_text(), 'invoked\n')

    def test_unjoined_owner_check_uses_original_observer_and_challenge_read_only(self):
        self.assertEqual(self.check()['needs'], ['observer', 'owner_challenge'])
        journal = verified_journal(self.root / 'bootstrap', time.time, device_id='device', node_id='peer',
                                   operation_id='check-1', action='space', proxy=True)
        dummy = owned_file(self.root / 'dummy', b'inert adapter')
        manifest = dict(schema=1, enabled=True, authority_kind='owner', enrollment=journal.document,
                        state_dir=str(journal.root), authorization=journal.authorization,
                        verifier_id=journal.verifier,
                        adapter=dict(argv=[dummy['path']], pins=[dummy], timeout_seconds=1),
                        challenge=dict(operation_id='check-1', capability_id='shell', action='space',
                                       revision=1, ttl_seconds=60, input=dummy, oracle=dummy,
                                       proxy=dict(source_device='device', proxy_binding='usb-1',
                                                  revision=1, ttl_seconds=50)),
                        inventory=dict(commands=[], network_metadata=False, candidates=[],
                                       harness=dict(name='test', version='1', command=None)))
        path = owned_file(self.root / 'manifest', json.dumps(manifest).encode())['path']
        EnrollmentBootstrap(path).bootstrap()
        self.config['rescue_enrollments'] = {'check-1': dict(node_id='peer', device_id='device', bootstrap=path)}
        self.config['rescue_observers'] = {'phone': {'usb': str(self.root / 'snapshot')}}
        self.save()
        now = int(time.time())
        row = observation(device_id='device', observed_at=now, expires_at=now + 100)
        before = journal.path.read_bytes()
        with patch('subprocess.Popen', side_effect=AssertionError('read-only')):
            for update, needs in [({}, 'explicit_invitation'),
                                  ({'observed_at': 1, 'expires_at': 2}, 'fresh_observation'),
                                  ({'authenticated': False}, 'device_authentication')]:
                value = dict(BINDING, observer_id='phone', transport='usb', observations=[dict(row, **update)])
                owned_file(self.root / 'snapshot', json.dumps(value).encode())
                self.assertEqual(self.check()['needs'], [needs])
            self.assertEqual(journal.path.read_bytes(), before)
            self.assertEqual(self.members.identities(), {})
            self.assertEqual(self.members.dispatch('list', {}, peer=OWNER), {'members': []})
            with self.assertRaises(ValueError):
                self.verify()

    def test_no_public_attestation_or_business_arguments(self):
        self.join()
        self.cli('verify', '--operation-id', OP, expect=2)
        self.cli('verify', '--authenticated-node', 'peer', expect=2)
        self.cli('verify', '--argv', 'private-argument', expect=2)
        self.cli('check', '--path-id', 'self-report', expect=2)
        with self.assertRaises((ValueError, PermissionError)):
            self.service.dispatch('POST', '/v1/mesh/rescue', dict(action='verify',
                                  arguments=dict(node_id='peer', action='space')), OWNER)
        self.assertFalse(self.marker.exists())

    def test_no_probe_for_unpinned_legacy_action_mismatch_or_old_generation(self):
        self.join()
        with patch('subprocess.Popen', side_effect=AssertionError('invalid policy launched')):
            original = self.command.pop('executable_sha256')
            self.save()
            self.assertEqual(self.check()['needs'], ['trusted_adapter'])
            with self.assertRaises(PermissionError):
                self.verify()
            self.command['executable_sha256'] = original
            for change in [dict(generation=2), dict(device_id='wrong'),
                           dict(commands={'space': dict(self.command, verification_id='different')})]:
                with patch.dict(self.policy, change):
                    self.save()
                    self.assertEqual(self.check()['state'], 'blocked')
                    with self.assertRaises(PermissionError):
                        self.verify()
            for executable in ['relative', '/tmp/not;echo', '/tmp/../bin/action', '$(wrong)']:
                with patch.dict(self.command, argv=[executable]):
                    self.save()
                    with self.assertRaises(ValueError):
                        self.verify()

    def test_pins_reject_extra_hosts_includes_and_unsafe_material_without_reading_identity(self):
        with patch.object(ssh, '_owner_bytes', wraps=ssh._owner_bytes) as read:
            self.assertEqual(ssh.pinned_ssh(self.ssh, 'approved')['endpoint'], ('device.invalid', 22))
            self.assertEqual([c[0][0] for c in read.call_args_list], [self.ssh, self.pins])
        for candidate in [self.host + 'Host *\n', self.host + 'Include elsewhere\n',
                          self.host.replace('approved', '*'), self.host.replace('File none', 'File /other'),
                          self.host.replace('Keys no', 'Keys yes'), self.host + 'ProxyCommand unchecked\n',
                          self.host + 'User bob\n', self.host + 'Port 65536\n']:
            self.ssh.write_text(candidate)
            with self.assertRaises(ValueError):
                ssh.pinned_ssh(self.ssh, 'approved')
        self.ssh.write_text(self.host)
        for candidate in [host_pin() * 2, host_pin().replace(b'approved', b'*'), b'approved ssh-ed25519 bad']:
            self.pins.write_bytes(candidate)
            with self.assertRaises(ValueError):
                ssh.pinned_ssh(self.ssh, 'approved')
        self.pins.write_bytes(host_pin())
        self.identity.chmod(0o644)
        with self.assertRaises(ValueError):
            ssh.pinned_ssh(self.ssh, 'approved')

    def test_receipt_binds_fresh_nonce_and_independent_expected_bytes(self):
        self.join()
        replies = []
        def respond(command):
            remote = command[-1]
            self.assertNotIn('private-argument', remote)
            self.assertNotIn(self.command['executable_sha256'], remote)
            challenge = remote.split("printf '%s%s' ")[1].split(' ')[0]
            replies.append(hashlib.sha256((challenge + self.command['executable_sha256']).encode()).hexdigest())
            return (replies[0] + '  -\n').encode()
        with patch.object(ssh, '_exchange', side_effect=respond):
            self.verify()
            self.assertEqual(self.check()['state'], 'ready')
            self.identity.write_bytes(b'rotated synthetic identity')
            self.assertEqual(self.check()['needs'], ['verify'])
            with self.assertRaisesRegex(PermissionError, 'challenge_failed'):
                self.verify()
            self.assertNotEqual(replies[0], replies[1])
            self.assertEqual(self.check()['needs'], ['verify'])
            self.assertEqual(self.verify()['state'], 'not_due')

    def test_owner_changes_during_probe_cannot_publish_stale_proof(self):
        self.join()
        def rotate(*args):
            self.pins.write_bytes(host_pin(b'y'))
        with patch.object(local, 'verify_executable', side_effect=rotate), self.assertRaises(PermissionError):
            self.verify()
        self.assertEqual(self.check()['needs'], ['verify'])
        self.pins.write_bytes(host_pin())
        self.assertEqual(self.check()['needs'], ['verify'])
        self.assertFalse(self.marker.exists())

    def test_retirement_while_awaiting_proof_blocks_publication_and_future_probes(self):
        self.join()
        def retire(*args):
            self.members.dispatch('leave', dict(node_id='peer', version=3, request_id='retire'), peer=OWNER)
        with patch.object(local, 'verify_executable', side_effect=retire) as exchange:
            with self.assertRaises(PermissionError):
                self.verify()
            self.assertEqual(self.check()['needs'], ['owner_rejoin'])
            with self.assertRaises(PermissionError):
                self.verify()
            exchange.assert_called_once()

    def test_concurrent_verify_waits_and_a_pause_resume_cannot_revalidate_old_claim(self):
        self.join()
        def interrupt(*args):
            waiting = self.verify()
            self.assertEqual(waiting['state'], 'not_due')
            self.assertGreater(waiting['retry_at'], time.time())
            for version, action in [(3, 'pause'), (4, 'resume')]:
                self.members.dispatch(action, dict(node_id='peer', version=version, request_id=action), peer=OWNER)
        with patch.object(local, 'verify_executable', side_effect=interrupt) as exchange:
            with self.assertRaises(PermissionError):
                self.verify()
            exchange.assert_called_once()
        self.assertEqual(self.check()['needs'], ['verify'])

    def test_failed_refresh_clears_live_evidence_and_honors_backoff(self):
        self.join()
        now = time.time()
        class TimedStore(local.Store):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, clock=lambda: now, **kwargs)
        with patch.object(local, 'Store', TimedStore), patch.object(local.time, 'time', lambda: now):
            with patch.object(local, 'verify_executable'):
                self.verify()
            now += 16
            self.assertEqual(self.check()['state'], 'ready')
            with patch.object(local, 'verify_executable', side_effect=TimeoutError):
                with self.assertRaises(TimeoutError):
                    self.verify()
            self.assertEqual(self.check()['needs'], ['verify'])
            self.assertGreater(self.verify()['retry_at'], now)
            now += 7201
            self.assertEqual(self.check()['needs'], ['peer_return'])
            self.assertIsNone(self.verify()['retry_at'])

    def test_invalidated_binding_never_runs_old_action_and_no_static_fallback(self):
        self.join()
        with patch.object(local, 'verify_executable'):
            self.verify()
        self.pins.write_bytes(host_pin(b'y'))
        with self.assertRaisesRegex(ValueError, 'path_not_active'):
            local.execute(self.server, 'peer', OP, action='space')
        self.assertFalse(self.marker.exists())
        self.assertEqual(local.execute(self.server, 'peer', OP)['state'], 'missing')
        self.assertEqual(self.check()['needs'], ['verify'])

    def test_wrong_executable_or_oversize_reply_does_not_publish_or_execute(self):
        self.join()
        self.script.write_text('#!/bin/sh\nexit 0\n')
        self.cli('verify', expect=1)
        self.assertEqual(self.check()['needs'], ['verify'])
        self.identity.write_bytes(b'rotated')
        self.transport.write_text('#!/bin/sh\nprintf "%100s" "bad"\n')
        with self.assertRaisesRegex(ValueError, 'invalid_receipt'):
            self.verify()
        self.assertEqual(self.check()['needs'], ['verify'])
        self.assertFalse(self.marker.exists())
