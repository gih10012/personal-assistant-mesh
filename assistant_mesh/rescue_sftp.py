"""Bounded read-only SFTP v3 source over one locally pinned OpenSSH subsystem."""
import os
import selectors
import stat
import struct
import subprocess
import time

from .device_query import OPERATION_ID
from .networking import digest
from .rescue_file_rpc import CHUNK, manifest
from .rescue_ssh import pinned_ssh


_INIT, _VERSION, _OPEN, _READ, _LSTAT, _FSTAT = 1, 2, 3, 5, 7, 8
_STATUS, _HANDLE, _DATA, _ATTRS = 101, 102, 103, 105
_TIMEOUT = 12
_READ_BYTES = 32768


def _string(data):
    return struct.pack('>I', len(data)) + data


def _packet(stream, size, deadline, outgoing=None):
    """Transfer exactly one bounded frame or fail the connection."""
    incoming = bytearray()
    fd = stream.fileno()
    with selectors.DefaultSelector() as events:
        events.register(fd, selectors.EVENT_READ if outgoing is None else selectors.EVENT_WRITE)
        while size:
            left = deadline - time.monotonic()
            if left <= 0 or not events.select(left):
                raise TimeoutError('rescue_sftp_timeout')
            if outgoing is None:
                block = os.read(fd, size)
                if not block:
                    raise ConnectionError('rescue_sftp_closed')
                incoming.extend(block)
                size -= len(block)
            else:
                size -= os.write(fd, outgoing[-size:])
    return bytes(incoming)


class SFTPSource:
    """One exact installed file. Constructing a source never opens a connection."""
    def __init__(self, route, spec, operation_id, guard):
        if (not isinstance(route, dict) or set(route) != {'ssh_config', 'ssh_alias', 'path'}
                or not isinstance(route['path'], str) or not route['path'].startswith('/')
                or not route['path'].isprintable() or len(route['path'].encode()) > 1024
                or len(route['path'].split('/')) > 33
                or any(part in ('', '.', '..') for part in route['path'].split('/')[1:])):
            raise ValueError('invalid_rescue_sftp_source')
        self.spec = manifest(spec)
        self.config, self.alias, self.path = route['ssh_config'], route['ssh_alias'], route['path'].encode()
        self.operation_id, self.guard = operation_id, guard
        transport = pinned_ssh(self.config, self.alias)
        self.pin, self.endpoint = transport['stamp'], transport['endpoint']
        self.stamp = digest([self.pin, self.alias, route['path']])
        self._child, self._sequence = None, 0

    def _authorize(self):
        self.guard()
        current = pinned_ssh(self.config, self.alias)
        if current['stamp'] != self.pin:
            raise PermissionError('rescue_sftp_binding_changed')
        return current

    def _rpc(self, code, body, expected):
        self.guard()
        # INIT/VERSION use the version number in place of the request ID.
        if code != _INIT:
            self._sequence += 1
        key = 3 if code == _INIT else self._sequence
        frame = _string(struct.pack('>BI', code, key) + body)
        _packet(self._child.stdin, len(frame), self._deadline, frame)
        length, = struct.unpack('>I', _packet(self._child.stdout, 4, self._deadline))
        if not 5 <= length <= _READ_BYTES + 1024:
            raise ValueError('rescue_sftp_invalid_frame')
        packet = _packet(self._child.stdout, length, self._deadline)
        kind, request = struct.unpack('>BI', packet[:5])
        if request != key:
            raise ValueError('rescue_sftp_unmatched_reply')
        if kind == _STATUS:
            if len(packet) >= 9 and struct.unpack('>I', packet[5:9])[0] in (6, 7):
                raise ConnectionError('rescue_sftp_unavailable')
            raise PermissionError('rescue_sftp_request_denied')
        if kind != expected:
            raise ValueError('rescue_sftp_invalid_reply')
        if kind in (_HANDLE, _DATA):
            if len(packet) < 10 or struct.unpack('>I', packet[5:9])[0] != len(packet) - 9:
                raise ValueError('rescue_sftp_invalid_string')
            return packet[9:]
        return packet[5:]

    def _attributes(self, path=None, directory=False):
        payload = (self._rpc(_FSTAT, _string(self._handle), _ATTRS) if path is None else
                   self._rpc(_LSTAT, _string(path), _ATTRS))
        # Require OpenSSH v3 SIZE, UIDGID, PERMISSIONS and ACMODTIME.
        if len(payload) != 32:
            raise ValueError('rescue_sftp_invalid_attributes')
        flags, size, uid, gid, mode, _, mtime = struct.unpack('>IQIIIII', payload)
        if (flags != 15 or (directory and not stat.S_ISDIR(mode))
                or (not directory and (not stat.S_ISREG(mode) or size != self.spec['size']))):
            raise PermissionError('rescue_sftp_source_changed')
        return size, uid, gid, mode, mtime

    def _inspect_path(self):
        # Check all visible ancestors before OPEN and when validating the final
        # block. v3 has no atomic NOFOLLOW. The owner must protect the directory.
        parts = self.path.split(b'/')
        for depth in range(2, len(parts)):
            self._attributes(b'/'.join(parts[:depth]), directory=True)
        return self._attributes(self.path)

    def _connect(self, transport):
        command = transport['argv'] + ['-s', '--', self.alias, 'sftp']
        env = {key: os.environ[key] for key in ('PATH', 'SSH_AUTH_SOCK') if key in os.environ}
        self._child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, env=env, shell=False, bufsize=0)
        for pipe in (self._child.stdin, self._child.stdout):
            os.set_blocking(pipe.fileno(), False)
        self._rpc(_INIT, b'', _VERSION)
        self._version = self._inspect_path()
        # SSH_FXF_READ only, no supplied attributes, no create/write modes.
        self._handle = self._rpc(_OPEN, _string(self.path) + struct.pack('>II', 1, 0), _HANDLE)
        if len(self._handle) > 256:
            raise ValueError('rescue_sftp_invalid_handle')
        if self._inspect_path() != self._version:
            raise PermissionError('rescue_sftp_source_changed')

    def read(self, offset, count):
        if (not isinstance(self.operation_id, str) or not OPERATION_ID.fullmatch(self.operation_id)
                or type(offset) is not int or type(count) is not int or offset < 0
                or not 0 <= count <= CHUNK or (not count and offset)
                or offset + count > self.spec['size']):
            raise ValueError('invalid_rescue_sftp_range')
        self._deadline = time.monotonic() + _TIMEOUT
        try:
            transport = self._authorize()
            if self._child is None:
                self._connect(transport)
            if self._attributes() != self._version:
                raise PermissionError('rescue_sftp_source_changed')
            data = bytearray()
            while len(data) < count:
                size = min(count - len(data), _READ_BYTES)
                body = _string(self._handle) + struct.pack('>QI', offset + len(data), size)
                block = self._rpc(_READ, body, _DATA)
                if len(block) != size:
                    raise ValueError('rescue_sftp_short_read')
                data.extend(block)
            final = offset + count == self.spec['size']
            current = self._inspect_path() if final else self._attributes(self.path)
            if current != self._version or self._attributes() != self._version:
                raise PermissionError('rescue_sftp_source_changed')
            self._authorize()
            return bytes(data)
        except BaseException:
            self.close()
            raise

    def close(self):
        # EOF relinquishes this read-only session and handle, even after the
        # grant expired. Do not send a new request while cleaning up.
        child, self._child = self._child, None
        if child is not None:
            with child:
                child.stdin.close()
                child.stdout.close()
                try:
                    child.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    child.kill()
