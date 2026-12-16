"""Synthetic CP47-A acceptance; no runtime, network, or real release access."""
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location(
    'candidate_preflight', Path(__file__).resolve().parents[1] /
    'deploy' / 'verify-native-worker-release.py')
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


class CandidateOnly(unittest.TestCase):
    def test_exact_pin_passes_tamper_stale_extra_and_symlink_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pins = {}
            for name in sorted(gate.SOURCE):
                target = root / name
                target.parent.mkdir(exist_ok=True, parents=True)
                raw = ('# synthetic ' + name).encode()
                target.write_bytes(raw)
                pins[name] = hashlib.sha256(raw).hexdigest()
            data = json.dumps({'format': gate.FORMAT, 'source_sha256': pins}).encode()
            (root / gate.MANIFEST).write_bytes(data)
            pin = hashlib.sha256(data).hexdigest()

            def expect(reason=None, digest=pin):
                result = gate.preflight(root, digest)
                self.assertEqual(result.get('reason'), reason)
                self.assertEqual(result['candidate_bytes_verified'], reason is None)
                self.assertFalse(result['running_release_verified'])
                self.assertFalse(result['activation_authorized'])

            expect()
            expect('manifest_pin_required', '')
            expect('manifest_pin_mismatch', '0' * 64)
            entry = root / 'launch_worker.py'
            raw = entry.read_bytes()
            entry.write_bytes(b'# changed')
            expect('candidate_hash_mismatch')
            entry.write_bytes(raw)
            extra = root / 'assistant_mesh' / 'extra.py'
            extra.write_bytes(raw)
            expect('candidate_inventory_mismatch')
            extra.unlink()
            entry.rename(root / 'moved.py')
            expect('candidate_inventory_mismatch')
            (root / 'moved.py').unlink()
            entry.symlink_to(gate.MANIFEST)
            expect('candidate_evidence_unavailable')


if __name__ == '__main__':
    unittest.main()
