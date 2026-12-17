"""Exercise the existing Mesh CLI with one offline synthetic catalog."""
import json
import subprocess
import sys
import unittest


class PiCatalogEvidenceTests(unittest.TestCase):
    def test_catalog_cli_keeps_declarations_separate_and_omits_private_material(self):
        exported = {
            'source': 'pi_configured_catalog', 'live_auth_verified': False, 'inference_verified': False,
            'baseUrl': 'synthetic-private-canary.invalid', 'captured_at': 'synthetic-unauthenticated-time',
            'models': [
                {'id': 'synthetic-private-canary-id', 'provider': 'synthetic-private-canary-provider',
                 'api': 'openai-responses', 'headers': {'Authorization': 'synthetic-private-canary-auth'},
                 'declared_cost': {'input': 0, 'output': 0.25, 'extra': 'synthetic-private-canary-cost'},
                 'catalog_evidence': {'effective_cost': 'synthetic-deliberately-untrusted'},
                 'contextWindow': 16000, 'reasoning': True, 'input': ['text', 'synthetic-canary-mode']},
                {'id': 'synthetic-private-canary-second', 'provider': 'synthetic-private-canary-provider',
                 'api': 'synthetic-private-canary-protocol'},
            ],
        }
        result = subprocess.run([sys.executable, '-B', '-m', 'assistant_mesh.cli', 'pi-catalog-evidence'],
                                input=json.dumps(exported), text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, '')
        summary = json.loads(result.stdout)
        self.assertEqual(summary['source'], 'pi_configured_catalog')
        self.assertEqual(summary['scope'], 'offline_unverified_catalog_projection')
        self.assertEqual(summary['freshness'], 'unknown_no_trusted_capture_time')
        self.assertEqual(summary['observed'], dict.fromkeys(
            ('effective_cost', 'authentication', 'inference', 'tool_round_trip', 'privacy'), 'unknown'))
        self.assertEqual(summary['catalog_rows'], [
            {'catalog_position': 1, 'declared_protocol': 'openai-responses', 'declared_cost_status': 'declared',
             'declared_cost': {'input': 0, 'output': 0.25}, 'contextWindow': 16000,
             'reasoning_declared': True, 'input_declared': ['text']},
            {'catalog_position': 2, 'declared_protocol': 'unknown_or_redacted',
             'declared_cost_status': 'unknown', 'declared_cost': {}},
        ])
        self.assertNotIn('synthetic-', result.stdout)
