"""Owner-installed, bounded file reads for a lightweight node, without a Worker.

The caller names an exact prepublished manifest, never a path. Only the local
receiver owns the operation journal. The source has no append, list, execute,
or grant API. It independently rechecks its own export on every read.
"""
import base64
from functools import lru_cache
import hashlib
import os
import re
from uuid import uuid4

from .device_query import OPERATION_ID
from .enrollment_bootstrap import _private_json
from .networking import canonical, digest, identifier
from .provider_runtime import _fingerprint
from .rescue_local import _private_path

LIMIT = 24 * 1024 * 1024
CHUNK = 64 * 1024
PATH = '/v1/mesh/rescue-file'
FORMAT = 'mesh-rescue-file/1'
_IDS = ('mesh_id', 'authority_id', 'node_id', 'device_id', 'verification_id')
_FIELDS = set(_IDS) | {'generation', 'file_id', 'size', 'sha256'}


def manifest(value):
    if (not isinstance(value, dict) or set(value) != _FIELDS
            or type(value['generation']) is not int or not 1 <= value['generation'] < 2**53
            or not isinstance(value['file_id'], str)
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', value['file_id'])
            or type(value['size']) is not int or not 0 <= value['size'] <= LIMIT
            or not isinstance(value['sha256'], str) or not re.fullmatch('[0-9a-f]{64}', value['sha256'])
            or any(not identifier(value[k]).strip() or not value[k].isprintable() for k in _IDS)):
        raise ValueError('invalid_rescue_file_manifest')
    return dict(value)


def _request(body):
    fields = {'format', 'manifest', 'operation_id', 'nonce', 'offset', 'count'}
    if (not isinstance(body, dict) or set(body) != fields or body['format'] != FORMAT
            or any(not isinstance(body[k], str) or not OPERATION_ID.fullmatch(body[k])
                   for k in ('operation_id', 'nonce'))):
        raise ValueError('invalid_rescue_file_request')
    spec = manifest(body['manifest'])
    start, count = body['offset'], body['count']
    # A zero-length read at origin verifies the source without sending file bytes.
    if (type(start) is not int or type(count) is not int or start < 0 or not 0 <= count <= CHUNK
            or (not count and start) or start + count > spec['size']):
        raise ValueError('invalid_rescue_file_range')
    return spec


def _export(network, peer, spec):
    if (peer.get('role') != 'agent_peer' or peer.get('node') != spec['authority_id']
            or network.node_id != spec['node_id'] or not isinstance(peer.get('capabilities'), list)
            or 'file.read' not in peer['capabilities'] or not peer.get('rescue_file_exports')):
        raise PermissionError('rescue_file_peer_required')
    exports = _private_json(_private_path(peer['rescue_file_exports']))
    entry = exports.get(spec['file_id']) if isinstance(exports, dict) else None
    if (not isinstance(entry, dict) or set(entry) != {'manifest', 'path', 'expires_at'}
            or canonical(entry['manifest']) != canonical(spec)
            or type(entry['expires_at']) not in (int, float)
            or not network.store.clock() < entry['expires_at'] < 2**53):
        raise PermissionError('rescue_file_not_exported')
    return _private_path(entry['path'])


def _open(path):
    return os.fdopen(os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb')


@lru_cache(maxsize=32)
def _verified_hash(path, version):
    # Cache a digest, never the bytes. inode, ctime, mtime, size and ownership
    # are part of the key. An open descriptor is checked again on both sides.
    result = hashlib.sha256()
    with _open(path) as stream:
        if _fingerprint(os.fstat(stream.fileno())) != version:
            raise PermissionError('rescue_file_changed')
        for block in iter(lambda: stream.read(CHUNK), b''):
            result.update(block)
            if stream.tell() > LIMIT:
                raise PermissionError('rescue_file_changed')
        if _fingerprint(os.fstat(stream.fileno())) != version:
            raise PermissionError('rescue_file_changed')
    return result.hexdigest()


def file_read_rpc(network, body, peer):
    spec = _request(body)
    try:
        path = _export(network, peer, spec)
        version = _fingerprint(path.lstat())
        with _open(path) as stream:
            info = os.fstat(stream.fileno())
            if (info.st_size != spec['size'] or _fingerprint(info) != version
                    or _verified_hash(path, version) != spec['sha256']):
                raise PermissionError('rescue_file_changed')
            stream.seek(body['offset'])
            data = stream.read(body['count'])
            if (len(data) != body['count'] or _export(network, peer, spec) != path
                    or _fingerprint(os.fstat(stream.fileno())) != version
                    or _fingerprint(path.lstat()) != version):
                raise PermissionError('rescue_file_changed')
    except (OSError, TypeError, ValueError):
        raise PermissionError('rescue_file_not_exported') from None
    return dict(format=FORMAT, request_sha256=digest(body),
                data=base64.b64encode(data).decode('ascii'))


def _control(path, spec):
    config = _private_json(_private_path(path))
    if (not isinstance(config, dict) or config.get('mesh_id') != spec['mesh_id']
            or config.get('node_id') != spec['authority_id']
            or config.get('target_node_id') != spec['node_id']
            or not isinstance(config.get('control_url'), str)):
        raise PermissionError('rescue_file_control_binding_required')
    token = _private_path(config['token_file'])
    return config, digest([str(path), config, _fingerprint(token.lstat())])


class ControlSource:
    """Shared source interface for the receiver. guard() checks the live grant."""
    def __init__(self, control, spec, operation_id, guard):
        from .rescue_operations import RescueOperations
        self.path, self.spec = control, manifest(spec)
        self.operation_id, self.guard = operation_id, guard
        _, self.stamp = _control(control, self.spec)
        self.endpoint = RescueOperations._destination({'control': control})

    def read(self, offset, count):
        from .worker import Client
        request = dict(format=FORMAT, manifest=self.spec, operation_id=self.operation_id,
                       nonce=uuid4().hex, offset=offset, count=count)
        _request(request)
        config, stamp = _control(self.path, self.spec)
        if stamp != self.stamp:
            raise PermissionError('rescue_file_control_changed')
        client = Client(config)
        if _control(self.path, self.spec)[1] != self.stamp:
            raise PermissionError('rescue_file_control_changed')
        self.guard()
        reply = client.request(PATH, request, timeout=10)
        self.guard()
        if (_control(self.path, self.spec)[1] != self.stamp or not isinstance(reply, dict)
                or set(reply) != {'format', 'request_sha256', 'data'}
                or reply['format'] != FORMAT or reply['request_sha256'] != digest(request)
                or not isinstance(reply['data'], str) or len(reply['data']) != ((count + 2) // 3) * 4):
            raise ValueError('invalid_rescue_file_receipt')
        data = base64.b64decode(reply['data'], validate=True)
        if len(data) != count:
            raise ValueError('invalid_rescue_file_chunk')
        return data

    def close(self):
        pass  # The original Client closes each bounded HTTP exchange.
