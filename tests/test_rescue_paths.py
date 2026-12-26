from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from assistant_mesh.device_query import device_query_rpc, query_request
from assistant_mesh.networking import Network
from assistant_mesh.rescue_paths import RescuePaths
from assistant_mesh.store import Conflict, Store


class RescuePathTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = 1000
        self.store = Store(Path(directory.name) / 'local.sqlite', lambda: self.now)
        self.store.set('test:node', dict(node_id='laptop', generation=1, active=True))
        self.member = ('laptop', 1)
        self.paths = RescuePaths(self.store, self.guard)
        self.paths.discover(*self.member, 'cable', 'usb')
        self.paths.discover(*self.member, 'lan', 'wifi')

    def guard(self, db, node_id, generation):
        record = self.store._meta(db, 'test:node')
        if not record['active'] or (record['node_id'], record['generation']) != (node_id, generation):
            raise PermissionError('inactive_or_stale')
        return record

    def observe(self, path, **measurements):
        return self.paths.observe(*self.member, path, authenticated_node='laptop',
                                  capabilities=['device.query'], **measurements)

    def test_candidate_and_ping_cannot_route_work_or_grant_capabilities(self):
        self.assertIsNone(self.paths.select(*self.member, 'device.query'))
        with self.assertRaises(Conflict):
            self.paths.discover(*self.member, 'lan', 'usb')
        with self.assertRaises(ValueError):
            self.paths.discover(*self.member, 'https://example.invalid', 'wifi')
        ping = self.paths.observe(*self.member, 'lan', authenticated_node='laptop')
        self.assertEqual('authenticated', ping['state'])
        with self.store.transaction() as db:
            with self.assertRaises(PermissionError):
                self.paths.require(db, *self.member, 'lan', 'shell')
        seen = self.observe('lan')
        self.assertEqual('verified', seen['state'])
        self.assertIsNone(self.paths.select(*self.member, 'shell'))
        with self.assertRaises(PermissionError):
            self.paths.observe(*self.member, 'lan', authenticated_node='different')
        self.assertIsNone(self.paths.select(*self.member, 'device.query'))
        self.assertEqual('unreachable', self.paths.status(*self.member)['paths'][1]['state'])

    def test_payload_aware_selection_fallback_and_independent_original_network(self):
        net = Network(self.store, 'origin')
        net.observe_link('laptop', 'execution', ok=True, hello={'node': 'laptop'})
        before = net.links()
        self.observe('cable', latency_ms=1, throughput_bps=1024)
        self.observe('lan', latency_ms=20, throughput_bps=10000000)
        with self.store.transaction() as db:
            self.assertEqual('cable', self.paths.select(*self.member, 'device.query', db=db)['path_id'])
            self.assertEqual('lan', self.paths.select(*self.member, 'device.query', db=db,
                                                       bytes_to_send=1024 * 1024)['path_id'])
        self.paths.failed(*self.member, 'cable')
        self.assertEqual('connected', self.paths.status(*self.member)['mode'])
        self.assertEqual('lan', self.paths.select(*self.member, 'device.query')['path_id'])
        self.assertEqual(before, net.links())
        self.assertEqual(0.5, self.paths.status(*self.member)['paths'][0]['stability'])

    def test_all_links_lost_window_survives_restart_and_rediscovery(self):
        self.observe('cable', ttl=10)
        self.observe('lan', ttl=60)
        self.now += 12
        self.assertEqual('connected', self.paths.status(*self.member)['mode'])
        self.now += 60
        self.paths = RescuePaths(Store(self.store.path, lambda: self.now), self.guard)
        lost = self.paths.status(*self.member)
        self.assertEqual(('probing', 1060, 8260), (lost['mode'], lost['lost_at'], lost['probe_until']))
        self.assertIsNone(self.paths.select(*self.member, 'device.query'))
        self.now = 8259
        self.paths.failed(*self.member, 'lan')
        self.paths.discover(*self.member, 'new-address', 'relay')
        self.now = 8260
        self.assertEqual('passive', self.paths.status(*self.member)['mode'])
        probe = Mock()
        self.assertIsNone(self.paths.probe_once(*self.member, probe))
        probe.assert_not_called()
        self.assertTrue(self.store.get('test:node')['active'])
        self.observe('new-address')
        online = self.paths.status(*self.member)
        self.assertEqual(('connected', None), (online['mode'], online['lost_at']))
        self.assertEqual('new-address', self.paths.select(*self.member, 'device.query')['path_id'])
        self.now += 1
        self.paths.failed(*self.member, 'new-address')
        self.assertEqual(self.now + 7200, self.paths.status(*self.member)['probe_until'])

    def test_window_counts_from_last_link_loss_not_configuration_or_failure_retries(self):
        self.observe('cable')
        self.now += 1
        self.paths.failed(*self.member, 'cable')
        self.now += 4
        self.paths.set_probe_window(*self.member, 6)
        self.assertEqual(1007, self.paths.status(*self.member)['probe_until'])
        self.paths.failed(*self.member, 'cable')
        self.now = 1007
        self.assertIsNone(self.paths.claim_probe(*self.member))
        self.paths.set_probe_window(*self.member, 0)
        self.observe('lan')
        self.assertEqual('connected', self.paths.status(*self.member)['mode'])
        for invalid in (True, -1, '0', float('nan'), float('inf')):
            with self.assertRaises(ValueError):
                self.paths.set_probe_window(*self.member, invalid)
            with self.assertRaises(ValueError):
                self.observe('lan', ttl=invalid)
        self.paths.failed(*self.member, 'lan')
        self.assertIsNone(self.paths.claim_probe(*self.member))

    def test_concurrent_claims_backoff_and_stale_probe_callbacks(self):
        self.observe('lan', ttl=500)
        with ThreadPoolExecutor(max_workers=4) as pool:
            claims = list(pool.map(lambda _: self.paths.claim_probe(*self.member), range(4)))
        self.assertEqual(['cable'], [p['path_id'] for p in claims if p is not None])
        claim = next(p['claim'] for p in claims if p is not None)
        self.now += 30
        with self.assertRaises(Conflict):
            self.observe('cable', claim=claim)
        probe = Mock(side_effect=TimeoutError())
        retry = self.paths.probe_once(*self.member, probe)
        self.assertEqual(1, retry['failures'])
        self.assertIsNone(RescuePaths(self.store, self.guard).claim_probe(*self.member))
        self.now = retry['retry_at']
        again = self.paths.probe_once(*self.member, probe)
        self.assertGreaterEqual(again['retry_at'] - self.now, 4)
        self.now = again['retry_at']

        def delayed(_):
            # A fresh, authenticated inbound event wins over a delayed failure.
            self.observe('cable')
            raise OSError('connection closed')

        with self.assertRaisesRegex(Conflict, 'stale_rescue_probe'):
            self.paths.probe_once(*self.member, delayed)
        self.assertTrue(self.paths.status(*self.member)['paths'][0]['authenticated'])

    def test_withdrawal_during_probe_blocks_callback_and_new_generation_has_no_old_routes(self):
        def withdraw(_):
            self.store.set('test:node', dict(node_id='laptop', generation=2, active=False))
            return dict(authenticated_node='laptop', capabilities=['shell'])

        with self.assertRaises(PermissionError):
            self.paths.probe_once(*self.member, withdraw)
        probe = Mock()
        with self.assertRaises(PermissionError):
            self.paths.probe_once(*self.member, probe)
        probe.assert_not_called()
        self.store.set('test:node', dict(node_id='laptop', generation=2, active=True))
        with self.assertRaises(PermissionError):
            self.observe('cable')
        self.assertEqual([], self.paths.status('laptop', 2)['paths'])
        self.assertIsNone(self.paths.select('laptop', 2, 'shell'))

    def test_release_requires_an_independent_completion_and_exact_original_readback(self):
        # Use the target's actual device RPC and execution journal. A lost
        # status read is not permission to submit another operation.
        remote = Network(Store(Path(self.store.path).with_name('peer.db')), 'laptop')
        actor = {'role': 'agent_peer', 'node': 'phone', 'capabilities': ['device.query']}
        op = 'a' * 32
        self.observe('cable')
        self.observe('lan')
        args = (*self.member, 'cable', 'lan', 'device.query', op)

        def read(path, capability, operation):
            self.assertEqual(('lan', 'device.query', op), (path['path_id'], capability, operation))
            return device_query_rpc(remote, query_request('phone', 'laptop', operation, 'battery', True), actor)

        with self.assertRaises(Conflict):
            self.paths.release(*args, read_receipt=read)
        with patch('assistant_mesh.device_query.batteries', return_value={'batteries': []}) as sample:
            request = query_request('phone', 'laptop', op, 'battery', False)
            completed = device_query_rpc(remote, request, actor)
            self.paths.record_receipt(*self.member, 'lan', 'device.query', op, completed)
            with self.assertRaises(Conflict):
                self.paths.record_receipt(*self.member, 'cable', 'device.query', op, completed)
            for bad in (dict(completed, state='unknown'), dict(completed, operation_id='b' * 32),
                        dict(completed, node_id='other'), dict(completed, source_node_id='other'),
                        dict(completed, sample=dict(completed['sample'], value={'batteries': [1]}))):
                with self.assertRaises(ValueError):
                    self.paths.release(*args, read_receipt=lambda *_: bad)
            self.assertEqual('verified', self.paths.status(*self.member)['paths'][0]['state'])
            retired = self.paths.release(*args, read_receipt=read)
            self.assertEqual(('released', 'lan'), (retired['state'], retired['released_to']))
            self.assertEqual(1, sample.call_count)
        with self.assertRaises(Conflict):
            self.observe('cable')
        self.now += 40
        self.assertEqual('lan', self.paths.claim_probe(*self.member)['path_id'])

    def test_release_rechecks_generation_and_path_after_io(self):
        self.observe('cable')
        self.paths.observe(*self.member, 'lan', authenticated_node='laptop', capabilities=['shell'])
        receipt = dict(node_id='laptop', path_id='lan', operation_id='op', state='finished', capability='shell')
        self.paths.record_receipt(*self.member, 'lan', 'shell', 'op', receipt)
        args = (*self.member, 'cable', 'lan', 'shell', 'op')
        with self.assertRaisesRegex(Conflict, 'original_capability'):
            self.paths.release(*args, read_receipt=lambda *_: receipt)
        self.paths.observe(*self.member, 'cable', authenticated_node='laptop', capabilities=['shell', 'device.query'])
        with self.assertRaises(ValueError):
            self.paths.release(*args, read_receipt=lambda *_: dict(receipt, path_id='cable'))

        def disconnected(*_):
            self.paths.failed(*self.member, 'lan')
            return receipt

        with self.assertRaises(Conflict):
            self.paths.release(*args, read_receipt=disconnected)
        self.assertEqual('cable', self.paths.select(*self.member, 'device.query')['path_id'])
        self.paths.observe(*self.member, 'lan', authenticated_node='laptop', capabilities=['shell'])
        with self.assertRaises(Conflict):
            self.paths.release(*args, read_receipt=lambda *_: receipt)

    def test_probe_observer_never_supplies_claim_or_member_identity(self):
        def verified(path):
            self.assertEqual('cable', path['path_id'])
            return dict(authenticated_node='laptop', capabilities=['device.query'], ttl=60, latency_ms=1)

        self.assertEqual('verified', self.paths.probe_once(*self.member, verified)['state'])
        with self.assertRaisesRegex(ValueError, 'invalid_rescue_probe'):
            self.paths.probe_once(*self.member, lambda _: dict(authenticated_node='laptop', claim=1))
        self.assertEqual('unreachable', self.paths.status(*self.member)['paths'][1]['state'])
        self.now += 10
        with self.assertRaisesRegex(PermissionError, 'identity_mismatch'):
            self.paths.probe_once(*self.member, lambda _: dict(authenticated_node='wrong'))
        self.assertEqual('cable', self.paths.select(*self.member, 'device.query')['path_id'])

    def test_release_cannot_commit_if_access_was_revoked_during_status_read(self):
        for path in ('cable', 'lan'):
            self.paths.observe(*self.member, path, authenticated_node='laptop', capabilities=['shell'])
        receipt = dict(node_id='laptop', path_id='lan', operation_id='op', state='finished', capability='shell')
        self.paths.record_receipt(*self.member, 'lan', 'shell', 'op', receipt)

        def revoked(*_):
            self.store.set('test:node', dict(node_id='laptop', generation=1, active=False))
            return receipt

        with self.assertRaises(PermissionError):
            self.paths.release(*self.member, 'cable', 'lan', 'shell', 'op', read_receipt=revoked)
        self.store.set('test:node', dict(node_id='laptop', generation=1, active=True))
        self.assertEqual('verified', self.paths.status(*self.member)['paths'][0]['state'])
