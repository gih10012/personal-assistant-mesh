"""Synchronize an explicitly shared AMITA preferences file between private node repositories."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess


DOCUMENT = 'OWNER-PREFERENCES.md'
BRANCH = 'shared'


def git(root, *args, allowed=(0,), merge_time=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_TERMINAL_PROMPT='0', GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1',
               GIT_ATTR_NOSYSTEM='1', GIT_SSH_COMMAND='ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=8')
    if merge_time is not None:
        for role in ('AUTHOR', 'COMMITTER'):
            env['GIT_' + role + '_NAME'] = 'AMITA'
            env['GIT_' + role + '_EMAIL'] = 'merge@amita.invalid'
            env['GIT_' + role + '_DATE'] = f'{merge_time} +0000'
    result = subprocess.run(['git', '-C', str(root), '-c', 'core.hooksPath=' + os.devnull, *args],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=45)
    if result.returncode not in allowed:
        raise RuntimeError('shared_preferences_git_' + args[0] + '_failed')
    return result


def node_name(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', value):
        raise ValueError('shared_preferences_invalid_node')
    return value


def check_tree(root, tree):
    entries = git(root, 'ls-tree', '-z', tree).stdout.rstrip('\0')
    if entries and not re.fullmatch(r'100644 blob [0-9a-f]{40,64}\tOWNER-PREFERENCES\.md', entries):
        raise ValueError('shared_preferences_unexpected_tree')


def capture(root):
    document = root / DOCUMENT
    if os.path.lexists(document):
        if not stat.S_ISREG(document.lstat().st_mode) or document.stat().st_size > 256 * 1024:
            raise ValueError('shared_preferences_invalid_document')
        document.read_text(encoding='utf-8')
        git(root, 'add', '--', DOCUMENT)
    elif git(root, 'ls-files', '--', DOCUMENT).stdout:
        git(root, 'add', '-u', '--', DOCUMENT)
    tree = git(root, 'write-tree').stdout.strip()
    check_tree(root, tree)
    if git(root, 'diff', '--cached', '--quiet', 'HEAD', allowed=(0, 1)).returncode:
        git(root, 'commit', '-m', 'Revise shared owner preferences')


def check_revisions(root, tip, *exclude):
    # Git transfers history as well as the tip. Only this preference document
    # may have appeared in the ancestry exchanged between these repositories.
    revisions = git(root, 'rev-list', '--format=%T', '--no-commit-header', tip, *exclude)
    for tree in set(revisions.stdout.splitlines()):
        check_tree(root, tree)


def sync(root, peer=None):
    root = Path(root).absolute()
    if (root != root.resolve() or not root.is_dir() or root.stat().st_uid != os.getuid()
            or root.stat().st_mode & 0o077 or not (root / '.git').is_dir() or (root / '.git').is_symlink()):
        raise ValueError('shared_preferences_private_repository_required')
    if (git(root, 'rev-parse', '--show-toplevel').stdout.strip() != str(root)
            or git(root, 'symbolic-ref', '--short', 'HEAD').stdout.strip() != BRANCH):
        raise ValueError('shared_preferences_wrong_worktree')
    local = node_name(git(root, 'config', '--get', 'amita.memoryNode').stdout.strip())
    if peer is not None and node_name(peer) == local:
        raise ValueError('shared_preferences_distinct_peer_required')
    with (root / '.git' / 'amita-memory.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        capture(root)
        if peer is not None:
            git(root, 'fetch', '--no-tags', '--no-recurse-submodules', peer,
                'refs/heads/shared:refs/heads/from/' + peer)
        refs = git(root, 'for-each-ref', '--format=%(refname)', 'refs/heads/from/').stdout.splitlines()
        conflicts = []
        for ref in refs:
            head = git(root, 'rev-parse', 'HEAD').stdout.strip()
            tip = git(root, 'rev-parse', ref).stdout.strip()
            check_revisions(root, tip, '^' + head)
            if git(root, 'merge-base', '--is-ancestor', tip, head, allowed=(0, 1)).returncode == 0:
                continue
            if git(root, 'merge-base', '--is-ancestor', head, tip, allowed=(0, 1)).returncode:
                merged = git(root, 'merge-tree', '--write-tree', head, tip, allowed=(0, 1))
                if merged.returncode:
                    conflicts.append({'ref': ref, 'local': head, 'peer': tip})
                    continue
                tree = merged.stdout.splitlines()[0]
                check_tree(root, tree)
                first, second = sorted((head, tip))
                timestamp = max(int(git(root, 'show', '-s', '--format=%ct', parent).stdout)
                                for parent in (first, second)) + 1
                tip = git(root, 'commit-tree', tree, '-p', first, '-p', second,
                          '-m', 'Merge independent preference revisions', merge_time=timestamp).stdout.strip()
            git(root, 'merge', '--ff-only', tip)
        if peer is not None:
            check_revisions(root, 'HEAD')
            git(root, 'push', '--no-follow-tags', '--recurse-submodules=no', peer,
                'HEAD:refs/heads/from/' + local)
        return {'source': local, 'revision': git(root, 'rev-parse', 'HEAD').stdout.strip(),
                'status': 'needs_merge' if conflicts else 'ready', 'conflicts': conflicts}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True)
    parser.add_argument('--peer', help='configured trusted Git remote')
    args = parser.parse_args()
    os.umask(0o077)
    print(json.dumps(sync(args.repo, args.peer)))


if __name__ == '__main__':
    main()
