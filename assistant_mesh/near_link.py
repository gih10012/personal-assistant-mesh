"""Opt-in AMITA data exchange over authenticated local Wi-Fi or Ethernet."""

import argparse
import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import os
import re
import signal
import socket
import ssl
import stat
import struct
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from .config import private_json
from .device_query import QUERIES
from .networking import canonical, identifier


PROTOCOL = 'amita-near/1'
DEFAULT_PORT = 39471
MAX_DATA_BYTES = 16 * 1024
MAX_FRAME_BYTES = 32 * 1024
MAX_CONNECTIONS = 16
SESSION_SECONDS = 5

_LOCAL_NETWORKS = tuple(map(ipaddress.ip_network, (
    '127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '169.254.0.0/16',
    '::1/128', 'fc00::/7', 'fe80::/10',
)))
_SHA256 = re.compile(r'[0-9a-f]{64}')
_REQUEST_ID = re.compile(r'[0-9a-f]{32}')
_HEADER = struct.Struct('!I')
_LOG = logging.getLogger(__name__)


class NearLinkError(ValueError):
    pass


@dataclass(frozen=True)
class ReceivedData:
    mesh_id: str
    source_node_id: str
    request_id: str
    payload: bytes


def _fingerprint(certificate):
    pem = certificate.read_text(encoding='ascii')
    end = '-----END CERTIFICATE-----'
    leaf, separator, _ = pem.partition(end)
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(leaf + separator)).hexdigest()


def _config_file(config_path, value):
    if not isinstance(value, str) or not value:
        raise NearLinkError('invalid_certificate_path')
    return config_path.parent / Path(value).expanduser()


@dataclass(frozen=True)
class NearIdentity:
    mesh_id: str
    node_id: str
    certificate: Path
    private_key: Path
    ca_certificate: Path
    peers: Mapping[str, str]
    allow_no_alpn: bool = False

    @classmethod
    def load(cls, path):
        path = Path(path).expanduser()
        config = private_json(path)
        if not isinstance(config, dict) or set(config) - {'allow_no_alpn'} != {
            'mesh_id', 'node_id', 'certificate', 'private_key', 'ca_certificate', 'peers',
        }:
            raise NearLinkError('invalid_near_link_config')
        allow_no_alpn = config.get('allow_no_alpn', False)
        if type(allow_no_alpn) is not bool:
            raise NearLinkError('invalid_allow_no_alpn')
        mesh_id, node_id = identifier(config['mesh_id']), identifier(config['node_id'])
        certificate = _config_file(path, config['certificate'])
        private_key = _config_file(path, config['private_key'])
        ca_certificate = _config_file(path, config['ca_certificate'])
        key_stat = private_key.lstat()
        if (not stat.S_ISREG(key_stat.st_mode) or key_stat.st_uid != os.getuid()
                or key_stat.st_mode & 0o077 or key_stat.st_nlink != 1):
            raise NearLinkError('private_key_requires_regular_0600_file')

        peers = config['peers']
        if not isinstance(peers, dict) or not 1 <= len(peers) <= 128 or node_id in peers:
            raise NearLinkError('invalid_peer_registry')
        fingerprints = {_fingerprint(certificate)}
        for peer_id, fingerprint in peers.items():
            identifier(peer_id)
            if (not isinstance(fingerprint, str) or not _SHA256.fullmatch(fingerprint)
                    or fingerprint in fingerprints):
                raise NearLinkError('invalid_or_duplicate_peer_fingerprint')
            fingerprints.add(fingerprint)
        return cls(mesh_id, node_id, certificate, private_key, ca_certificate,
                   MappingProxyType(peers), allow_no_alpn)

    def tls_context(self, *, server):
        mode = ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT
        context = ssl.SSLContext(mode)
        context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_3
        # The exact certificate pin authenticates the node independently of DHCP.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(cafile=str(self.ca_certificate))
        context.load_cert_chain(str(self.certificate), str(self.private_key), password='')
        context.set_alpn_protocols([PROTOCOL])
        if server:
            context.num_tickets = 0
        return context


def _local_ip(address, *, public=False):
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        raise NearLinkError('numeric_local_ip_required') from None
    if public and ip.is_global and not ip.is_multicast and not ip.is_reserved:
        return ip
    if not any(ip in network for network in _LOCAL_NETWORKS):
        raise NearLinkError('numeric_local_ip_required')
    return ip


