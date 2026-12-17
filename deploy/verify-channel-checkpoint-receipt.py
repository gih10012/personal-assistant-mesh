"""Read-only compatibility check for the version 1 private audit checkpoint.

From the repository root, run:
    PYTHONPATH=. python3 deploy/verify-channel-checkpoint-receipt.py CHECKPOINT < MANIFEST

Keep both files private and retain the manifest independently of the checkpoint.
The manifest is a strict JSON object with eight string fields (see FIELDS).
The checkpoint must be an owned 0600 file in an owned 0700 directory. Append
--allow-128-mib after CHECKPOINT to increase the default 64 MiB input bound.

Success correlates an original acceptance record with an unknown outbox row.
It does not prove delivery, current carrier exclusivity, or migration readiness
and does not authorize import, activation, takeover, or replay.
"""
import json
import os
import stat
import sys
from pathlib import Path

MAX_MANIFEST = 8192
MAX_ARTIFACT = 64 * 1024 * 1024
FIELDS = frozenset(('authority', 'account_sha', 'checkpoint_sha', 'checkpoint_id',
                    'route_sha', 'source_node', 'request_id', 'client_id'))


def pairs(items):
    result = {}
    for k, v in items:
        if k in result:
            raise ValueError
        result[k] = v
    return result


def correlate(payload, expected):
    if (payload['checkpoint_id'], payload['route_id']) != (
            expected['checkpoint_id'], expected['route_sha']):
        raise ValueError
    tables = payload['tables']
    [receipt] = [row for row in tables.get('mesh_notify_receipts', [])
                 if (row['source_node'], row['request_id']) ==
                 (expected['source_node'], expected['request_id'])]
    [original] = [row for row in tables['outbox'] if row['id'] == receipt['outbox_id']]
    if original['status'] != 'unknown' or original['client_id'] != expected['client_id']:
        raise ValueError


def main():
    try:
        from assistant_mesh.channel_checkpoint import _private_file, validate_checkpoint
        name, *options = sys.argv[1:]
        if options not in ([], ['--allow-128-mib']):
            raise ValueError
        size_limit = 2 * MAX_ARTIFACT if options else MAX_ARTIFACT
        raw = sys.stdin.buffer.read(MAX_MANIFEST + 1)
        if len(raw) > MAX_MANIFEST:
            raise ValueError
        expected = json.loads(raw, object_pairs_hook=pairs)
        if type(expected) is not dict or set(expected) != FIELDS or not all(
                type(v) is str and 0 < len(v) <= 256 and
                not any(ord(c) < 32 for c in v) for v in expected.values()):
            raise ValueError
        path, identity = _private_file(Path(name))
        with os.fdopen(os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as handle:
            st = os.fstat(handle.fileno())
            if ((st.st_dev, st.st_ino) != identity or not stat.S_ISREG(st.st_mode)
                    or st.st_uid != os.getuid() or st.st_nlink != 1
                    or stat.S_IMODE(st.st_mode) != 0o600 or st.st_size > size_limit):
                raise ValueError
            raw = handle.read(size_limit + 1)
        if len(raw) > size_limit:
            raise ValueError
        checkpoint = json.loads(raw, object_pairs_hook=pairs)
        validate_checkpoint(checkpoint, expected['authority'], expected['account_sha'],
                            expected['checkpoint_sha'])
        correlate(checkpoint['payload'], expected)
    except Exception:
        print('{"preflight_ok":false,"migration_ready":false,"takeover_authorized":false,"replay_authorized":false}')
        return 2
    print('{"preflight_ok":true,"original_acceptance_unknown":true,"migration_ready":false,"takeover_authorized":false,"replay_authorized":false}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
