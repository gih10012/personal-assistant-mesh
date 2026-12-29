"""Local, owner-pinned SSH transport for rescue adapters. No grants or discovery."""
import base64
import hashlib
import os
from pathlib import Path
import re
import selectors
import subprocess
import time

from .networking import digest
from .provider import _checked_path
from .provider_runtime import _fingerprint, _owner_bytes


_REQUIRED = {'host', 'hostname', 'user', 'hostkeyalias', 'userknownhostsfile',
             'globalknownhostsfile', 'identityfile', 'identitiesonly', 'updatehostkeys'}
_FIXED = {'globalknownhostsfile': 'none', 'identitiesonly': 'yes', 'updatehostkeys': 'no',
          'batchmode': 'yes', 'stricthostkeychecking': 'yes', 'verifyhostkeydns': 'no',
          'forwardagent': 'no', 'passwordauthentication': 'no', 'checkhostip': 'no'}
_KEY_TYPES = {'ssh-ed25519', 'ssh-rsa', 'ecdsa-sha2-nistp256', 'ecdsa-sha2-nistp384',
              'ecdsa-sha2-nistp521'}
_SAFE_PATH = re.compile(r'/[a-zA-Z0-9_./+-]+')


def _require(condition):
    if not condition:
        raise ValueError('rescue_pinned_ssh_required')


def _private(path):
    _require(isinstance(path, (str, Path)))
    path = Path(_checked_path(path))
    _require(_SAFE_PATH.fullmatch(str(path)) and not any((d / '.git').exists() for d in path.parents))
    return path


def _fields(raw):
    # Intentionally a tiny subset. Reject includes, proxies, token expansion,
    # wildcards, inherited multiplexing, alternative trust stores and Match.
    fields = {}
    for line in raw.decode('ascii').split('\n'):
        line = line.strip(' \t\r')
        if not line or line.startswith('#'):
            continue
        parts = re.split(r'[ \t]+', line)
        _require(len(parts) == 2)
        name, value = parts[0].lower(), parts[1]
        _require((fields or name == 'host') and name not in fields)
        fields[name] = value
    _require(_REQUIRED <= fields.keys() <= _REQUIRED | set(_FIXED) | {'port'})
    _require(all(name not in fields or fields[name].lower() == value for name, value in _FIXED.items()))
    return fields


def pinned_ssh(ssh_config, ssh_alias):
    """Private transport material. Never log the returned command or endpoint."""
    _require(isinstance(ssh_alias, str) and re.fullmatch(r'[a-z0-9][a-z0-9_.-]{0,99}', ssh_alias))
    cfg = _private(ssh_config)
    raw = _owner_bytes(cfg, 128 * 1024, 'rescue_ssh_config_required')
    fields = _fields(raw)
    _require(fields['host'] == fields['hostkeyalias'] == ssh_alias)
    _require(re.fullmatch(r'[a-zA-Z0-9:][a-zA-Z0-9_.:-]{0,253}', fields['hostname']))
    _require(re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,63}', fields['user']))
    port = fields.get('port', '22')
    _require(re.fullmatch(r'[1-9][0-9]{0,4}', port) and int(port) <= 65535)
    pins, identity = _private(fields['userknownhostsfile']), _private(fields['identityfile'])
    _require(len({cfg, pins, identity}) == 3)
    # Only inspect the identity's file metadata. OpenSSH owns authentication.
    key = _owner_bytes(pins, 16384, 'rescue_ssh_host_pin_required')
    row = key.decode('ascii').rstrip('\n').split(' ')
    _require(len(row) == 3 and row[0] == ssh_alias and row[1] in _KEY_TYPES)
    blob = base64.b64decode(row[2], validate=True)
    name = row[1].encode('ascii')
    _require(blob.startswith(len(name).to_bytes(4, 'big') + name) and len(blob) > 4 + len(name))
    stamp = digest([str(cfg), hashlib.sha256(raw).hexdigest(), hashlib.sha256(key).hexdigest(),
                    _fingerprint(cfg.lstat()), _fingerprint(pins.lstat()), _fingerprint(identity.lstat())])
    return dict(stamp=stamp, endpoint=(fields['hostname'].lower(), int(port)),
                argv=['ssh', '-F', str(cfg), '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                      '-o', 'ConnectTimeout=10'])


def _exchange(command):
    """One bounded read on a new SSH connection. No output goes to the CLI."""
    deadline = time.monotonic() + 12
    env = {key: os.environ[key] for key in ('PATH', 'SSH_AUTH_SOCK') if key in os.environ}
    reply = bytearray()
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=env, shell=False) as child:
        try:
            with selectors.DefaultSelector() as events:
                events.register(child.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not events.select(remaining):
                        raise TimeoutError('rescue_ssh_probe_timeout')
                    block = os.read(child.stdout.fileno(), 69 - len(reply))
                    if not block:
                        break
                    reply.extend(block)
                    if len(reply) > 68:
                        raise ValueError('rescue_ssh_invalid_receipt')
            if child.wait(timeout=max(0, deadline - time.monotonic())) != 0:
                raise PermissionError('rescue_ssh_probe_failed')
        finally:
            if child.poll() is None:
                child.kill()
    return bytes(reply)


def validate_pin(executable, expected_sha256):
    if (not _SAFE_PATH.fullmatch(executable) or '..' in Path(executable).parts
            or not isinstance(expected_sha256, str) or not re.fullmatch('[0-9a-f]{64}', expected_sha256)):
        raise ValueError('rescue_approved_executable_required')


def verify_executable(transport, alias, executable, expected_sha256, challenge):
    """Prove access to the independently pinned executable without invoking it."""
    validate_pin(executable, expected_sha256)
    _require(re.fullmatch('[0-9a-f]{64}', challenge))
    # The remote POSIX shell only inspects this one installed executable.
    # No business arguments or expected answer cross the connection.
    check = ("test -f {p} && test -x {p} && sum=$(sha256sum < {p}) && "
             "printf '%s%s' {c} \"${{sum%% *}}\" | sha256sum").format(p=executable, c=challenge)
    raw = _exchange(transport['argv'] + ['--', alias, check])
    expected = hashlib.sha256((challenge + expected_sha256).encode('ascii')).hexdigest()
    if raw != (expected + '  -\n').encode('ascii'):
        raise PermissionError('rescue_ssh_challenge_failed')
