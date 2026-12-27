"""No host inventory, physical devices, or production identities."""
import contextlib
import io
import json
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from assistant_mesh import rescue_observe as observer
from assistant_mesh.server import API
from tests import test_near_link
from tests.test_network_inventory import FixtureRunner


class RescueObserverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / 'observer.json'
        self.snapshot = observer.snapshot_path(self.config)
        self.scope = dict(schema=1, mesh_id='near-link-fixture', authority_id='authority',
                          owner_binding='owner', observer_id='phone')
        sysfs = patch.object(observer, '_SYS', self.root / 'sys')
        self.sysfs = sysfs.start()
        self.addCleanup(sysfs.stop)
        self.usb = dict(path_id='cable', label='工作电脑', usb=dict(port='2-3.1'))
        self.near = dict(path_id='local', label='工作电脑', device_type='computer',
                         near=dict(config=str(self.root/'identity.json'), peer_id='laptop',
                                   address='127.0.0.1', port=39840))

    def install(self, transport, *targets, **changes):
        value = dict(self.scope, transport=transport, targets=targets)
        self.config.write_text(json.dumps(dict(value, **changes)), encoding='utf8')
        self.config.chmod(0o600)

    def plug(self, port):
        physical = self.sysfs / 'devices' / 'test' / port
        physical.mkdir(parents=True)
        bus = self.sysfs / 'bus/usb/devices'
        bus.mkdir(parents=True, exist_ok=True)
        (bus / port).symlink_to(physical)
        (physical / 'idVendor').write_bytes(b'abcd\n')
        (physical / 'idProduct').write_bytes(b'9876\n')
        (physical / 'serial').write_bytes(b'MUST_NOT_READ')
        return physical

    def discover(self, kind, description, now=None):
        service = API(dict(node_id='authority', database=str(self.root/'authority.sqlite'), peers=[],
                           rescue=dict(mesh_id=self.scope['mesh_id'], owner_binding='owner'),
                           rescue_observers={'phone': {kind: str(self.snapshot)}}))
        if now is not None:
            service.store.clock = lambda: now
        result = service.dispatch('POST', '/v1/mesh/rescue',
                                  dict(action='discover', arguments=dict(observer_id='phone', description=description)),
                                  {'role': 'operator'})
        self.assertEqual(service.rescue.identities(), {})
        for row in result['candidates']:
            self.assertFalse(row['managed_use_authorized'])
            self.assertEqual(row['permissions'], [])
            self.assertEqual(row['capabilities'], [])
        return result

    def rows(self):
        return json.loads(self.snapshot.read_text(encoding='ascii'))['observations']

    def test_only_bound_usb_ports_are_read_and_two_hints_require_selection(self):
        first = self.plug('2-3.1')
        self.plug('2-3.2')
        self.plug('2-3.3')
        other = dict(self.usb, path_id='spare', usb=dict(port='2-3.2', vendor='ABCD', product='9876'))
        self.install('usb', self.usb, other)
        with patch('os.open', wraps=observer.os.open) as opened:
            result = observer.observe(self.config)
        files = [str(c.args[0]) for c in opened.call_args_list]
        self.assertEqual(files.count('idVendor'), 2)
        self.assertEqual(files.count('idProduct'), 2)
        self.assertFalse(any('serial' in f or '2-3.3' in f for f in files))
        self.assertEqual(result['observed'], 2)
        self.assertEqual(result['authenticated'], 0)
        self.assertEqual(stat.S_IMODE(self.snapshot.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.snapshot.parent.stat().st_mode), 0o700)
        for private in ('MUST_NOT_READ', 'abcd', '9876', str(self.root)):
            self.assertNotIn(private, self.snapshot.read_text())
        view = self.discover('usb', '我手机 USB 连着的电脑')
        self.assertEqual(view['state'], 'select')
        self.assertEqual({r['path_id'] for r in view['candidates']}, {'cable', 'spare'})
        self.assertTrue(all(r['connected'] and not r['authenticated'] for r in view['candidates']))
        shutil.rmtree(first)
        self.install('usb', self.usb, dict(other, usb=dict(other['usb'], vendor='ffff')))
        self.assertEqual(observer.observe(self.config)['observed'], 0)
        self.assertEqual(self.discover('usb', 'USB')['state'], 'not_found')

    def test_usb_does_not_follow_attribute_symlinks_or_links_outside_sys_devices(self):
        device = self.plug('2-3.1')
        self.install('usb', self.usb)
        for name in ('idVendor', 'idProduct'):
            path = device / name
            path.unlink()
            path.symlink_to(device/'serial')
            self.assertEqual(observer.observe(self.config)['unavailable'], 1)
            self.assertEqual(self.rows(), [])
            path.unlink()
            path.write_bytes(b'1000\n')
        outside = self.root / 'elsewhere/2-3.1'
        outside.parent.mkdir()
        device.rename(outside)
        device.symlink_to(outside)
        self.assertEqual(observer.observe(self.config)['unavailable'], 1)
        self.assertEqual(self.rows(), [])

    def test_network_inventory_only_reports_selected_active_medium_and_never_identifies_peer(self):
        runner = FixtureRunner()
        self.install('wifi', dict(path_id='radio', label='无线接口', interface='wlan0'),
                     dict(path_id='wire', label='以太网', interface='eth0'))
        with patch('assistant_mesh.network_inventory.platform.system', return_value='Linux'), \
                patch('assistant_mesh.network_inventory.run_readonly', side_effect=runner):
            report = observer.observe(self.config)
        self.assertEqual(report['observed'], 1)
        self.assertEqual(len(runner.calls), 4)
        row, = self.discover('wifi', 'Wi-Fi')['candidates']
        self.assertEqual(row['device_type'], 'interface')
        self.assertFalse(row['authenticated'] or row['connected'])
        self.assertEqual(row['path_id'], 'radio')
        for private in ('192.168.', 'wlan0', 'eth0', 'DO_NOT_PRINT'):
            self.assertNotIn(private, self.snapshot.read_text())
        self.assertEqual(self.discover('wifi', 'Wi-Fi 电脑')['state'], 'not_found')

    @unittest.skipUnless(shutil.which('openssl'), 'Disposable NearLink certificates require openssl')
    def test_cli_pinned_loopback_identity_to_discover_then_disconnect(self):
        fixture = test_near_link.NearLinkTest
        fixture.setUpClass()
        self.addCleanup(fixture.doClassCleanups)
        link = fixture()
        command = [sys.executable, '-m', 'assistant_mesh.rescue_observe', '--config', str(self.config)]
        with link._listener('127.0.0.1') as (_, port):
            target = dict(self.near, near=dict(self.near['near'], config=str(link.root/'phone.json'), port=port))
            self.install('lan', target)
            probe = subprocess.run(command, text=True, capture_output=True, timeout=10, check=True)
            self.assertEqual(json.loads(probe.stdout)['authenticated'], 1)
            view = self.discover('lan', '局域网的工作电脑')
            self.assertEqual(view['state'], 'candidate')
            row, = view['candidates']
            self.assertEqual((row['observer_id'], row['device_id'], row['path_id']), ('phone', 'laptop', 'local'))
            self.assertTrue(row['connected'] and row['fresh'] and row['authenticated'])
            expired, = self.discover('lan', '局域网', now=row['expires_at'])['candidates']
            self.assertFalse(expired['fresh'])
            public = probe.stdout + probe.stderr
            for private in ('127.0.0.1', str(self.root), str(link.root), 'phone.json', 'PRIVATE KEY'):
                self.assertNotIn(private, public + self.snapshot.read_text())
            self.assertNotIn('owner', public)
            # A pinned but foreign observer may not reuse credentials.
            other = link._config('foreign', 'phone', {'laptop': link.pins['laptop']}, node_id='other')
            self.install('lan', dict(target, near=dict(target['near'], config=str(other))))
            with patch.object(observer.near_link, 'exchange') as exchange:
                self.assertEqual(observer.observe(self.config)['unavailable'], 1)
                exchange.assert_not_called()
            self.assertEqual(self.rows(), [])
            wrong = link._config('mismatched', 'phone', {'laptop': link.pins['unregistered']})
            self.install('lan', dict(target, near=dict(target['near'], config=str(wrong))))
            self.assertEqual(observer.observe(self.config)['unavailable'], 1)
            self.assertEqual(self.rows(), [])
            self.install('lan', target)
            self.assertEqual(observer.observe(self.config)['authenticated'], 1)
        probe = subprocess.run(command, text=True, capture_output=True, timeout=10)
        self.assertEqual(probe.returncode, 1)
        self.assertEqual(json.loads(probe.stdout)['unavailable'], 1)
        self.assertEqual(self.discover('lan', '局域网')['state'], 'not_found')

    def test_registry_change_during_ping_drops_late_receipt(self):
        from types import SimpleNamespace
        self.install('lan', self.near)
        before = SimpleNamespace(node_id='phone', mesh_id='near-link-fixture', peers={'laptop': 'pin'})
        after = SimpleNamespace(node_id='phone', mesh_id='near-link-fixture', peers={'other': 'pin'})
        with patch.object(observer.near_link.NearIdentity, 'load', side_effect=[before, after]), \
                patch.object(observer.near_link, 'exchange', return_value={'status': 'pong', 'source_node_id': 'laptop'}):
            with self.assertRaisesRegex(ValueError, 'identity_changed'):
                observer.observe(self.config)
        self.assertEqual(self.rows(), [])

    def test_interface_failure_cannot_be_treated_as_an_authenticated_peer(self):
        self.install('wifi', dict(path_id='radio', label='无线接口', interface='wlan0'))
        with patch('assistant_mesh.network_inventory.platform.system', return_value='Linux'), \
                patch('assistant_mesh.network_inventory.run_readonly', return_value={'status': 'unavailable'}):
            self.assertEqual(observer.observe(self.config)['unavailable'], 1)
        self.assertEqual(self.rows(), [])

    def test_invalid_fields_do_not_probe_or_install_claimed_evidence(self):
        fail = [('usb', dict(self.usb, authenticated=True)), ('usb', dict(self.usb, usb={'port': '../1-2'})),
                ('usb', self.near), ('wifi', self.usb), ('ble', self.near),
                ('lan', dict(self.near, capabilities=['shell'])),
                ('lan', dict(self.near, near=dict(self.near['near'], address='example.invalid'))),
                ('lan', dict(self.near, near=dict(self.near['near'], address='8.8.8.8')))]
        with patch.object(observer, '_collect') as collect:
            for kind, target in fail:
                self.install(kind, target)
                with self.assertRaises(ValueError):
                    observer.observe(self.config)
            for options in ({'ttl_seconds': True}, {'ttl_seconds': 301}, {'targets': [self.usb, self.usb]},
                            {'output': str(self.root / 'elsewhere')}):
                self.install('usb', self.usb, **options)
                with self.assertRaises(ValueError):
                    observer.observe(self.config)
            collect.assert_not_called()
        self.assertFalse(self.snapshot.parent.exists())

    def test_no_overwrite_of_unowned_files_or_changed_snapshot(self):
        self.install('usb', self.usb)
        self.snapshot.parent.mkdir(mode=0o700)
        self.snapshot.write_bytes(b'existing')
        with self.assertRaises(ValueError):
            observer.observe(self.config)
        self.assertEqual(self.snapshot.read_bytes(), b'existing')
        self.snapshot.unlink()
        self.snapshot.parent.rmdir()
        observer.observe(self.config)
        self.snapshot.write_bytes(b'{"other":"private"}')
        with self.assertRaises(ValueError):
            observer.observe(self.config)
        self.assertEqual(self.snapshot.read_bytes(), b'{"other":"private"}')
        self.snapshot.unlink()
        self.snapshot.symlink_to(self.config)
        with self.assertRaises(ValueError):
            observer.observe(self.config)
        self.assertTrue(self.snapshot.is_symlink())

    def test_late_refresh_cannot_publish_after_config_change_or_expiry(self):
        self.install('usb', self.usb)
        self.plug('2-3.1')
        observer.observe(self.config)
        self.assertEqual(len(self.rows()), 1)

        def change(*args):
            self.assertEqual(self.rows(), [])
            self.install('usb', dict(self.usb, label='renamed'))
        with patch.object(observer, '_collect', side_effect=change):
            with self.assertRaisesRegex(ValueError, 'config_changed'):
                observer.observe(self.config)
        self.assertEqual(self.rows(), [])
        with patch('assistant_mesh.rescue_observe.time.time', side_effect=[1000, 1030]):
            self.assertEqual(observer.observe(self.config)['unavailable'], 1)
        self.assertEqual(self.rows(), [])

    def test_refresh_lock_and_private_cli_errors(self):
        self.install('usb', self.usb)
        scope = {k: v for k, v in self.scope.items() if k != 'schema'}
        with observer._publication(self.snapshot, dict(scope, transport='usb')):
            with self.assertRaises(BlockingIOError):
                observer.observe(self.config)
        self.config.chmod(0o644)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(observer.main(['--config', str(self.config)]), 1)
        self.assertNotIn(str(self.root), output.getvalue())
