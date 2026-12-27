"""Isolated authority with mocked SSH. Never contact a host or read a real key."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from assistant_mesh import rescue_local as local
from assistant_mesh.server import API
from tests.test_rescue_members import INVITE, OWNER, decision, publication


OP = 'a' * 32
OTHER = 'b' * 32


class RescueLocalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.server = self.root / 'server.json'
        self.ssh = self.root / 'config'
        self.ssh.write_text('Host approved\n  HostName target.invalid\n')
        self.ssh.chmod(0o600)
        self.command = dict(verification_id='check-1', argv=['df', '-h', 'space separated'])
        self.policy = dict(device_id='device', generation=1, enabled=True, commands={'space': self.command},
                           ssh_alias='approved', ssh_config=str(self.ssh))
        self.config = dict(database=str(self.root / 'ledger'), node_id='authority', peers=[],
                           rescue=dict(mesh_id='mesh', owner_binding='owner'),
                           rescue_shell={'peer': self.policy})
        self.save()
        self.api = API(self.config)
        self.members = self.api.rescue
        self.paths = self.api.rescue_calls.paths
        deadline = int(time.time()) + 900
        self.cap = dict(capability_id='shell', action='space', expires_at=deadline)
        self.members.dispatch('invite', dict(INVITE, **self.cap), peer=OWNER)
        self.members.register(publication(**self.cap), decision(**self.cap))
        stub = patch('assistant_mesh.networking.subprocess.Popen')
        self.launch = stub.start()
        self.addCleanup(stub.stop)
        self.launch.return_value.returncode = 0

    def save(self):
        self.server.write_text(json.dumps(self.config), encoding='utf8')
        self.server.chmod(0o600)

    def grant(self):
        self.members.dispatch('grant', dict(self.cap, node_id='peer', version=2, request_id='grant'), peer=OWNER)

    def observe(self, kind='ssh', capabilities=('shell',)):
        # Synthetic trusted transport callback, separate from the action CLI.
        policy = local.shell_binding(self.server, 'peer', 'space')
        path = policy['path_id']
        self.paths.discover('peer', 1, path, kind)
        self.paths.observe('peer', 1, path, authenticated_node='peer', capabilities=capabilities, ttl=60)
        return path

    def action(self, op=OP):
        return local.execute(self.server, 'peer', op, action='space')

    def status(self, op=OP):
        return local.execute(self.server, 'peer', op)

    def cli(self, mode='run', *extra):
        args = ['--config', str(self.server), mode, '--node-id', 'peer', '--operation-id', OP]
        if mode == 'run':
            args.extend(['--action', 'space'])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = local.main(args + list(extra))
        for value in ['space separated', str(self.root), 'approved', 'private-result', 'target.invalid']:
            self.assertNotIn(value, output.getvalue())
        return code, json.loads(output.getvalue())

    def test_local_cli_preserves_original_result_and_only_exposes_a_summary(self):
        self.grant()
        path = self.observe()
        with self.api.store.transaction() as db:
            db.execute("INSERT INTO steering VALUES('pending','task',1,'body','submitting')")
        def launch(args, **opts):
            self.assertEqual(args[:3], ['ssh', '-F', str(self.ssh)])
            self.assertIn('BatchMode=yes', args)
            self.assertIn('StrictHostKeyChecking=yes', args)
            self.assertEqual(args[-3:], ['--', 'approved', "df -h 'space separated'"])
            self.assertEqual(opts['stdin'], subprocess.DEVNULL)
            self.assertFalse(opts.get('shell'))
            opts['stdout'].write(b'private-result')
            # Registration precedes process launch. A duplicate cannot start another process.
            self.assertEqual(self.action()['state'], 'unknown')
            return self.launch.return_value
        self.launch.side_effect = launch
        code, result = self.cli()
        self.assertEqual((code, result['operation_id'], result['state'], result['exit_code']), (0, OP, 'finished', 0))
        self.assertEqual(self.cli(), (0, result))
        self.assertEqual(self.cli('status'), (0, result))
        self.launch.assert_called_once()
        saved = self.api.rescue_calls.operation('peer', OP)
        self.assertEqual((saved['path_id'], saved['result']['output']), (path, 'private-result'))
        remote = self.api.dispatch('POST', '/v1/mesh/rescue', dict(action='operation', arguments={
            'node_id': 'peer', 'operation_id': OP}), OWNER)
        self.assertEqual(remote['result'], {'exit_code': 0, 'truncated': False})
        self.assertNotIn('private-result', json.dumps(remote))
        self.assertEqual(self.members.inspect('peer')['in_flight'], [])
        with self.api.store.transaction() as db:
            self.assertEqual(db.execute("SELECT state FROM steering WHERE id='pending'").fetchone()[0], 'submitting')

    def test_lost_receipt_restart_and_exit_only_read_original(self):
        self.grant()
        self.observe()
        self.launch.return_value.returncode = 255
        code, original = self.cli()
        self.assertEqual((code, original['state'], original['automatic_retry']), (3, 'unknown', False))
        self.assertEqual(self.action(), original)
        self.members.dispatch('leave', dict(request_id='stop', node_id='peer', version=3), peer=OWNER)
        with self.assertRaises(PermissionError):
            self.action(OTHER)
        self.config.pop('rescue_shell')
        self.save()
        self.ssh.unlink()
        self.assertEqual(self.members.inspect('peer')['in_flight'], [OP])
        self.launch.assert_called_once()
        # A separate status process after removing the installation uses only the original ledger.
        with patch('assistant_mesh.networking.subprocess.Popen', new=self.real_popen):
            reply = subprocess.run([sys.executable, '-m', 'assistant_mesh.rescue_local', '--config', str(self.server),
                                    'status', '--node-id', 'peer', '--operation-id', OP],
                                   timeout=10, capture_output=True, text=True)
        self.assertEqual((reply.returncode, json.loads(reply.stdout)), (3, original))
        self.assertEqual(reply.stderr, '')

    real_popen = subprocess.Popen

    def test_timeout_start_failure_and_signal_never_retry(self):
        self.grant()
        self.observe()
        child = self.launch.return_value
        child.wait.side_effect = [subprocess.TimeoutExpired('ssh', 30), 0]
        self.assertEqual(self.action()['state'], 'unknown')
        child.kill.assert_called_once()
        child.wait.side_effect = None
        child.returncode = -9
        self.assertEqual(self.action(OTHER)['state'], 'unknown')
        self.launch.side_effect = OSError('private-error')
        self.assertEqual(self.action('c' * 32)['state'], 'unknown')
        for op in (OP, OTHER, 'c' * 32):
            self.assertEqual(self.action(op), self.status(op))
        self.assertEqual(self.launch.call_count, 3)

    def test_verified_transport_and_grant_are_independent(self):
        with self.assertRaises(PermissionError):
            self.action()
        path = self.observe(capabilities=())
        self.grant()
        with self.assertRaises(PermissionError):
            self.action()
        self.observe()
        self.paths.failed('peer', 1, path)
        with self.assertRaises(PermissionError):
            self.action()
        self.assertEqual(self.status()['state'], 'missing')
        self.launch.assert_not_called()

    def test_overview_only_reports_the_current_installed_path_for_this_action(self):
        def overview():
            service = API(self.config)
            return service.dispatch('POST', '/v1/mesh/rescue', dict(action='overview',
                                    arguments={'node_id': 'peer'}), OWNER)
        self.grant()
        path = self.observe()
        self.paths.discover('peer', 1, 'different-action', 'ssh')
        self.paths.observe('peer', 1, 'different-action', authenticated_node='peer', capabilities=['shell'])
        valid = overview()
        self.assertEqual(valid['capabilities'][0]['verified_paths'], [path])
        self.assertEqual(valid['needs'], [])
        for change in [dict(enabled=False), dict(ssh_alias='replacement'), dict(device_id='other')]:
            with patch.dict(self.policy, change):
                current = overview()
                self.assertEqual(current['capabilities'][0]['verified_paths'], [])
                self.assertIn('verified_path', current['needs'])
                self.assertNotIn('approved', json.dumps(current))
                self.assertNotIn('space separated', json.dumps(current))
        self.ssh.unlink()
        self.assertIn('local_binding', overview()['needs'])
        self.launch.assert_not_called()

    def test_unrelated_paths_wrong_generation_or_action_and_changed_owner_inputs_are_fenced(self):
        self.grant()
        path = self.observe()
        cases = [dict(ssh_alias='other'), dict(enabled=False), dict(generation=True), dict(generation=2),
                 dict(ssh_alias='-x'), dict(device_id='other'), dict(extra='not allowed'),
                 dict(commands={'space': dict(self.command, argv=['different'])}),
                 dict(commands={'space': dict(self.command, argv=['invalid\0'])})]
        for change in cases:
            with self.subTest(change=change), patch.dict(self.policy, change):
                self.save()
                with self.assertRaises((PermissionError, ValueError)):
                    self.action()
        self.save()
        self.ssh.write_text('Host approved\n  HostName changed.invalid\n')
        with self.assertRaises(ValueError):
            self.action()
        self.config.update(rescue_routes={'peer': {'generation': 1, 'paths': {path: {'kind': 'ssh'}}}})
        self.ssh.write_text('Host approved\n  HostName target.invalid\n')
        self.save()
        with self.assertRaisesRegex(ValueError, 'dedicated_path'):
            self.action()
        self.launch.assert_not_called()

    def test_member_challenge_device_and_path_kind_checked_inside_reservation(self):
        self.grant()
        self.observe(kind='wifi')
        with self.assertRaises(PermissionError):
            self.action()
        for obj, key in [(self.command, 'verification_id'), (self.policy, 'device_id')]:
            with patch.dict(obj, {key: 'other'}):
                self.save()
                self.observe()
                with self.assertRaises(PermissionError):
                    self.action()
        self.assertEqual(self.status()['state'], 'missing')
        self.launch.assert_not_called()

    def test_revalidate_config_before_reserving_and_preserve_original_on_revoke(self):
        self.grant()
        self.observe()
        original = local._policy
        def disable(*args):
            value = original(*args)
            self.policy.update(enabled=False)
            self.save()
            return value
        with patch.object(local, '_policy', side_effect=disable), self.assertRaises(PermissionError):
            self.action()
        self.launch.assert_not_called()
        self.assertEqual(self.status()['state'], 'missing')
        self.policy.update(enabled=True)
        self.save()
        def revoke(**kwargs):
            self.members.dispatch('revoke', dict(request_id='stop', node_id='peer', version=3), peer=OWNER)
        self.launch.return_value.wait.side_effect = revoke
        self.assertEqual(self.action()['state'], 'finished')
        self.assertEqual(self.members.inspect('peer')['state'], 'revoked')
        with self.assertRaises(PermissionError):
            self.action(OTHER)
        self.assertEqual(self.status()['state'], 'finished')
        self.launch.assert_called_once()

    def test_nonzero_exit_is_a_terminal_receipt_and_mismatched_retry_is_rejected(self):
        self.grant()
        self.observe()
        self.launch.return_value.returncode = 2
        code, result = self.cli()
        self.assertEqual((code, result['state'], result['exit_code']), (1, 'finished', 2))
        self.command['argv'] = ['different']
        self.save()
        self.observe()
        with self.assertRaisesRegex(ValueError, 'operation_changed'):
            self.action()
        self.assertEqual(self.cli('status'), (0, result))
        self.launch.assert_called_once()

    def test_installed_grant_is_not_a_path_and_config_must_stay_private(self):
        self.grant()
        with self.assertRaisesRegex(ValueError, 'path_not_active'):
            self.action()
        self.observe()
        self.ssh.chmod(0o644)
        self.assertEqual(self.cli()[0], 1)
        self.ssh.chmod(0o600)
        old = self.ssh.rename(self.root / 'renamed')
        self.ssh.symlink_to(old)
        self.assertEqual(self.cli()[0], 1)
        self.assertEqual(self.status()['state'], 'missing')
        self.launch.assert_not_called()

    def test_no_ledger_initialization_or_status_side_effects(self):
        with patch.object(local, 'Store', wraps=local.Store) as writer:
            self.assertEqual(self.cli('status')[0], 4)
            writer.assert_not_called()
        original = self.config.copy()
        for bad in [dict(node_id='wrong'), dict(activated_ledger_guard='present'),
                    dict(database=str(self.root / 'missing'))]:
            self.config = dict(original, **bad)
            self.save()
            self.assertEqual(self.cli()[0], 1)
        self.assertFalse((self.root / 'missing').exists())
        self.server.chmod(0o644)
        self.assertEqual(self.cli('status')[0], 1)
        self.launch.assert_not_called()

    def test_no_shell_arguments_or_attestation_on_wire_or_cli(self):
        for role in ['operator', 'worker', 'agent_peer']:
            for action in ['shell', 'rescue_local', 'observe', 'run']:
                with self.assertRaises((ValueError, PermissionError)):
                    self.api.dispatch('POST', '/v1/mesh/rescue', dict(action=action, arguments={
                        'node_id': 'peer', 'argv': ['other']}), {'role': role})
        for mode, extra in [('run', '--argv'), ('run', '--ssh-alias'), ('status', '--action')]:
            out = io.StringIO()
            with contextlib.redirect_stderr(out), self.assertRaises(SystemExit):
                self.cli(mode, extra, 'private-input')
            self.assertNotIn('private-input', out.getvalue())
        self.launch.assert_not_called()