def _endpoint(address, port, *, listening=False, public=False):
    host, scoped, zone = address.partition('%')
    ip = _local_ip(host, public=public)
    if type(port) is not int or not (0 if listening else 1) <= port <= 65535:
        raise NearLinkError('invalid_near_link_port')
    if ip.version == 4:
        if scoped:
            raise NearLinkError('invalid_ipv6_scope')
        return socket.AF_INET, (str(ip), port)
    scope_id = 0
    if scoped and zone:
        scope_id = int(zone) if zone.isascii() and zone.isdecimal() else socket.if_nametoindex(zone)
    if (scoped and not 0 < scope_id <= 0xffffffff) or (ip.is_link_local and not scope_id):
        raise NearLinkError('invalid_ipv6_scope')
    return socket.AF_INET6, (str(ip), port, 0, scope_id)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise NearLinkError('duplicate_frame_field')
        result[key] = value
    return result


async def _read_frame(reader):
    size, = _HEADER.unpack(await reader.readexactly(_HEADER.size))
    if not 1 <= size <= MAX_FRAME_BYTES:
        raise NearLinkError('invalid_frame_size')
    raw = await reader.readexactly(size)
    try:
        frame = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise NearLinkError('invalid_frame_json') from None
    if not isinstance(frame, dict):
        raise NearLinkError('invalid_frame_shape')
    return frame


async def _write_frame(writer, frame):
    raw = canonical(frame).encode('utf-8')
    if not 1 <= len(raw) <= MAX_FRAME_BYTES:
        raise NearLinkError('invalid_frame_size')
    writer.write(_HEADER.pack(len(raw)) + raw)
    await writer.drain()


def _peer_fingerprint(writer, *, allow_no_alpn=False):
    tls = writer.get_extra_info('ssl_object')
    alpn = tls.selected_alpn_protocol()
    if alpn != PROTOCOL and not (alpn is None and allow_no_alpn):
        raise NearLinkError('near_link_alpn_required')
    certificate = tls.getpeercert(binary_form=True)
    if not certificate:
        raise NearLinkError('peer_certificate_required')
    return hashlib.sha256(certificate).hexdigest()


def _envelope(identity, peer_id, request_id):
    return {
        'protocol': PROTOCOL,
        'mesh_id': identity.mesh_id,
        'source_node_id': identity.node_id,
        'target_node_id': peer_id,
        'request_id': request_id,
    }


def _decode_data(payload):
    if not isinstance(payload, str):
        raise NearLinkError('invalid_data')
    try:
        raw = base64.b64decode(payload, validate=True)
    except ValueError:
        raise NearLinkError('invalid_data') from None
    if len(raw) > MAX_DATA_BYTES:
        raise NearLinkError('data_too_large')
    return raw


async def _response(identity, peer_id, request, consume, query_device):
    request_id = request.get('request_id')
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        raise NearLinkError('invalid_request_id')

    reply = _envelope(identity, peer_id, request_id)
    expected = dict(reply, source_node_id=peer_id, target_node_id=identity.node_id)
    kind = request.get('kind')
    fields = set(expected) | {'kind'}
    if kind == 'data':
        fields.add('payload')
    elif kind == 'device_query':
        fields.update(('query', 'status_only'))
    if set(request) != fields or any(request[key] != value for key, value in expected.items()):
        raise NearLinkError('request_identity_or_shape_mismatch')
    if kind == 'ping':
        return dict(reply, status='pong')
    if kind == 'device_query':
        name, status_only = request['query'], request['status_only']
        if not isinstance(name, str) or name not in QUERIES or type(status_only) is not bool:
            raise NearLinkError('invalid_device_query')
        result = await query_device(peer_id, request_id, name, status_only) if query_device else None
        return (dict(reply, status='device_query', result=result) if result is not None
                else dict(reply, status='unhandled'))
    if kind != 'data':
        raise NearLinkError('unknown_request_kind')
    payload = _decode_data(request['payload'])
    if consume is None:
        return dict(reply, status='unhandled')
    try:
        handled = await consume(ReceivedData(identity.mesh_id, peer_id, request_id, payload))
    except Exception:
        _LOG.error('Near Link data consumer failed before issuing a receipt')
        raise NearLinkError('consumer_failed') from None
    return dict(reply, status='handled' if handled is True else 'unhandled')


