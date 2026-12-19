from collections import deque
from contextlib import redirect_stderr
from io import StringIO
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from assistant_mesh import near_ble


PAYLOAD = bytes.fromhex('01 c0 a8 01 2a 20 fb')
ADVERTISEMENT = bytes.fromhex('18 21 75 dd e1 77 18 12 b9 bc ab 4c 0f 65 df 4a 99 2f') + PAYLOAD


class TestEndpointHint(unittest.TestCase):
    def test_wire_format(self):
        hint = near_ble.EndpointHint('192.168.1.42', 8443)
        self.assertEqual(near_ble.encode_endpoint_hint(hint.address, hint.port), PAYLOAD)
        self.assertEqual(near_ble.decode_endpoint_hint(PAYLOAD), hint)
        self.assertEqual(near_ble.parse_advertisement(b'\x02\x01\x04' + ADVERTISEMENT + b'\x00'), hint)
        for address, port in (('10.0.0.1', 1), ('172.31.0.1', 65535)):
            with self.subTest(address=address, port=port):
                self.assertEqual(near_ble.decode_endpoint_hint(near_ble.encode_endpoint_hint(address, port)),
                                 near_ble.EndpointHint(address, port))

    def test_invalid_endpoint_hints(self):
        for address in ('127.0.0.1', '169.254.1.1', '172.32.0.1', '192.0.2.10', '::1', '8.8.8.8'):
            with self.subTest(address=address), self.assertRaises(ValueError):
                near_ble.encode_endpoint_hint(address, 8443)
        for port in (True, 0, 65536):
            with self.subTest(port=port), self.assertRaises(ValueError):
                near_ble.encode_endpoint_hint('192.168.1.42', port)
        for data in (b'', PAYLOAD[:-1], b'\x02' + PAYLOAD[1:], PAYLOAD[:-2] + b'\0\0',
                     bytes.fromhex('01 7f 00 00 01 20 fb')):
            with self.subTest(data=data):
                self.assertIsNone(near_ble.decode_endpoint_hint(data))
        for data in (ADVERTISEMENT[:-1], b'\x02\x01', b'\x18\x20' + ADVERTISEMENT[2:],
                     ADVERTISEMENT + ADVERTISEMENT, ADVERTISEMENT + b'\x02\x01',
                     ADVERTISEMENT[:2] + b'\x00' + ADVERTISEMENT[3:]):
            with self.subTest(data=data):
                self.assertIsNone(near_ble.parse_advertisement(data))


class FakeDBusError(Exception):
    def __init__(self, *, name):
        super().__init__(name)
        self.name = name

    def get_dbus_name(self):
        return self.name


