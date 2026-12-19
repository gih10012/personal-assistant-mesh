#!/usr/bin/env python3
"""Sign Huawei designated-device metadata entirely offline with the release key."""

import argparse
import base64
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit


# Order and escaping follow Huawei's ManifestToSign and PackageToSign Gson models.
APP_FIELDS = ('bundleName', 'bundleType', 'label', 'minAPIVersion', 'modules',
              'targetAPIVersion', 'versionCode', 'versionName')
MODULE_FIELDS = ('deviceTypes', 'name', 'packageHash', 'type')
GSON_ESCAPES = str.maketrans({
    char: f'\\u{ord(char):04x}' for char in "<>&='\u2028\u2029"
})


def signing_bytes(app):
    """The documented signature covers the application identity and module hashes."""
    payload = {name: app[name] for name in APP_FIELDS}
    payload['modules'] = [{name: module[name] for name in MODULE_FIELDS}
                          for module in payload['modules']]
    return json.dumps(payload, separators=(',', ':'), ensure_ascii=False,
                      allow_nan=False).translate(GSON_ESCAPES).encode('utf-8')


def validate_manifest(manifest, manifest_url):
    if not isinstance(manifest, dict) or set(manifest) - {'app', 'sign'} or manifest.get('sign'):
        raise ValueError('An unsigned designated-device descriptor is required.')
    app = manifest['app']
    if (not isinstance(app, dict) or set(app) != set(APP_FIELDS) | {'deployDomain', 'icons'}
            or app['bundleType'] != 'app'
            or type(app['versionCode']) is not int or not 0 < app['versionCode'] < 2**31
            or any(not isinstance(app[name], str) or not app[name]
                   for name in APP_FIELDS if name not in {'modules', 'versionCode'})):
        raise ValueError('Invalid designated-device application metadata.')
    target = urlsplit(manifest_url)
    if (target.scheme != 'https' or target.hostname != app['deployDomain']
            or not re.fullmatch(r'[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z][a-z0-9-]*', app['deployDomain'])
            or target.username or target.password or target.fragment
            or not target.path.endswith('.json5')):
        raise ValueError('The descriptor requires its exact HTTPS deployment URL.')

    icons = app['icons']
    modules = app['modules']
    if (not isinstance(icons, dict) or set(icons) != {'normal', 'large'}
            or not isinstance(modules, list) or not modules or len(modules) > 32):
        raise ValueError('The descriptor requires both icons and a bounded module list.')
    names = set()
    for module in modules:
        if (not isinstance(module, dict) or set(module) != set(MODULE_FIELDS) | {'packageUrl'}
                or not isinstance(module['name'], str) or not module['name']
                or module['name'] in names or module['type'] not in ('entry', 'feature', 'shared')
                or not isinstance(module['packageHash'], str)
                or not re.fullmatch(r'[0-9a-f]{64}', module['packageHash'])
                or not isinstance(module['deviceTypes'], list) or not module['deviceTypes']
                or any(device not in ('phone', 'tablet', '2in1') for device in module['deviceTypes'])):
            raise ValueError('Invalid designated-device module metadata.')
        names.add(module['name'])
    if not any(module['type'] == 'entry' and 'phone' in module['deviceTypes'] for module in modules):
        raise ValueError('The descriptor requires a phone entry module.')
    for url in (*icons.values(), *(module['packageUrl'] for module in modules)):
        if not isinstance(url, str):
            raise ValueError('Invalid package or icon URL.')
        asset = urlsplit(url)
        if asset.scheme != 'https' or asset.netloc != target.netloc or asset.fragment or not asset.path:
            raise ValueError('Packages and icons must share the descriptor HTTPS origin.')
    return app


def openssl(*args, data=None, pass_fds=()):
    return subprocess.run(['openssl', *args], input=data, capture_output=True, check=True,
                          pass_fds=pass_fds, timeout=15).stdout


def sign(manifest, manifest_url, key, password_file, certificate):
    """Original release key is read only, and the detached signature is verified."""
    app = validate_manifest(manifest, manifest_url)
    body = signing_bytes(app)
    for source in (key, password_file):
        props = source.lstat()
        if not stat.S_ISREG(props.st_mode) or props.st_uid != os.getuid() or props.st_mode & 0o077:
            raise ValueError('The release keystore and password file must be owner-private files.')
    public = openssl('x509', '-in', str(certificate), '-pubkey', '-noout')
    # The decrypted key remains in memory and never appears in argv, logs or a file on disk.
    pem = openssl('pkcs12', '-in', str(key), '-passin', f'file:{password_file}', '-nocerts', '-noenc')
    with os.fdopen(os.memfd_create('amita-release-key'), 'w+b') as key_handle:
        key_handle.write(pem)
        key_handle.seek(0)
        fd = key_handle.fileno()
        signature = openssl('dgst', '-sha256', '-sign', f'/proc/self/fd/{fd}', data=body, pass_fds=(fd,))
    with TemporaryDirectory(prefix='amita-manifest-verify-') as temp:
        pub = Path(temp) / 'certificate.pem'
        sig = Path(temp) / 'signature.der'
        pub.write_bytes(public)
        sig.write_bytes(signature)
        openssl('dgst', '-sha256', '-verify', str(pub), '-signature', str(sig), data=body)
    return {'app': app, 'sign': base64.b64encode(signature).decode('ascii')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('input', 'output', 'keystore', 'password-file', 'certificate'):
        parser.add_argument(f'--{name}', required=True, type=Path)
    parser.add_argument('--manifest-url', required=True)
    args = parser.parse_args()
    if args.input.stat().st_size > 1024 * 1024:
        parser.error('Descriptor exceeds the size limit.')
    try:
        signed = sign(json.loads(args.input.read_text(encoding='utf-8')), args.manifest_url,
                      args.keystore, args.password_file, args.certificate)
        content = json.dumps(signed, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n'
        with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8') as out:
            out.write(content)
    except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError):
        parser.exit(1, 'Designated-device descriptor signing failed. Check the local inputs and certificate.\n')


if __name__ == '__main__':
    main()
