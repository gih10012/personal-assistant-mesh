import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from assistant_mesh.model_advice import main as read_advice, model_advice
from assistant_mesh.native_route_evidence import SCHEMA, authority, main as collect, observe
from tests.test_model_frontier import NOW, point, snapshot


class NativeRouteEvidenceTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        profile = self.root / 'profile'
        profile.mkdir(mode=0o700)
        self.write(profile / 'auth.json', {})  # Only a file-metadata fixture.
        executable = self.root / 'codex'
        executable.touch(mode=0o700)
        self.manifest = self.root / 'route-config.json'
        self.receipt = self.root / 'route-evidence.json'
        self.sources = self.root / 'benchmarks.json'
        self.native = dict(executable=str(executable), auth_home=str(profile), strict_auth_home=True)
        self.settings = dict(schema=SCHEMA, node_id='owner-node', route_id='owner-codex', harness='codex',
            account_id='workspace-fixture', user_id='user-fixture', plan_type='pro', native=self.native,
            allowed_scopes=['public_synthetic'], cost_policy='existing_subscription', paid_fallback=False,
            auto_reload=False, ttl_seconds=120)
        self.write(self.manifest, self.settings)
        self.account = dict(requiresOpenaiAuth=True, account=dict(type='chatgpt', planType='pro',
            email='not-exported@example.invalid'), userId='user-fixture', workspaceRouting=dict(
            chatgptAccountId='workspace-fixture', backendOrigin='https://chatgpt.com'))
        self.quota = dict(accountId='workspace-fixture', ordinaryUsageAllowed=True, rateLimitsByLimitId={
            'codex': dict(primary=dict(usedPercent=20, resetsAt=NOW + 90))})
        self.model = 'gpt-6.3-astra'
        self.catalog = [self.model_row(self.model, ['high', 'persistent']),
                        self.model_row('gpt-6.2-sol', ['max']), self.model_row('hidden', ['high'], hidden=True)]
        points = []
        for model, effort, score in [(self.model, 'high', 50), (self.model, 'persistent', 52),
                                     (self.model, 'max', 70), ('gpt-6.2-sol', 'max', 49), ('hidden', 'high', 99)]:
            row = point()
            row.update(point_id=model + ':' + effort, intelligence_score=score)
            row['pair'].update(provider='openai', endpoint_id='aa-public-model-page', model=model,
                               reasoning_effort=effort)
            points.append(row)
        self.write(self.sources, dict(schema=1, snapshot=snapshot(*points), candidates=[], requirements={}, policy={}))
        self.config = dict(model_advice_file=str(self.sources), model_native_route_config=str(self.manifest),
                           model_native_route_file=str(self.receipt))

    def write(self, path, value):
        path.write_text(json.dumps(value))
        path.chmod(0o600)

    def model_row(self, model, efforts, hidden=False):
        return dict(id=model, model=model, hidden=hidden, defaultReasoningEffort=efforts[0],
                    supportedReasoningEfforts=[dict(reasoningEffort=effort) for effort in efforts])

    def observation(self):
        responses = {'account/read': self.account, 'account/rateLimits/read': self.quota,
                     'model/list': {'data': self.catalog}}
        agent = Mock()
        agent.rpc.side_effect = lambda method, params: copy.deepcopy(responses[method])
        receipt = observe(*authority(self.manifest), backend=Mock(return_value=agent), clock=lambda: NOW)
        agent.close.assert_called_once()
        self.assertTrue(all(call.args[0] in responses for call in agent.rpc.call_args_list))
        self.assertEqual({'refreshToken': False}, agent.rpc.call_args_list[0].args[1])
        self.write(self.receipt, receipt)
        return receipt, agent

    def test_only_exact_visible_aa_variants_get_included_usage_advice(self):
        receipt, agent = self.observation()
        self.assertEqual(['account/read', 'account/rateLimits/read', 'model/list'],
                         [call.args[0] for call in agent.rpc.call_args_list])
        self.assertEqual(NOW + 90, receipt['expires_at'])
        for private_value in ('workspace-fixture', 'user-fixture', 'not-exported', str(self.root)):
            self.assertNotIn(private_value, json.dumps(receipt))
        advice = model_advice(self.config, now=NOW)
        self.assertEqual('native-codex:owner-codex:gpt-6.3-astra:persistent', advice['recommendation'])
        self.assertFalse(advice['live_dispatch_authorized'])
        self.assertFalse(advice['native_route_evidence']['inference_available_verified'])
        self.assertEqual(3, advice['native_route_evidence']['matched_variants'])
        self.assertEqual({'gpt-6.3-astra:high', 'gpt-6.3-astra:persistent', 'gpt-6.2-sol:max'},
                         {row['benchmark_point_id'] for row in advice['records']})
        self.assertIsNone(model_advice(self.config, {'data_scope': 'owner_private'}, now=NOW)['recommendation'])
        self.assertIsNone(model_advice(self.config, {'required_capabilities': ['shell']}, now=NOW)['recommendation'])
        self.assertIsNone(model_advice(self.config, {'operation_state': 'unknown'}, now=NOW)['recommendation'])

    def test_absent_and_exhausted_quota_preserve_score_but_remove_recommendation(self):
        for quota_status, ordinary in [('quota_unconfirmed', None), ('quota_exhausted', False)]:
            with self.subTest(status=quota_status):
                self.quota['ordinaryUsageAllowed'] = ordinary
                self.observation()
                advice = model_advice(self.config, now=NOW)
                self.assertEqual(quota_status, advice['native_route_evidence']['status'])
                self.assertTrue(all(row['intelligence_score'] > 0 and not row['eligible'] for row in advice['records']))
                self.assertIsNone(advice['recommendation'])
        self.quota['ordinaryUsageAllowed'] = True
        self.quota['rateLimitsByLimitId']['premium-quota'] = {
            'normalModelSlug': self.model, 'primary': {'usedPercent': 100, 'resetsAt': NOW + 60}}
        self.observation()
        advice = model_advice(self.config, now=NOW)
        self.assertEqual('native-codex:owner-codex:gpt-6.2-sol:max', advice['recommendation'])
        self.assertEqual([self.model], advice['native_route_evidence']['models_with_limited_or_unknown_quota'])

    def test_receipt_cannot_move_across_harness_node_account_or_expiry(self):
        self.observation()
        for config, requirements, now, status in (
            (self.config, {'required_harness': 'pi'}, NOW, 'harness_mismatch'),
            (dict(self.config, node_id='another-node', codex=self.native), {'required_harness': 'codex'}, NOW,
             'native_route_binding_mismatch'),
            (self.config, {}, NOW + 90, 'native_route_evidence_expired_or_inconsistent'),
        ):
            with self.subTest(status=status):
                advice = model_advice(config, requirements, now=now)
                self.assertEqual(status, advice['native_route_evidence']['status'])
                self.assertIsNone(advice['recommendation'])
        self.account['userId'] = 'different-user'
        receipt, agent = self.observation()
        self.assertEqual('account_identity_unconfirmed', receipt['status'])
        self.assertEqual(1, agent.rpc.call_count)
        self.assertIsNone(model_advice(self.config, now=NOW)['recommendation'])

    def test_simulated_collector_and_read_only_advice_cli(self):
        observed, _ = self.observation()
        mocked_output = io.StringIO()
        with patch('assistant_mesh.native_route_evidence.observe', return_value=observed), redirect_stdout(mocked_output):
            self.assertEqual(0, collect(['--config', str(self.manifest), '--output', str(self.receipt)]))
        self.assertEqual('included_quota_observed', json.loads(mocked_output.getvalue())['status'])
        result = io.StringIO()
        with patch('assistant_mesh.model_advice.time.time', return_value=NOW), redirect_stdout(result):
            self.assertEqual(0, read_advice(['--evidence-file', str(self.sources), '--native-route-config',
                                             str(self.manifest), '--native-route-file', str(self.receipt)]))
        self.assertIsNotNone(json.loads(result.getvalue())['recommendation'])

    def test_route_notices_include_native_variants_without_changing_decision(self):
        self.quota['ordinaryUsageAllowed'] = False
        self.observation()
        decision = model_advice(self.config, now=NOW)
        result = io.StringIO()
        with patch('assistant_mesh.model_advice.time.time', return_value=NOW), redirect_stdout(result):
            self.assertEqual(0, read_advice(['--evidence-file', str(self.sources), '--native-route-config',
                                             str(self.manifest), '--native-route-file', str(self.receipt),
                                             '--route-evidence']))
        report = json.loads(result.getvalue())
        self.assertEqual(decision, report['decision'])
        self.assertEqual(3, len(report['route_availability']))
        self.assertEqual({row['candidate_id'] for row in decision['records']},
                         {row['candidate_id'] for row in report['route_availability']})
        self.assertNotIn(str(self.root), result.getvalue())

    def test_worker_and_benchmark_readback_require_current_matching_context(self):
        self.observation()
        worker = dict(self.config, node_id='owner-node', codex=self.native)
        unconfirmed = model_advice(worker, now=NOW)
        self.assertEqual('harness_unconfirmed', unconfirmed['native_route_evidence']['status'])
        requested = {'required_harness': 'codex'}
        self.assertIsNotNone(model_advice(worker, requested, now=NOW)['recommendation'])
        with patch.dict('os.environ', OPENAI_BASE_URL='https://other.invalid'):
            self.assertIsNone(model_advice(worker, requested, now=NOW)['recommendation'])
        baseline = json.loads(self.sources.read_text())
        baseline['policy']['benchmark_max_age_seconds'] = 30
        baseline['snapshot']['observed_at'] = NOW - 20
        self.write(self.sources, baseline)
        current = model_advice(worker, requested, now=NOW)
        self.assertEqual(NOW + 10, next(row['valid_until'] for row in current['records'] if row['eligible']))
        stale = model_advice(worker, requested, now=NOW + 10)
        self.assertEqual('aa_benchmark_expired_or_unconfirmed', stale['native_route_evidence']['status'])
        self.assertTrue(all(row['intelligence_score'] > 0 for row in stale['records']))
        self.assertIsNone(stale['recommendation'])