async def _serve_connection(connection, identity, context, peer_by_pin, consume, query_device, forwards):
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=MAX_FRAME_BYTES)
    protocol = asyncio.StreamReaderProtocol(reader)
    transport = None
    try:
        transport, _ = await loop.connect_accepted_socket(
            lambda: protocol, connection, ssl=context, ssl_handshake_timeout=SESSION_SECONDS,
        )
        writer = asyncio.StreamWriter(transport, protocol, reader, loop)
        peer_id = peer_by_pin.get(_peer_fingerprint(writer, allow_no_alpn=identity.allow_no_alpn))
        if peer_id is None:
            raise NearLinkError('unknown_peer_certificate')
        request = await _read_frame(reader)
        if request.get('kind') == 'forward' and forwards:
            from .near_relay import forward
            await forward(identity, peer_id, request, reader, writer, forwards)
            return
        await _write_frame(writer, await _response(identity, peer_id, request, consume, query_device))
        writer.close()
        await writer.wait_closed()
    finally:
        if transport is not None:
            transport.abort()


async def serve(identity, address, port=DEFAULT_PORT, *, consume=None, query_device=None,
                on_listening=None, forwards=None, public=False):
    """Listen until cancelled. The optional async consumer returns True after accepting data."""
    if public and identity.allow_no_alpn:
        raise NearLinkError('public_listener_requires_alpn')
    context = identity.tls_context(server=True)
    peer_by_pin = {pin: peer for peer, pin in identity.peers.items()}
    family, endpoint = _endpoint(address, port, listening=True, public=public)
    loop = asyncio.get_running_loop()
    active = set()

    async def handle(connection):
        try:
            await asyncio.wait_for(
                _serve_connection(connection, identity, context, peer_by_pin, consume, query_device, forwards),
                timeout=SESSION_SECONDS,
            )
        except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.TimeoutError):
            pass

    def finished(task, connection):
        active.discard(task)
        connection.close()

    with socket.socket(family, socket.SOCK_STREAM) as listener:
        if family == socket.AF_INET6:
            listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        listener.setblocking(False)
        listener.bind(endpoint)
        listener.listen(MAX_CONNECTIONS)
        try:
            if on_listening is not None:
                on_listening(listener.getsockname())
            while True:
                connection, source = await loop.sock_accept(listener)
                try:
                    _local_ip(source[0], public=public)
                except NearLinkError:
                    connection.close()
                    continue
                if len(active) >= MAX_CONNECTIONS:
                    connection.close()
                    continue
                task = loop.create_task(handle(connection))
                task.add_done_callback(lambda done, conn=connection: finished(done, conn))
                active.add(task)
        finally:
            listener.close()
            for task in active:
                task.cancel()
            await asyncio.gather(*active, return_exceptions=True)


async def exchange(identity, address, peer_id, *, port=DEFAULT_PORT, payload=None, request_id=None,
                   device_query=None, status_only=False, via=(), public=False):
    """Ping, send bytes, or query a registered peer and verify its receipt."""
    if peer_id not in identity.peers:
        raise NearLinkError('unregistered_target_node_id')
    if via:
        from .near_relay import MAX_RELAYS
        if (not isinstance(via, (list, tuple)) or len(via) > MAX_RELAYS
                or any(not isinstance(node, str) or node not in identity.peers for node in via)
                or len(set(via)) != len(via) or peer_id in via):
            raise NearLinkError('invalid_relay_chain')
    first = via[0] if via else peer_id
    if request_id is None:
        request_id = uuid.uuid4().hex
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        raise NearLinkError('invalid_request_id')
    request = _envelope(identity, peer_id, request_id)
    if device_query is not None:
        if payload is not None or not isinstance(device_query, str) or device_query not in QUERIES or type(status_only) is not bool:
            raise NearLinkError('invalid_device_query')
        request.update(kind='device_query', query=device_query, status_only=status_only)
        statuses = ('device_query', 'unhandled')
    elif payload is None:
        request['kind'] = 'ping'
        statuses = ('pong',)
    else:
        if not isinstance(payload, bytes) or len(payload) > MAX_DATA_BYTES:
            raise NearLinkError('invalid_or_oversized_data')
        request.update(kind='data', payload=base64.b64encode(payload).decode('ascii'))
        statuses = ('handled', 'unhandled')
    expected = dict(_envelope(identity, peer_id, request_id),
                    source_node_id=peer_id, target_node_id=identity.node_id)
    family, endpoint = _endpoint(address, port, public=public)
    context = identity.tls_context(server=False)
    loop = asyncio.get_running_loop()

    async def connect():
        with socket.socket(family, socket.SOCK_STREAM) as connection:
            connection.setblocking(False)
            await loop.sock_connect(connection, endpoint)
            reader, writer = await asyncio.open_connection(
                sock=connection, ssl=context, server_hostname='', limit=MAX_FRAME_BYTES,
                ssl_handshake_timeout=SESSION_SECONDS,
            )
            try:
                if _peer_fingerprint(writer) != identity.peers[first]:
                    raise NearLinkError('target_certificate_mismatch')
                if via:
                    from .near_relay import connect_chain
                    await connect_chain(identity, reader, writer, context, [*via, peer_id], request_id)
                await _write_frame(writer, request)
                receipt = await _read_frame(reader)
                fields = set(expected) | {'status'}
                if receipt.get('status') == 'device_query':
                    fields.add('result')
                if (receipt.get('status') not in statuses
                        or set(receipt) != fields
                        or any(receipt[key] != value for key, value in expected.items())):
                    raise NearLinkError('receipt_identity_or_shape_mismatch')
                return receipt
            finally:
                writer.transport.abort()

    return await asyncio.wait_for(connect(), timeout=SESSION_SECONDS)


