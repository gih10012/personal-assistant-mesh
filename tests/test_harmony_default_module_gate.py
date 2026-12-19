"""Synthetic compiled-metadata shape only; no SDK artifact or package proof."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


TOOL = Path(__file__).resolve().parents[1] / 'apps/harmonyos/tools/verify-default-module.py'


class HarmonyDefaultModuleGateTest(unittest.TestCase):
    def test_rejects_privileged_and_ambiguous_metadata(self):
        app = {'bundleName': 'org.personalassistant.mesh'}
        entry = {'name': 'entry', 'type': 'entry', 'abilities': [{'name': 'EntryAbility'}],
                 'requestPermissions': [{'name': 'ohos.permission.INTERNET'}]}

        def pack(**override):
            return json.dumps({'app': app, 'module': dict(entry, **override)})

        cases = [
            (pack(), 0),
            (pack(name='portableentry'), 0),
            (pack(name='phoneime'), 2),
            (pack(requestPermissions=entry['requestPermissions'] + [{'name': 'ohos.permission.CUSTOM_SCREEN_CAPTURE'}]), 2),
            (pack(abilities=[{'name': 'EntryAbility', 'backgroundModes': ['avPlaybackAndRecord']}]), 2),
            (pack(extensionAbilities=[{'type': 'accessibility'}]), 2),
            (pack().replace('"module": {', '"module": {"requestPermissions": [],', 1), 2),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / 'module.json'
            for content, expected in cases:
                artifact.write_text(content, encoding='utf-8')
                run = subprocess.run([sys.executable, str(TOOL), str(artifact)],
                                     capture_output=True, text=True, check=False)
                self.assertEqual(run.returncode, expected)
                self.assertEqual(json.loads(run.stdout), {
                    'default_module_metadata_ok': expected == 0,
                    'pack_membership_verified': False,
                })
