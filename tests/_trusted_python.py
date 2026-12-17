"""Owner-selected Python for tests that check actual executable ownership."""

import os
from pathlib import Path
import stat
import sys


_MAX_EXECUTABLE = 64 * 1024 * 1024


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def trusted_test_python(private_root):
    """Use the current interpreter, staging an identical private copy if needed.

    Some test runners map the current binary to a different UID. The product
    gate stays in force: only this test-owned path is then selected explicitly.
    """
    source = Path(sys.executable).resolve(strict=True)
    original = source.lstat()
    if (not stat.S_ISREG(original.st_mode) or not original.st_mode & 0o111
            or not 0 < original.st_size <= _MAX_EXECUTABLE):
        raise AssertionError('fixture requires a bounded regular Python executable')
    if original.st_uid in (0, os.getuid()) and not original.st_mode & 0o022:
        return source

    root = Path(private_root).resolve(strict=True)
    directory = root.lstat()
    if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid()
            or stat.S_IMODE(directory.st_mode) != 0o700):
        raise AssertionError('fixture needs a private current-user directory')

    # Prove this is the Linux process's running image, not a PATH entry,
    # unrelated executable, caller-supplied pathname or a changed symlink.
    descriptor = os.open(str(source), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as incoming:
        opened = os.fstat(incoming.fileno())
        if (_identity(opened) != _identity(original)
                or not os.path.samestat(opened, os.stat('/proc/self/exe'))):
            raise AssertionError('fixture Python is not the current process image')
        content = incoming.read(_MAX_EXECUTABLE + 1)
        if (len(content) != original.st_size
                or _identity(os.fstat(incoming.fileno())) != _identity(original)):
            raise AssertionError('fixture Python changed while it was read')
    if _identity(source.lstat()) != _identity(original):
        raise AssertionError('fixture Python path changed while it was read')

    target = root / 'fixture-owned-python'
    descriptor = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o700)
    with os.fdopen(descriptor, 'wb') as output:
        output.write(content)
        os.fchmod(output.fileno(), 0o700)
    final = target.lstat()
    if (not stat.S_ISREG(final.st_mode) or final.st_uid != os.getuid()
            or stat.S_IMODE(final.st_mode) != 0o700 or final.st_nlink != 1
            or final.st_size != original.st_size or target.read_bytes() != content):
        raise AssertionError('fixture Python copy failed byte or ownership validation')
    return target
