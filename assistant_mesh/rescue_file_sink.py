"""Crash-safe private receiver. A transfer cannot choose a destination name or directory."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import stat

from .store import Conflict


def private_directory(path):
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('rescue_private_inbox_required')
    for parent in (path,) + tuple(path.parents):
        meta = parent.lstat()
        if (not stat.S_ISDIR(meta.st_mode) or meta.st_uid not in (os.getuid(), 0)
                or (meta.st_mode & 0o022 and not meta.st_mode & stat.S_ISVTX)
                or (parent / '.git').exists()):
            raise ValueError('rescue_private_inbox_required')
    info = path.lstat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('rescue_private_inbox_required')
    return path


def _inode(info):
    return [info.st_dev, info.st_ino]


@contextmanager
def inbox(directory, spec, operation_id):
    import fcntl
    path = private_directory(directory)
    fd = os.open(str(path), os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        # An interrupted process drops this lock. No stale time-based writer
        # takeover can race another process in the middle of a read or rename.
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Conflict('rescue_inbox_busy') from None
        sink = _Sink(path, fd, spec, operation_id)
        try:
            yield sink
        finally:
            if sink.stream is not None:
                sink.stream.close()
    finally:
        os.close(fd)


class _Sink:
    def __init__(self, path, directory_fd, spec, op):
        self.path, self.fd, self.spec = path, directory_fd, spec
        self.name = op + '-' + spec['file_id']
        self.part = '.' + self.name + '.part'
        self.stream = None
        self.written = hashlib.sha256()
        self._directory()

    def _directory(self):
        if _inode(private_directory(self.path).lstat()) != _inode(os.fstat(self.fd)):
            raise Conflict('rescue_inbox_changed')

    def _stat(self, name):
        try:
            return os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return None

    def _check(self, name, inode, links=1):
        info = self._stat(name)
        if (info is None or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != links
                or _inode(info) != inode):
            raise Conflict('rescue_private_file_changed')
        return info

    def published(self):
        return self._stat(self.name) is not None

    def create(self):
        self._directory()
        if self._stat(self.name) is not None:
            raise Conflict('rescue_destination_exists')
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd = os.open(self.part, os.O_CREAT | os.O_EXCL | flags, 0o600, dir_fd=self.fd)
            inode = _inode(os.fstat(fd))
        except FileExistsError:
            # A crash before the initial SQLite commit can leave exactly this
            # empty reservation. No bytes are written until that commit returns.
            existing = self._stat(self.part)
            if existing is None or existing.st_size:
                raise Conflict('rescue_unowned_partial') from None
            inode = _inode(existing)
            self._check(self.part, inode)
            fd = os.open(self.part, flags, dir_fd=self.fd)
        self.stream = os.fdopen(fd, 'r+b')
        if _inode(os.fstat(fd)) != inode or self._check(self.part, inode).st_size:
            raise Conflict('rescue_unowned_partial')
        os.fsync(self.fd)
        return inode

    def restore(self, progress, *, published_only=False):
        """Recover only a matching durable prefix, including a post-link crash."""
        self._directory()
        inode, offset = progress['inode'], progress['offset']
        linked = self.published()
        if published_only and not linked:
            raise Conflict('rescue_published_file_missing')
        name = self.name if linked else self.part
        links = 2 if linked and self._stat(self.part) is not None else 1
        info = self._check(name, inode, links)
        if links == 2:
            self._check(self.part, inode, links)
        if (not 0 <= offset <= info.st_size <= self.spec['size']
                or (linked and offset != self.spec['size'])):
            raise Conflict('rescue_partial_size_changed')
        flags = (os.O_RDONLY if linked else os.O_RDWR) | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(name, flags, dir_fd=self.fd)
        self.stream = os.fdopen(fd, 'rb' if linked else 'r+b')
        if _inode(os.fstat(fd)) != inode:
            raise Conflict('rescue_partial_replaced')
        self.written.update(self.stream.read(offset))
        if self.written.hexdigest() != progress['prefix_sha256']:
            raise Conflict('rescue_partial_digest_changed')
        if not linked and info.st_size > offset:
            # Bytes flushed before the SQLite checkpoint were never committed.
            self.stream.truncate(offset)
            os.fsync(fd)
        return linked

    def append(self, block, progress):
        info = self._check(self.part, progress['inode'])
        if (self.stream.tell() != progress['offset'] or info.st_size != progress['offset']
                or not block or info.st_size + len(block) > self.spec['size']):
            raise Conflict('rescue_partial_size_changed')
        if self.stream.write(block) != len(block):
            raise OSError('rescue_short_write')
        self.stream.flush()
        os.fsync(self.stream.fileno())
        self.written.update(block)
        return self.written.hexdigest()

    def verify(self, progress):
        if (progress['offset'] != self.spec['size'] or self.written.hexdigest() != self.spec['sha256']):
            raise Conflict('rescue_file_digest_mismatch')
        self.stream.seek(0)
        if hashlib.sha256(self.stream.read(self.spec['size'] + 1)).hexdigest() != self.spec['sha256']:
            raise Conflict('rescue_file_digest_mismatch')
        return os.fstat(self.stream.fileno())

    def publish(self, verified, linked=False):
        # Call under the same short writer transaction as the last grant
        # check and receipt. Never overwrite or adopt an existing result.
        self._directory()
        inode = _inode(verified)
        links = 2 if linked and self._stat(self.part) is not None else 1
        info = self._check(self.name if linked else self.part, inode, links)
        if (info.st_size != self.spec['size'] or info.st_mtime_ns != verified.st_mtime_ns
                or info.st_ctime_ns != verified.st_ctime_ns):
            raise Conflict('rescue_file_changed')
        if not linked:
            os.link(self.part, self.name, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)
            os.fsync(self.fd)
        if self._stat(self.part) is not None:
            self._check(self.part, inode, 2)
            os.unlink(self.part, dir_fd=self.fd)
            os.fsync(self.fd)

    def discard(self, progress):
        self._directory()
        if self._stat(self.name) is not None:
            raise Conflict('rescue_destination_exists')
        if self._stat(self.part) is not None:
            self._check(self.part, progress['inode'])
            os.unlink(self.part, dir_fd=self.fd)
            os.fsync(self.fd)
