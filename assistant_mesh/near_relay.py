"""Fixed, per-source TLS forwarding for enrolled AMITA nodes.

The next endpoint is installed locally. The initiator negotiates fresh mTLS
inside the outer session, including the final destination's certificate pin.
No data handling, route advertisement, grant or task settlement by the relay.
"""
import asyncio
import socket

from .config import private_json
from .near_link import (MAX_FRAME_BYTES, SESSION_SECONDS, NearLinkError, _endpoint,
                        _envelope, _peer_fingerprint, _read_frame, _write_frame,
                        _REQUEST_ID)

MAX_RELAYS = 3
# Per direction per connection, including the nested handshakes.
RELAY_BYTES = 8 * MAX_FRAME_BYTES


def load_forwards(identity, path):
    rules = private_json(path)
    if not isinstance(rules, dict) or not rules:
        raise NearLinkError('invalid_forward_rules')
    forwards = {}
    for source, targets in rules.items():
        if (source not in identity.peers or not isinstance(targets, dict)
                or not targets or len(targets) > len(identity.peers)):
            raise NearLinkError('invalid_forward_source')
        for target, host in targets.items():
            if (target not in identity.peers or target == source or not isinstance(host, dict)
                    or set(host) - {'public'} != {'address', 'port'}
                    or not isinstance(host['address'], str) or type(host.get('public', False)) is not bool):
                raise NearLinkError('invalid_forward_target')
            forwards[source, target] = _endpoint(host['address'], host['port'], public=host.get('public', False))
    return forwards


async def _copy(reader, writer):
    remaining = RELAY_BYTES
    while remaining:
        chunk = await reader.read(min(16384, remaining))
        if not chunk:
            return
        remaining -= len(chunk)
        writer.write(chunk)
        await writer.drain()
    raise NearLinkError('relay_session_too_large')


async def forward(identity, source, request, reader, writer, forwards):
    key = request.get('request_id')
    target = request.get('next_node')
    reply = _envelope(identity, source, key)
    expected = dict(reply, source_node_id=source, target_node_id=identity.node_id,
                    kind='forward', next_node=target)
    if (not isinstance(key, str) or not _REQUEST_ID.fullmatch(key) or request != expected
            or not isinstance(target, str) or (source, target) not in forwards):
        raise NearLinkError('relay_not_authorized')
    family, endpoint = forwards[source, target]
    with socket.socket(family, socket.SOCK_STREAM) as connection:
        connection.setblocking(False)
        await asyncio.get_running_loop().sock_connect(connection, endpoint)
        downstream, upstream = await asyncio.open_connection(sock=connection, limit=MAX_FRAME_BYTES)
        tasks = []
        try:
            await _write_frame(writer, dict(reply, status='connected', next_node=target))
            tasks = [asyncio.create_task(_copy(reader, upstream)),
                     asyncio.create_task(_copy(downstream, writer))]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            upstream.close()


async def connect_chain(identity, reader, writer, context, chain, request_id):
    """Use TLS-in-TLS, supported by asyncio StreamWriter from Python 3.11."""
    if not hasattr(writer, 'start_tls'):
        raise NearLinkError('relay_requires_python_311')
    for relay, target in zip(chain, chain[1:]):
        request = _envelope(identity, relay, request_id)
        await _write_frame(writer, dict(request, kind='forward', next_node=target))
        expected = dict(request, source_node_id=relay, target_node_id=identity.node_id,
                        status='connected', next_node=target)
        if await _read_frame(reader) != expected:
            raise NearLinkError('relay_receipt_mismatch')
        await writer.start_tls(context, server_hostname='', ssl_handshake_timeout=SESSION_SECONDS)
        if _peer_fingerprint(writer) != identity.peers[target]:
            raise NearLinkError('target_certificate_mismatch')
