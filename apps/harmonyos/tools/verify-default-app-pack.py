"""Read-only metadata gate for the separated AMITA default API26 App Pack.

Pass --sha256 from a separately trusted build receipt. The current default
product ships only portableentry; owner and XiaoYi packs are not candidates.
No extraction, origin or signature verification, AppTest, install or runtime
proof. See Huawei's application-package-structure-stage and packing-tool guides
for the outer pack.info and compiled HAP module.json roles.
"""
import argparse
import hashlib
import hmac
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import stat
import struct
import zipfile
import zlib


METADATA_MAX = 1024 * 1024
APP_MAX = 96 * METADATA_MAX
HAP_MAX = 64 * METADATA_MAX
CENTRAL_MAX = 4 * METADATA_MAX
DEFAULT_MODULE = 'portableentry'
END = struct.Struct('<4s4H2LH')
OUTCOME = {'pack_bytes_match_pin': False, 'pack_membership_verified': False,
           'default_modules_metadata_ok': False, 'signature_verified': False,
           'testing_profile_verified': False, 'runtime_verified': False}


def require(value):
    if not value:
        raise ValueError('default_pack_metadata_unconfirmed')


def sealed_bytes(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        before = os.fstat(stream.fileno())
        require(stat.S_ISREG(before.st_mode) and 0 < before.st_size <= APP_MAX)
        contents = stream.read(before.st_size + 1)
        after = os.fstat(stream.fileno())
        require(len(contents) == before.st_size
                and (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                == (after.st_size, after.st_mtime_ns, after.st_ctime_ns))
    return contents


def zip_index(raw, max_entries):
    # Bound the central directory before ZipFile allocates entries. Multi-disk,
    # ZIP64 and layout variants that cannot be paired exactly are unsupported.
    eof = raw.rfind(b'PK\x05\x06', max(0, len(raw) - END.size - 65535))
    require(eof >= 0 and eof + END.size <= len(raw))
    _, disk, cd_disk, on_disk, count, size, offset, comment = END.unpack_from(raw, eof)
    require(disk == cd_disk == 0 and on_disk == count and 0 < count <= max_entries
            and size <= CENTRAL_MAX and offset + size == eof
            and eof + END.size + comment == len(raw))
    return count


def members(archive, count):
    rows = archive.infolist()
    require(len(rows) == count)
    index, folded = {}, set()
    for item in rows:
        name = item.filename
        parts = name.rstrip('/').split('/')
        mode = stat.S_IFMT(item.external_attr >> 16) if item.create_system == 3 else 0
        expected = stat.S_IFDIR if item.is_dir() else stat.S_IFREG
        require(name == item.orig_filename and '\\' not in name and name
                and all(part and part not in ('.', '..') for part in parts)
                and not any(ord(c) < 32 or ord(c) == 127 for c in name)
                and name.casefold() not in folded and mode in (0, expected)
                and not item.flag_bits & 1)
        folded.add(name.casefold())
        index[name] = item
    return index


def read_member(archive, item, limit):
    require(not item.is_dir() and 0 < item.file_size <= limit)
    require(item.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED))
    with archive.open(item) as stream:
        data = stream.read(item.file_size + 1)
    require(len(data) == item.file_size)
    return data


def compiled_gate():
    path = Path(__file__).with_name('verify-default-module.py')
    spec = importlib.util.spec_from_file_location('_amita_default_module_gate', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verify(path, pin):
    outcome = dict(OUTCOME)
    try:
        require(re.fullmatch('[0-9a-f]{64}', pin) is not None)
        data = sealed_bytes(path)
        require(hmac.compare_digest(hashlib.sha256(data).hexdigest(), pin))
        outcome['pack_bytes_match_pin'] = True
        count = zip_index(data, 32)
        gate = compiled_gate()
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            index = members(archive, count)
            info = json.loads(read_member(archive, index['pack.info'], METADATA_MAX).decode('utf-8'),
                              object_pairs_hook=gate.unique_object, parse_constant=gate.reject)
            package, = info['packages']
            summary, = info['summary']['modules']
            distro = summary['distro']
            stem = package['name']
            require(re.fullmatch('[A-Za-z0-9_-]{1,80}', stem) is not None
                    and package['moduleType'] == distro['moduleType'] == 'entry'
                    and distro['moduleName'] == DEFAULT_MODULE
                    and package.get('moduleName', DEFAULT_MODULE) == DEFAULT_MODULE)
            hap = stem + '.hap'
            # The commercial SDK may add its empty PAC record. Unknown
            # ancillary members and nonempty PAC information still fail closed.
            expected = {'pack.info', hap}
            actual = set(index)
            require(actual in (expected, expected | {'pac.json'}))
            if 'pac.json' in actual:
                pac = json.loads(read_member(archive, index['pac.json'], 4096).decode('utf-8'),
                                 object_pairs_hook=gate.unique_object, parse_constant=gate.reject)
                require(pac == {'dataProcess': [], 'specialAPIs': []})
            compiled = read_member(archive, index[hap], HAP_MAX)
        count = zip_index(compiled, 10000)
        with zipfile.ZipFile(io.BytesIO(compiled)) as archive:
            index = members(archive, count)
            gate.verify(read_member(archive, index['module.json'], METADATA_MAX),
                        module_name=DEFAULT_MODULE)
        outcome['pack_membership_verified'] = True
        outcome['default_modules_metadata_ok'] = True
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
            EOFError, struct.error, zipfile.BadZipFile, zlib.error, OverflowError):
        # Do not expose private archive names, raw metadata or exceptions.
        pass
    return outcome


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('app_pack')
    parser.add_argument('--sha256', required=True)
    args = parser.parse_args()
    result = verify(args.app_pack, args.sha256)
    print(json.dumps(result, sort_keys=True))
    return 0 if result['default_modules_metadata_ok'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
