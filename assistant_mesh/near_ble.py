"""Opt-in BLE hints for an AMITA LAN endpoint."""

import argparse
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network
import re
import struct
from typing import Optional
from uuid import UUID, uuid4


SERVICE_UUID = '2f994adf-650f-4cab-bcb9-121877e1dd75'
_SERVICE_UUID_LE = UUID(SERVICE_UUID).bytes[::-1]
_SERVICE_DATA_128 = 0x21
_VERSION = 1
_PAYLOAD = struct.Struct('!B4sH')
_RFC1918 = tuple(IPv4Network(block) for block in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))

_BLUEZ = 'org.bluez'
_ADAPTER = _BLUEZ + '.Adapter1'
_MANAGER = _BLUEZ + '.LEAdvertisingManager1'
_ADVERTISEMENT = _BLUEZ + '.LEAdvertisement1'
_PROPERTIES = 'org.freedesktop.DBus.Properties'
_ADVERTISEMENT_PATH = '/org/amita/near_ble/advertisement'
_DBUS_TIMEOUT = 5


@dataclass(frozen=True)
class EndpointHint:
    address: str
    port: int


class NearbyAdvertisementError(RuntimeError):
    pass


def _is_rfc1918(address):
    return any(address in block for block in _RFC1918)


def encode_endpoint_hint(address: str, port: int) -> bytes:
    """Encode the seven service-data bytes, which contain no peer identity."""
    if not isinstance(address, str):
        raise ValueError('address must be an RFC1918 IPv4 address')
    ip = IPv4Address(address)
    if not _is_rfc1918(ip):
        raise ValueError('address must be an RFC1918 IPv4 address')
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('port must be between 1 and 65535')
    return _PAYLOAD.pack(_VERSION, ip.packed, port)


def decode_endpoint_hint(payload: bytes) -> Optional[EndpointHint]:
    """Parse data for SERVICE_UUID. The result is an unverified address hint."""
    if len(payload) != _PAYLOAD.size:
        return None
    version, address, port = _PAYLOAD.unpack(payload)
    ip = IPv4Address(address)
    if version != _VERSION or not port or not _is_rfc1918(ip):
        return None
    return EndpointHint(str(ip), port)


def parse_advertisement(data: bytes) -> Optional[EndpointHint]:
    """Read AMITA service data from length-prefixed BLE advertising structures."""
    offset = 0
    hint = None
    while offset < len(data):
        length = data[offset]
        if not length:
            break
        end = offset + length + 1
        if end > len(data):
            return None
        value = data[offset + 2:end]
        if data[offset + 1] == _SERVICE_DATA_128 and value.startswith(_SERVICE_UUID_LE):
            if hint is not None:
                return None
            hint = decode_endpoint_hint(value[len(_SERVICE_UUID_LE):])
            if hint is None:
                return None
        offset = end
    return hint


def _load_bluez():
    try:
        import dbus
        import dbus.service
        from dbus.mainloop.glib import DBusGMainLoop
        from gi.repository import GLib
    except ImportError as error:
        raise NearbyAdvertisementError('BLE advertising requires dbus-python and PyGObject') from error
    return dbus, DBusGMainLoop, GLib