def _receive_once(output):
    output = Path(output).expanduser()

    async def save(message):
        try:
            with tempfile.NamedTemporaryFile(dir=output.parent) as temporary:
                temporary.write(message.payload)
                temporary.flush()
                os.link(temporary.name, output)
        except FileExistsError:
            return False
        return True

    return save


async def _serve_cli(identity, args):
    def ready(endpoint):
        print(json.dumps({'status': 'listening', 'address': args.bind, 'port': endpoint[1]}),
              flush=True)

    consumer = _receive_once(args.receive_once) if args.receive_once else None
    query_device = None
    if args.device_query_peers:
        from .device_query import near_query_handler
        query_device = near_query_handler(identity, args.device_query_peers)
    forwards = None
    if args.forward_peers:
        from .near_relay import load_forwards
        forwards = load_forwards(identity, args.forward_peers)
    server = asyncio.create_task(serve(identity, args.bind, args.port, forwards=forwards, public=args.public,
                                       consume=consumer, query_device=query_device, on_listening=ready))
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, server.cancel)
    try:
        await server
    except asyncio.CancelledError:
        pass
    finally:
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(signum)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, help='Path to the private Near Link JSON')
    commands = parser.add_subparsers(dest='command', required=True)
    listen = commands.add_parser('serve', help='Start the foreground listener')
    listen.add_argument('--bind', required=True, help='Local or private numeric IP')
    listen.add_argument('--port', type=int, default=DEFAULT_PORT)
    listen.add_argument('--forward-peers', metavar='FILE',
                        help='Private map of authorized source/next-node pairs to fixed endpoints')
    listen.add_argument('--public', action='store_true', help='Explicitly allow global unicast IPs')
    listen.add_argument('--receive-once', metavar='FILE', help='Save one payload to a new file')
    listen.add_argument('--device-query-peers', metavar='FILE',
                        help='Private map of pinned source nodes to local device-query client configs')
    for name in ('ping', 'send'):
        command = commands.add_parser(name)
        command.add_argument('--address', required=True, help='Peer local or private numeric IP')
        command.add_argument('--public', action='store_true', help='Explicitly allow global unicast IPs')
        command.add_argument('--via', action='append', default=[], help='Pinned relay ID, in order')
        command.add_argument('--peer', required=True, help='Peer original AMITA node ID')
        command.add_argument('--port', type=int, default=DEFAULT_PORT)
        command.add_argument('--request-id', help='Optional 32 lowercase hexadecimal digits')
        if name == 'send':
            command.add_argument('--file', required=True, help='Payload of at most 16384 bytes')
    args = parser.parse_args(argv)
    try:
        identity = NearIdentity.load(args.config)
        if args.command == 'serve':
            asyncio.run(_serve_cli(identity, args))
            return 0
        payload = None
        if args.command == 'send':
            with Path(args.file).expanduser().open('rb') as stream:
                payload = stream.read(MAX_DATA_BYTES + 1)
        receipt = asyncio.run(exchange(identity, args.address, args.peer, port=args.port,
                                       payload=payload, request_id=args.request_id,
                                       via=args.via, public=args.public))
        print(json.dumps(receipt, ensure_ascii=True))
        return 2 if receipt['status'] == 'unhandled' else 0
    except ValueError as error:
        print(str(error), file=sys.stderr)
    except asyncio.IncompleteReadError:
        print('connection_closed_without_receipt', file=sys.stderr)
    except asyncio.TimeoutError:
        print('near_link_timeout', file=sys.stderr)
    except OSError as error:
        print(str(error), file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
