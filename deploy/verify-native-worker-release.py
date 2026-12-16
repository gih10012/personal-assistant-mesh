"""Read-only candidate byte preflight for build-native-worker-release.py."""
import argparse
import hashlib
import json
import os
import re
import stat

FORMAT = 'amita-native-worker-release-source/1'
SOURCE = {'launch_worker.py', 'assistant_mesh/__init__.py',
          'assistant_mesh/native_worker_release.py', 'assistant_mesh/reasoning.py'}
SOURCE.update('assistant_mesh/native_worker_runtime/' + name + '.py' for name in (
    '__init__', 'config', 'codex', 'worker_strategy', 'native_partial_resume_guard',
    'codex_provider', 'model_provider_policy', 'native_ws', 'native_goal_observer',
    'native_history', 'sessions', 'reasoning'))
MANIFEST = 'native-worker-release.json'
MAX_BYTES = 16 * 1024 * 1024


def one_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError('duplicate_manifest_key')
    return value


def open_directory(path, parent=None):
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)


def read_file(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('not_regular_file')
        data = stream.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError('file_size_limit')
        return data


def preflight(candidate, expected):
    outcome = {'candidate_bytes_verified': False, 'running_release_verified': False,
               'activation_authorized': False}
    if not isinstance(expected, str) or re.fullmatch('[0-9a-f]{64}', expected) is None:
        return dict(outcome, reason='manifest_pin_required')
    descriptors = []
    try:
        root = open_directory(candidate)
        descriptors.append(root)
        raw = read_file(root, MANIFEST)
        if hashlib.sha256(raw).hexdigest() != expected:
            return dict(outcome, reason='manifest_pin_mismatch')
        report = json.loads(raw.decode('utf8'), object_pairs_hook=one_object)
        if not isinstance(report, dict) or report.get('format') != FORMAT:
            return dict(outcome, reason='unsupported_manifest_format')
        pins = report.get('source_sha256')
        if (not isinstance(pins, dict) or set(pins) != SOURCE or
                any(not isinstance(pin, str) or re.fullmatch('[0-9a-f]{64}', pin) is None
                    for pin in pins.values())):
            return dict(outcome, reason='unsupported_source_inventory')
        mesh = open_directory('assistant_mesh', root)
        descriptors.append(mesh)
        runtime = open_directory('native_worker_runtime', mesh)
        descriptors.append(runtime)
        directories = {'': root, 'assistant_mesh': mesh,
                       'assistant_mesh/native_worker_runtime': runtime}
        expected_entries = {'': {MANIFEST, 'assistant_mesh'}, 'assistant_mesh': {'native_worker_runtime'},
                            'assistant_mesh/native_worker_runtime': set()}
        for path in SOURCE:
            parent, _, name = path.rpartition('/')
            expected_entries[parent].add(name)
        if any(set(os.listdir(fd)) != expected_entries[parent] for parent, fd in directories.items()):
            return dict(outcome, reason='candidate_inventory_mismatch')
        for path, pin in sorted(pins.items()):
            parent, _, name = path.rpartition('/')
            if hashlib.sha256(read_file(directories[parent], name)).hexdigest() != pin:
                return dict(outcome, reason='candidate_hash_mismatch')
        return dict(outcome, candidate_bytes_verified=True, source_files=len(pins))
    except (OSError, ValueError, RecursionError):
        return dict(outcome, reason='candidate_evidence_unavailable')
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('candidate', help='untouched output of the build step')
    parser.add_argument('--manifest-sha256', required=True,
                        help='SHA-256 from a separately trusted build receipt')
    args = parser.parse_args()
    result = preflight(args.candidate, args.manifest_sha256)
    print(json.dumps(result, sort_keys=True))
    return 0 if result['candidate_bytes_verified'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