def _run_advertisement(dbus, glib, bus, adapter, payload, seconds):
    owner = bus.get_name_owner(_BLUEZ)
    adapter_object = bus.get_object(owner, '/org/bluez/' + adapter, introspect=False)
    properties = dbus.Interface(adapter_object, _PROPERTIES)
    if not properties.Get(_ADAPTER, 'Powered', timeout=_DBUS_TIMEOUT):
        raise NearbyAdvertisementError(f'Bluetooth adapter {adapter} is powered off')
    capacity = properties.GetAll(_MANAGER, timeout=_DBUS_TIMEOUT)
    # BlueZ reports remaining slots in SupportedInstances.
    if capacity.get('SupportedInstances') == 0:
        raise NearbyAdvertisementError(f'Bluetooth adapter {adapter} has no free LE advertising instances')
    manager = dbus.Interface(adapter_object, _MANAGER)
    loop = glib.MainLoop()
    path = dbus.ObjectPath(f'{_ADVERTISEMENT_PATH}/a{uuid4().hex}')
    registered = False
    released = False
    deadline = None
    registration_error = None

    def on_deadline():
        nonlocal deadline
        deadline = None
        loop.quit()
        return False

    def on_registered():
        nonlocal registered, deadline
        registered = True
        deadline = glib.timeout_add(seconds * 1000, on_deadline)

    def on_error(error):
        nonlocal registration_error
        registration_error = error
        loop.quit()

    class Advertisement(dbus.service.Object):
        @dbus.service.method(_PROPERTIES, in_signature='s', out_signature='a{sv}', sender_keyword='sender')
        def GetAll(self, interface, sender=None):
            if sender != owner:
                raise dbus.exceptions.DBusException(name='org.freedesktop.DBus.Error.AccessDenied')
            if interface != _ADVERTISEMENT:
                raise dbus.exceptions.DBusException(name='org.freedesktop.DBus.Error.UnknownInterface')
            return dbus.Dictionary({
                'Type': dbus.String('broadcast'),
                'ServiceData': dbus.Dictionary({SERVICE_UUID: dbus.ByteArray(payload)}, signature='sv'),
                'Timeout': dbus.UInt16(seconds),
            }, signature='sv')

        @dbus.service.method(_ADVERTISEMENT, in_signature='', out_signature='', sender_keyword='sender')
        def Release(self, sender=None):
            nonlocal released
            if sender != owner:
                raise dbus.exceptions.DBusException(name='org.freedesktop.DBus.Error.AccessDenied')
            released = True
            loop.quit()

    # dbus-python keeps the exported object alive on this private connection.
    Advertisement(bus, path)
    try:
        # BlueZ reads our object during RegisterAdvertisement, so dispatch bus
        # messages while waiting for the asynchronous acknowledgement.
        manager.RegisterAdvertisement(path, dbus.Dictionary({}, signature='sv'),
                                      reply_handler=on_registered, error_handler=on_error, timeout=_DBUS_TIMEOUT)
        loop.run()
        if registration_error is not None:
            raise registration_error
        if not registered:
            raise NearbyAdvertisementError('BlueZ released the advertisement before registration completed')
    finally:
        if deadline is not None:
            glib.source_remove(deadline)
        if registered and not released:
            try:
                manager.UnregisterAdvertisement(path, timeout=_DBUS_TIMEOUT)
            except dbus.exceptions.DBusException as error:
                if error.get_dbus_name() != _BLUEZ + '.Error.DoesNotExist':
                    raise


def advertise_endpoint(adapter: str, address: str, port: int, seconds: int = 30) -> None:
    """Broadcast one bounded hint on an explicitly selected Linux adapter."""
    if not isinstance(adapter, str) or re.fullmatch(r'hci[0-9]+', adapter) is None:
        raise ValueError('adapter must be an explicit BlueZ adapter name such as hci0')
    if type(seconds) is not int or not 1 <= seconds <= 65535:
        raise ValueError('seconds must be between 1 and 65535')
    payload = encode_endpoint_hint(address, port)
    dbus, dbus_mainloop, glib = _load_bluez()
    try:
        bus = dbus.SystemBus(private=True, mainloop=dbus_mainloop())
        try:
            _run_advertisement(dbus, glib, bus, adapter, payload, seconds)
        finally:
            # Also covers interrupted or unacknowledged registration. BlueZ
            # drops only this unique connection's advertisement on disconnect.
            bus.close()
    except dbus.exceptions.DBusException as error:
        raise NearbyAdvertisementError(f'BlueZ advertising on {adapter} failed: {error}') from error


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--adapter', required=True, help='BlueZ adapter name, e.g. hci0')
    parser.add_argument('--address', required=True, help='RFC1918 address of the AMITA LAN listener')
    parser.add_argument('--port', required=True, type=int, help='TCP port of the AMITA LAN listener')
    parser.add_argument('--seconds', type=int, default=30, help='broadcast lifetime in seconds (default: 30)')
    args = parser.parse_args(argv)
    try:
        advertise_endpoint(args.adapter, args.address, args.port, args.seconds)
    except ValueError as error:
        parser.error(str(error))
    except NearbyAdvertisementError as error:
        parser.exit(1, f'{error}\n')
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
