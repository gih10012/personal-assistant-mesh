"""Check default HAP metadata: python3 verify-default-module.py MODULE_JSON.

Input is the official SDK's compiled module.json, not source module.json5.
This command neither opens archives nor proves provenance or package membership.
Use distinct default and owner products; a capture-bearing module must not
ship in the default pack. On the API 26 toolchain, build both unsigned products
and verify pack.info and every shipped module.json. This checks only one
default entry module, not the owner manifest, install, or runtime consent.

SDK references:
https://developer.huawei.com/consumer/en/doc/HarmonyOS-Guides/ide-compile-build/
https://developer.huawei.com/consumer/en/doc/HarmonyOS-Guides/module-configuration-file/
"""

import json
import os
import stat
import sys


LIMIT = 1024 * 1024
INTERNET = 'ohos.permission.INTERNET'
EMPTY_FIELDS = {'extensionAbilities', 'backgroundModes', 'definePermissions'}


def reject(*_args):
    raise ValueError('default_module_metadata_unconfirmed')


def unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            reject()
        value[key] = item
    return value


def verify(blob, module_name=None):
    document = json.loads(blob.decode('utf-8'), object_pairs_hook=unique_object, parse_constant=reject)
    app = document['app']
    module = document['module']
    # Standalone metadata can also come from a pre-split default HAP.
    # The App Pack caller pins the current portable module explicitly.
    names = ('portableentry', 'entry') if module_name is None else (module_name,)
    if (app['bundleName'] != 'org.personalassistant.mesh'
            or module['name'] not in names or module['type'] != 'entry'
            or not isinstance(module['abilities'], list) or not module['abilities']
            or any(not isinstance(ability, dict) for ability in module['abilities'])):
        reject()

    permissions = module['requestPermissions']
    if (not isinstance(permissions, list) or len(permissions) != 1
            or not isinstance(permissions[0], dict) or permissions[0].get('name') != INTERNET):
        reject()

    pending = [document]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if ((key in EMPTY_FIELDS and value != [])
                        or (key in ('reqPermissions', 'requestPermissions')
                            and (key != 'requestPermissions' or node is not module))):
                    reject()
                if isinstance(value, (dict, list)):
                    pending.append(value)
        elif isinstance(node, list):
            pending.extend(value for value in node if isinstance(value, (dict, list)))


def main():
    try:
        [path] = sys.argv[1:]
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= LIMIT:
                reject()
            blob = stream.read(LIMIT + 1)
            after = os.fstat(stream.fileno())
            if (len(blob) != before.st_size
                    or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                    != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
                reject()
        verify(blob)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        print('{"default_module_metadata_ok":false,"pack_membership_verified":false}')
        return 2
    print('{"default_module_metadata_ok":true,"pack_membership_verified":false}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
