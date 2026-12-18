"""Synthetic shape exercise only; no SDK, signature or test eligibility proof."""
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import warnings
import zipfile


TOOL = Path(__file__).resolve().parents[1] / 'apps/harmonyos/tools/verify-default-app-pack.py'


def zipped(entries):
    buffer = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', UserWarning)  # Deliberate duplicate fixture.
        with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
            for name, value in entries:
                archive.writestr(name, value)
    return buffer.getvalue()


def app(*, module='portableentry', stem='declared-file', distro='portableentry',
        privileged=False, extra=(), duplicate_module=False):
    permissions = [{'name': 'ohos.permission.INTERNET'}]
    if privileged:
        permissions.append({'name': 'ohos.permission.CUSTOM_SCREEN_CAPTURE'})
    metadata = {'app': {'bundleName': 'org.personalassistant.mesh'},
                'module': {'name': module, 'type': 'entry',
                           'abilities': [{'name': 'EntryAbility'}],
                           'requestPermissions': permissions}}
    names = [('module.json', json.dumps(metadata))]
    if duplicate_module:
        names += [('module.json', json.dumps(metadata))]
    info = {'packages': [{'name': stem, 'moduleType': 'entry'}],
            'summary': {'modules': [{'distro': {'moduleName': distro, 'moduleType': 'entry'}}]}}
    return zipped([('pack.info', json.dumps(info)), ('declared-file.hap', zipped(names)), *extra])


class HarmonyDefaultAppPackGateTest(unittest.TestCase):
    def test_pinned_complete_default_pack_or_closed_result(self):
        good = app()
        empty_pac = ('pac.json', '{"dataProcess":[],"specialAPIs":[]}')
        cases = [
            ('valid', good, True, True),
            ('empty SDK PAC', app(extra=[empty_pac]), True, True),
            ('nonempty PAC', app(extra=[('pac.json', '{"dataProcess":[1],"specialAPIs":[]}')]), True, False),
            ('unknown PAC key', app(extra=[('pac.json',
                '{"dataProcess":[],"specialAPIs":[],"other":[]}')]), True, False),
            ('duplicate PAC key', app(extra=[('pac.json',
                '{"dataProcess":[],"specialAPIs":[],"dataProcess":[]}')]), True, False),
            ('unknown outer metadata with PAC', app(extra=[empty_pac, ('other.json', '{}')]), True, False),
            ('extra HAP with PAC', app(extra=[empty_pac, ('hidden.hap', b'not a HAP')]), True, False),
            ('wrong digest', good, False, False),
            ('truncated outer zip', good[:-10], True, False),
            ('extra hap', app(extra=[('hidden.hap', b'not a HAP')]), True, False),
            ('missing declared member', app(stem='elsewhere'), True, False),
            ('duplicate outer name', app(extra=[('pack.info', '{}')]), True, False),
            ('duplicate compiled name', app(duplicate_module=True), True, False),
            ('wrong manifest module', app(distro='phoneime'), True, False),
            ('owner module', app(module='entry'), True, False),
            ('extra privilege', app(privileged=True), True, False),
        ]
        with tempfile.TemporaryDirectory() as folder:
            artifact = Path(folder) / 'candidate.app'
            for label, payload, pinned, allowed in cases:
                with self.subTest(label=label):
                    artifact.write_bytes(payload)
                    digest = hashlib.sha256(payload).hexdigest() if pinned else '0' * 64
                    run = subprocess.run([sys.executable, '-B', str(TOOL), str(artifact),
                                          '--sha256', digest], capture_output=True, text=True,
                                         timeout=5, check=False)
                    self.assertEqual(run.returncode, 0 if allowed else 2, run.stderr)
                    self.assertEqual(run.stderr, '')
                    self.assertEqual(json.loads(run.stdout), {
                        'pack_bytes_match_pin': pinned, 'pack_membership_verified': allowed,
                        'default_modules_metadata_ok': allowed, 'signature_verified': False,
                        'testing_profile_verified': False, 'runtime_verified': False,
                    })
