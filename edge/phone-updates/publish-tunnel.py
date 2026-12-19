"""Publish the current AMITA phone tunnel to its fixed Cloudflare route."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


UNIT = 'amita-phone-edge-tunnel.service'
PUBLISH = '/_amita/phone-origin'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def private_text(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, encoding='utf8') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 8192):
            raise ValueError('private_phone_route_file_required')
        return stream.read()


def run_systemd(*args):
    return subprocess.check_output(args, timeout=5, text=True)


def invocation():
    values = dict(line.split('=', 1) for line in run_systemd(
        'systemctl', '--user', 'show', UNIT, '-p', 'ActiveState', '-p', 'InvocationID'
    ).splitlines())
    value = values.get('InvocationID', '')
    if values.get('ActiveState') != 'active' or not re.fullmatch(r'[a-f0-9]{32}', value):
        return None
    return value


def tunnel_origin(current):
    records = run_systemd('journalctl', '--user', '--no-pager', '-n', '80',
                          '_SYSTEMD_INVOCATION_ID=' + current, '-o', 'cat')
    if 'Registered tunnel connection' not in records:
        return None
    urls = re.findall(r'https://[a-z0-9-]{1,63}\.trycloudflare\.com\b', records)
    return urls[-1] if urls else None


def save(path, value):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as stream:
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
        pending = Path(stream.name)
    try:
        pending.replace(path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        pending.unlink(missing_ok=True)


def publish(config, directory):
    route = urlsplit(config['publish_url'])
    if (route.scheme != 'https' or route.path != PUBLISH or route.query or route.fragment
            or route.username or route.password or route.port is not None
            or not route.hostname or not route.hostname.endswith('.workers.dev')):
        raise ValueError('invalid_phone_origin_publisher')
    token = private_text(config['token_file']).strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', token):
        raise ValueError('invalid_phone_origin_publisher_token')
    current = invocation()
    if current is None:
        return
    journal = directory / 'route-state.json'
    previous = json.loads(private_text(journal)) if journal.exists() else {}
    if previous.get('invocation') == current and previous.get('published') is True:
        return
    origin = tunnel_origin(current)
    if origin is None or invocation() != current:
        return
    target = origin + '/phone/node'
    if previous.get('invocation') != current or previous.get('target') != target:
        previous = dict(invocation=current, target=target, sequence=previous.get('sequence', 0) + 1, published=False)
        save(journal, previous)
    body = json.dumps({key: previous[key] for key in ('target', 'sequence')}).encode()
    request = Request(config['publish_url'], data=body, method='PUT', headers={
        'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json',
        'User-Agent': 'AMITA-Phone-Origin/1',
    })
    client = build_opener(ProxyHandler({}), NoRedirect())
    with client.open(request, timeout=12) as response:
        result = json.loads(response.read(1024))
    if result != {'ok': True, 'sequence': previous['sequence']}:
        raise ValueError('phone_origin_registration_unconfirmed')
    save(journal, dict(previous, published=True))
    print('Phone tunnel registered at sequence', previous['sequence'], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    args = parser.parse_args()
    path = Path(args.config).absolute()
    config = json.loads(private_text(path))
    with (path.parent / 'publish.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        publish(config, path.parent)


if __name__ == '__main__':
    main()