class TestBlueZAdvertisement(unittest.TestCase):
    def setUp(self):
        self.calls = Mock()
        self.bus = Mock(spec=('get_name_owner', 'get_object', 'close'))
        self.properties = Mock(spec=('Get', 'GetAll'))
        self.manager = Mock(spec=('RegisterAdvertisement', 'UnregisterAdvertisement'))
        self.loop = Mock(spec=('run', 'quit'))
        self.calls.attach_mock(self.bus, 'bus')
        self.calls.attach_mock(self.properties, 'properties')
        self.calls.attach_mock(self.manager, 'manager')
        self.calls.attach_mock(self.loop, 'loop')
        self.bus.get_name_owner.return_value = ':1.23'
        self.properties.Get.return_value = True
        self.properties.GetAll.return_value = {'SupportedInstances': 1, 'ActiveInstances': 1}
        self.pending = deque()
        self.manager.RegisterAdvertisement.side_effect = self.register
        self.loop.run.side_effect = self.run_loop
        self.loop.quit.side_effect = self.pending.clear
        self.advertisements = {}
        self.registration_error = None
        self.release = False

        def add_timeout(interval, callback):
            self.assertEqual(interval, 30_000)
            self.pending.append(callback)
            return 1

        advertisements = self.advertisements

        class ServiceObject:
            def __init__(self, bus, path):
                advertisements[path] = self

        dbus = SimpleNamespace(
            SystemBus=Mock(return_value=self.bus), String=str, UInt16=int, ByteArray=bytes, ObjectPath=str,
            service=SimpleNamespace(Object=ServiceObject, method=lambda *args, **kwargs: lambda method: method),
            Interface=lambda obj, iface: {
                'org.freedesktop.DBus.Properties': self.properties,
                'org.bluez.LEAdvertisingManager1': self.manager,
            }[iface],
            Dictionary=lambda data, *, signature: data, exceptions=SimpleNamespace(DBusException=FakeDBusError),
        )
        glib = SimpleNamespace(MainLoop=lambda: self.loop, timeout_add=add_timeout, source_remove=Mock())
        self.dbus_mainloop = Mock()
        self.glib = glib
        self.dbus = dbus
        load_bluez = patch.object(near_ble, '_load_bluez', return_value=(dbus, self.dbus_mainloop, glib))
        self.load_bluez = load_bluez.start()
        self.addCleanup(load_bluez.stop)

    def run_loop(self):
        while self.pending:
            self.pending.popleft()()

    def register(self, path, options, *, reply_handler, error_handler, timeout):
        self.assertEqual(options, {})
        self.assertEqual(timeout, 5)
        advertisement = self.advertisements[path]
        self.assertEqual(advertisement.GetAll('org.bluez.LEAdvertisement1', ':1.23'), {
            'Type': 'broadcast', 'ServiceData': {near_ble.SERVICE_UUID: PAYLOAD}, 'Timeout': 30,
        })
        with self.assertRaisesRegex(FakeDBusError, 'AccessDenied'):
            advertisement.Release(':1.99')
        if self.registration_error:
            self.pending.append(lambda: error_handler(self.registration_error))
        else:
            self.pending.append(reply_handler)
            if self.release:
                self.pending.append(lambda: advertisement.Release(':1.23'))

    def advertise(self, adapter='hci3'):
        return near_ble.advertise_endpoint(adapter, '192.168.1.42', 8443)

    def test_owned_registration_and_cleanup(self):
        self.assertEqual(near_ble.main(['--adapter', 'hci3', '--address', '192.168.1.42', '--port', '8443']), 0)
        self.dbus.SystemBus.assert_called_once_with(private=True, mainloop=self.dbus_mainloop.return_value)
        path, _ = self.manager.RegisterAdvertisement.call_args.args
        self.assertRegex(path, r'^/org/amita/near_ble/advertisement/a[0-9a-f]{32}$')
        self.assertEqual(self.calls.mock_calls[:4], [
            call.bus.get_name_owner('org.bluez'), call.bus.get_object(':1.23', '/org/bluez/hci3', introspect=False),
            call.properties.Get('org.bluez.Adapter1', 'Powered', timeout=5),
            call.properties.GetAll('org.bluez.LEAdvertisingManager1', timeout=5),
        ])
        self.assertEqual(self.calls.mock_calls[-2:], [call.manager.UnregisterAdvertisement(path, timeout=5),
                                                    call.bus.close()])

    def test_no_registration_on_powered_off_or_full_adapter(self):
        self.properties.Get.return_value = False
        with self.assertRaisesRegex(near_ble.NearbyAdvertisementError, 'powered off'):
            self.advertise()
        self.properties.Get.return_value = True
        self.properties.GetAll.return_value = {'SupportedInstances': 0, 'ActiveInstances': 1}
        with self.assertRaisesRegex(near_ble.NearbyAdvertisementError, 'no free LE advertising instances'):
            self.advertise()
        self.manager.RegisterAdvertisement.assert_not_called()
        self.manager.UnregisterAdvertisement.assert_not_called()
        self.assertEqual(self.bus.close.call_count, 2)

    def test_registration_failure_closes_own_bus(self):
        self.registration_error = FakeDBusError(name='org.bluez.Error.NotPermitted')
        with self.assertRaisesRegex(near_ble.NearbyAdvertisementError, 'NotPermitted'):
            self.advertise()
        self.manager.UnregisterAdvertisement.assert_not_called()
        self.bus.close.assert_called_once_with()

    def test_bluez_release_already_removed_registration(self):
        self.release = True
        self.advertise()
        self.manager.UnregisterAdvertisement.assert_not_called()
        self.glib.source_remove.assert_called_once_with(1)
        self.bus.close.assert_called_once_with()

    def test_cli_requires_explicit_valid_adapter_before_connecting(self):
        with redirect_stderr(StringIO()) as stderr, self.assertRaises(SystemExit) as exit_info:
            near_ble.main(['--address', '192.168.1.42', '--port', '8443'])
        self.assertEqual(exit_info.exception.code, 2)
        self.assertIn('--adapter', stderr.getvalue())
        with self.assertRaisesRegex(ValueError, 'explicit BlueZ adapter'):
            self.advertise(adapter='')
        self.load_bluez.assert_not_called()


if __name__ == '__main__':
    unittest.main()
