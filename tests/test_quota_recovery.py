"""Installed Worker / authority integration with a synthetic clock, no inference."""
from concurrent.futures import ThreadPoolExecutor
import copy
import json
from pathlib import Path
from queue import Queue
import tempfile
import threading
import unittest
from uuid import uuid4

from assistant_mesh.governance_worker import make_worker
from assistant_mesh.leader_governance import Governance
from assistant_mesh.quota_recovery import binding
from assistant_mesh.server import API, serve
from assistant_mesh.store import Conflict
from assistant_mesh.worker import Client, Worker
from tests.test_leader_governance import FakeCodex, POLICY, rating


SCOPE = 'leader:synthetic'


def quota(reset, secondary=None):
    bucket = {'primary': {'usedPercent': 100, 'resetsAt': reset}}
    if secondary:
        bucket['secondary'] = {'usedPercent': 100, 'resetsAt': secondary, 'windowDurationMins': 10080}
    return {'rateLimits': bucket}


class Local:
    def __init__(self, api, peer):
        self.api = api
        self.peer = api.principal('Bearer ' + Path(peer['token_file']).read_text())
        self.messages = []

    def request(self, path, body):
        reply = self.api.dispatch('POST', path, copy.deepcopy(body), self.peer)
        self.messages.append((path, body, reply))
        return reply


class QuotaRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.now = 1000
        self.settings, self.policies = {}, {}
        self.peers = {}
        for node, accounts in [('origin', ['red', 'blue']), ('alternate', ['green']),
                               ('shared', ['red']), ('mixed', ['red', 'orange'])]:
            token = self.root / node
            token.write_text(uuid4().hex)
            token.chmod(0o600)
            governance = Governance(self.root / (node + '.sqlite'), POLICY, clock=lambda: self.now)
            config = dict(node_id=node, capabilities=['agent'], codex=dict(
                workspace='/unused', auth_home=node + '-home', egress_id='test-' + node),
                codex_accounts=[dict(auth_home=node + '-' + name, account_id=name) for name in accounts])
            self.settings[node], self.policies[node] = config, governance
            self.peers[node] = dict(role='worker', node=node, capabilities=['agent'], token_file=str(token),
                                    model_recovery=binding(governance, config, [SCOPE]))
        self.server = dict(database=str(self.root / 'authority.sqlite'), peers=list(self.peers.values()), port=0)
        self.install()
        FakeCodex.instances = []
        FakeCodex.quotas = {'origin-red': quota(1600, 2000), 'origin-blue': quota(3000)}
        self.task_id = self.create()

    def install(self):
        self.api = API(self.server)
        self.api.store.clock = lambda: self.now
        self.store = self.api.store

    def create(self, scope=SCOPE, required=None):
        return self.store.create_task('private task input', required or ['agent'],
            context={'governance': rating(rationale='private rationale'), 'session_scope': scope,
                     'unrelated': 'private context'})

    def worker(self, node='origin', http=None):
        config = self.settings[node]
        cls = make_worker(Worker, FakeCodex, self.policies[node], scopes=[SCOPE])
        return cls(config, client=http or Local(self.api, self.peers[node]))

    def row(self, task=None):
        with self.store.transaction() as db:
            return dict(db.execute('SELECT * FROM tasks WHERE id=?', (task or self.task_id,)).fetchone())

    def exhaust(self):
        self.assertTrue(self.worker().run_once())
        row = self.row()
        self.assertEqual(('waiting_backend', 2000, 1, 1),
                         (row['status'], row['deadline'], row['epoch'], row['attempts']))
        return row

    @staticmethod
    def claim(worker):
        worker.heartbeat()
        return worker.client.request('/v1/claim', {})['task']

    def test_deadline_survives_restart_and_claims_unrelated_work(self):
        original = self.exhaust()
        self.install()
        self.now = 1400
        worker = self.worker()
        self.assertFalse(worker.run_once())
        self.assertEqual({'requeued': 0}, self.store.retry_waiting())
        unrelated = self.create('unrelated')
        claimed = self.claim(worker)
        self.assertEqual(unrelated, claimed['id'])
        self.store.update_task(unrelated, 'origin', claimed['epoch'], status='completed')
        self.assertEqual(original, self.row())
        self.assertEqual(2, len(FakeCodex.instances))
        self.now = 1999
        self.assertFalse(worker.run_once())
        self.now = 2000
        FakeCodex.quotas['origin-red'] = None
        worker.current = self.claim(worker)
        self.assertEqual((self.task_id, 2, 2), tuple(worker.current[k] for k in ('id', 'epoch', 'attempts')))
        agent = worker.open_backend()
        self.assertEqual(('origin-red', 'high'), (agent.auth_home, agent.config['reasoning_effort']))
        self.assertEqual(3, len(FakeCodex.instances))
        self.assertEqual(1, sum(method == 'account/rateLimits/read' for method, _ in agent.calls))
        agent.close()

    def test_shared_account_cannot_escape_via_other_device_or_egress(self):
        original = self.exhaust()
        self.assertFalse(self.worker('shared').run_once())
        self.assertEqual(original, self.row())
        mixed = self.worker('mixed')
        mixed.current = self.claim(mixed)
        self.assertEqual(self.task_id, mixed.current['id'])
        agent = mixed.open_backend()
        self.assertEqual('mixed-orange', agent.auth_home)
        self.assertEqual(3, len(FakeCodex.instances))
        agent.close()
        with self.assertRaises(Conflict):
            self.store.update_task(self.task_id, 'origin', 1, status='completed')

    def test_alternate_uses_only_sanitized_probe_and_rechecks_egress(self):
        self.exhaust()
        other = self.worker('alternate')
        other.current = self.claim(other)
        self.assertEqual(self.task_id, other.current['id'])
        self.assertEqual(['origin-red', 'origin-blue'], [a.auth_home for a in FakeCodex.instances])
        check = json.dumps(other.client.messages[0][2]['model_checks'])
        for private in ('private task', 'private context', 'private rationale', 'origin-red', 'account_id',
                        'auth_home', 'backend_candidates', 'task_governance', 'token_file', 'input'):
            self.assertNotIn(private, check)
        other.config['codex']['egress_id'] = 'unexpected-route'
        with self.assertRaisesRegex(ValueError, 'binding_changed'):
            other.open_backend()
        self.assertEqual(2, len(FakeCodex.instances))

    def test_stale_or_wrong_policy_and_egress_do_not_consume_a_claim(self):
        original = self.exhaust()
        worker = self.worker('alternate')
        worker.heartbeat()
        self.now += 16
        self.assertIsNone(self.store.claim('alternate'))
        worker.config['codex']['egress_id'] = 'unregistered'
        self.assertIsNone(self.claim(worker))
        worker.config['codex']['egress_id'] = 'test-alternate'
        self.policies['alternate'].policy_hash = 'f' * 64
        self.assertIsNone(self.claim(worker))
        self.assertEqual(original, self.row())

    def test_concurrent_eligible_peers_take_one_original_lease(self):
        self.exhaust()
        a, b = self.worker('alternate'), self.worker('mixed')
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = [c for c in pool.map(self.claim, [a, b]) if c]
        self.assertEqual([(self.task_id, 2, 2)], [(c['id'], c['epoch'], c['attempts']) for c in claims])

    def test_pause_and_scope_still_fence_eligible_alternative(self):
        self.exhaust()
        alternate = self.worker('alternate')
        alternate.heartbeat()
        self.store.control_task(self.task_id, 'pause')
        self.assertIsNone(self.store.claim('alternate'))
        self.store.control_task(self.task_id, 'resume')
        self.assertIsNone(self.store.claim('alternate'))  # old offer fenced by epoch
        self.assertIsNone(self.claim(self.worker('shared')))
        self.peers['alternate']['model_recovery']['scopes'] = ['other']
        self.install()
        self.assertIsNone(self.claim(self.worker('alternate')))
        self.assertEqual(1, self.row()['attempts'])

    def test_uninstalled_and_unconfirmed_retain_static_backoff(self):
        self.peers['origin'].pop('model_recovery')
        self.install()
        self.assertTrue(self.worker().run_once())
        self.assertEqual(1060, self.row()['deadline'])
        self.assertIsNone(self.claim(self.worker('alternate')))
        self.now = 1060
        self.assertEqual(self.task_id, self.claim(self.worker('alternate'))['id'])

    def test_unknown_start_cannot_become_auto_retry(self):
        worker = self.worker()
        worker.current = self.claim(worker)
        with self.assertRaisesRegex(ValueError, 'usage_limit_exceeded'):
            worker.open_backend()
        cp = {'runtime_failure': {'phase': 'native_start', 'attempt_epoch': 1,
                                  'native_start_attempted': True, 'outcome': 'unknown'}}
        self.store.update_task(self.task_id, 'origin', 1, checkpoint=cp, status='waiting_backend')
        self.assertEqual('needs_review', self.row()['status'])
        self.now += 5000
        self.assertEqual({'requeued': 0}, self.store.retry_waiting())
        self.assertIsNone(self.claim(self.worker('alternate')))

    def test_credential_or_worker_aliases_cannot_authorize_recovery(self):
        for override in ({'role': 'viewer', 'node': 'x'}, {'token_file': self.peers['mixed']['token_file']}):
            peer = dict(self.peers['origin'], **override)
            peer.pop('model_recovery')
            peers = self.server['peers'] + [peer]
            with self.assertRaisesRegex(ValueError, 'ambiguous_model_recovery_worker'):
                API(dict(self.server, peers=peers))

    def test_mixed_node_reexhaustion_respects_every_unexpired_bucket(self):
        self.exhaust()
        FakeCodex.quotas['mixed-orange'] = quota(2300)
        self.assertTrue(self.worker('mixed').run_once())
        row = self.row()
        self.assertEqual(('waiting_backend', 2000, 2), (row['status'], row['deadline'], row['attempts']))
        self.now = 1800
        self.assertFalse(self.worker('mixed').run_once())
        self.assertFalse(self.worker('shared').run_once())
        self.assertEqual(3, len(FakeCodex.instances))
        self.now = 2000
        FakeCodex.quotas['origin-red'] = quota(4400)
        self.assertTrue(self.worker().run_once())
        self.assertEqual(2300, self.row()['deadline'])
        self.assertEqual(4, len(FakeCodex.instances))
        self.now = 2300
        FakeCodex.quotas['mixed-orange'] = None
        mixed = self.worker('mixed')
        mixed.current = self.claim(mixed)
        agent = mixed.open_backend()
        self.assertEqual('mixed-orange', agent.auth_home)
        agent.close()
        self.assertEqual((4, 4), (self.row()['epoch'], self.row()['attempts']))

    def test_expired_alternate_lease_never_reopens_a_held_account(self):
        self.exhaust()
        original = self.claim(self.worker('alternate'))
        self.now += 91
        self.assertIsNone(self.claim(self.worker('shared')))
        self.assertEqual(2, self.row()['attempts'])
        takeover = self.claim(self.worker('mixed'))
        self.assertEqual((original['id'], 3), (takeover['id'], takeover['epoch']))
        self.assertEqual(1, len(takeover['model_retry']['route_keys']))

    def test_missing_migration_artifact_blocks_an_unrelated_home(self):
        self.exhaust()
        with self.store.transaction() as db:
            checkpoint = json.loads(db.execute('SELECT checkpoint FROM tasks WHERE id=?',
                                               (self.task_id,)).fetchone()[0])
            checkpoint.update(thread_id='synthetic-thread', codex_node='origin',
                              codex_auth_home='origin-red', harness='codex')
            db.execute('UPDATE tasks SET checkpoint=? WHERE id=?', (json.dumps(checkpoint), self.task_id))
        other = self.worker('alternate')
        self.assertIsNone(self.claim(other))
        self.assertEqual(1, self.row()['attempts'])
        self.assertNotIn('synthetic-thread', str(other.client.messages))

    def test_readiness_endpoint_failure_does_not_block_unrelated_work(self):
        self.exhaust()
        alternate = self.worker('alternate')
        free = self.create('unrelated')
        request = alternate.client.request

        def unavailable(path, body):
            if path == '/v1/model/ready':
                raise OSError('synthetic lost advice')
            return request(path, body)
        alternate.client.request = unavailable
        self.assertEqual(free, self.claim(alternate)['id'])
        self.assertEqual(1, self.row()['attempts'])

    def test_last_reset_is_due_for_recheck_and_not_a_generic_worker_grant(self):
        self.exhaust()
        self.now = 3100
        self.store.heartbeat('legacy', ['agent'])
        self.assertIsNone(self.store.claim('legacy'))
        other = self.worker('alternate')
        other.config['codex']['egress_id'] = 'other-network'
        self.assertIsNone(self.claim(other))
        self.assertEqual(1, self.row()['attempts'])
        other.config['codex']['egress_id'] = 'test-alternate'
        approved = self.claim(other)
        self.assertEqual((self.task_id, 2), (approved['id'], approved['epoch']))
        self.store.update_task(self.task_id, 'alternate', 2, status='completed')
        self.assertIsNone(self.store.get('amita.model-quota:' + self.task_id))

    def test_untrusted_reset_observation_keeps_legacy_deadline(self):
        FakeCodex.quotas = {'origin-red': quota(10**10), 'origin-blue': quota(10**10)}
        self.assertTrue(self.worker().run_once())
        self.assertEqual(1060, self.row()['deadline'])
        self.assertIsNone(self.store.get('amita.model-quota:' + self.task_id))

    def test_loopback_worker_admission_and_takeover(self):
        ready = Queue()

        def started(server, api, channel):
            api.store.clock = lambda: self.now
            ready.put(server)

        thread = threading.Thread(target=serve, args=(self.server, started), daemon=True)
        thread.start()
        server = ready.get(timeout=5)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        url = 'http://127.0.0.1:' + str(server.server_port)

        def client(node):
            return self.worker(node, Client(dict(control_url=url, token_file=self.peers[node]['token_file'])))

        self.assertTrue(client('origin').run_once())
        self.assertFalse(client('shared').run_once())
        alternate = client('alternate')
        alternate.current = self.claim(alternate)
        self.assertEqual((self.task_id, 2), (alternate.current['id'], alternate.current['epoch']))
        alternate.open_backend().close()
        self.assertEqual(3, len(FakeCodex.instances))

    def test_account_wait_survives_origin_removal_and_binding_change(self):
        self.exhaust()
        self.now += 50
        self.peers['origin']['model_recovery']['scopes'].append('leader:other')
        self.install()
        self.assertIsNone(self.claim(self.worker('shared')))
        self.server['peers'].remove(self.peers['origin'])
        self.install()
        self.assertIsNone(self.claim(self.worker('shared')))
        self.assertEqual({'requeued': 0}, self.store.retry_waiting())
        self.assertEqual(1, self.row()['attempts'])
        self.assertEqual(1, len(self.claim(self.worker('mixed'))['model_retry']['route_keys']))
