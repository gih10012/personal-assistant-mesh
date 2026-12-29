"""Only isolated ledgers, disposable loopback servers and synthetic transports."""
from concurrent.futures import ThreadPoolExecutor
from http.client import IncompleteRead
import json
from pathlib import Path
from queue import Queue
import tempfile
import threading
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from uuid import uuid4

from assistant_mesh.config import private_json
from assistant_mesh.device_query import device_query_rpc, transmit_query
from assistant_mesh.networking import Network
from assistant_mesh.node import Node
from assistant_mesh.rescue_operations import RescueOperations
from assistant_mesh.server import API, serve
from assistant_mesh.store import Conflict, Store
from assistant_mesh.worker import Worker
from tests.test_rescue_members import INVITE, OWNER, decision, publication


OP = 'a' * 32
QUERY = dict(node_id='peer', generation=1, operation_id=OP, query='disk')
SOURCE = dict(role='agent_peer', node='authority', capabilities=['device.query'])
WORKER = dict(role='worker', node='helper', capabilities=['rescue.use'], rescue_nodes=['peer'])
SUCCESSOR = dict(WORKER, node='next')
HANDOFF = dict(node_id='peer', generation=1, query='disk')


class RescueOperationsTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = 1000
        self.config = dict(database=str(self.root / 'local'), node_id='authority', peers=[],
                           rescue=dict(owner_binding='owner', mesh_id='mesh'),
                           rescue_routes={'peer': {'generation': 1, 'paths': {
                               'usb': {'kind': 'usb', 'control': '/private/usb'},
                               'near': {'kind': 'wifi', 'control': '/private/wifi'}}}})
        self.api = API(self.config)
        self.api.store.clock = lambda: self.now
        self.calls, self.members = self.api.rescue_calls, self.api.rescue
        self.target = Network(Store(self.root / 'target'), 'peer')
        self.events = []
        token = self.root / 'test-token'
        token.write_text(uuid4().hex)
        token.chmod(0o600)
        self.bindings = {
            '/private/usb': {'control_url': 'http://127.0.0.1:8366', 'token_file': str(token)},
            '/private/wifi': {'control_url': 'http://127.0.0.1:8444', 'token_file': str(token)}}

        def read(path):
            # Keep real loopback client files visible to the binding check.
            return self.bindings[path] if path in self.bindings else private_json(path)
        for module in ('rescue_operations', 'device_query'):
            reader = patch('assistant_mesh.' + module + '.private_json', side_effect=read)
            reader.start()
            self.addCleanup(reader.stop)

    def enroll(self, capability='device.query', action='disk'):
        args = dict(capability_id=capability, action=action)
        self.command('invite', dict(INVITE, **args))
        self.members.register(publication(**args), decision(**args))
        self.command('grant', dict(node_id='peer', version=2, request_id='grant', expires_at=1090, **args))
        for name, kind in [('usb', 'usb'), ('near', 'wifi')]:
            self.calls.paths.discover('peer', 1, name, kind)
            self.calls.paths.observe('peer', 1, name, authenticated_node='peer',
                                     capabilities=[capability], latency_ms=2 if name == 'usb' else 8)

    def command(self, action, args, peer=OWNER, **kwargs):
        return self.api.dispatch('POST', '/v1/mesh/rescue', dict(action=action, arguments=args, **kwargs), peer)

    def transmit(self, request, link, endpoint, **kwargs):
        self.events.append((endpoint, request['status_only']))
        with patch('assistant_mesh.device_query.disk_usage', return_value={'available_bytes': 4}):
            return device_query_rpc(self.target, request, SOURCE)

    def lease(self, worker, *, create=False):
        store, node = self.api.store, worker['node']
        store.heartbeat(node, ['rescue.use'])
        if create:
            store.create_task('device status', ['rescue.use'], context={'session_scope': node})
        task = store.claim(node)
        return dict(peer=worker, task_id=task['id'], epoch=task['epoch'])

    def drop_reply(self, *args, **kwargs):
        self.transmit(*args, **kwargs)
        raise TimeoutError

    def test_handoff_filters_by_live_task_peer_action_and_grant(self):
        self.enroll()
        original = self.lease(WORKER, create=True)
        unrelated = self.lease(SUCCESSOR, create=True)
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=self.drop_reply):
            self.command('query', QUERY, **original)
            self.command('query', dict(QUERY, operation_id='b'*32), **unrelated)
            self.calls.paths.observe('peer', 1, 'usb', authenticated_node='peer', capabilities=['device.query'])
            self.command('query', dict(QUERY, operation_id='c'*32))
        with patch('assistant_mesh.rescue_operations.transmit_query') as transmit:
            self.assertEqual(self.command('handoff', HANDOFF, **original),
                             dict(HANDOFF, pending=[OP], latest_finished=None, automatic_retry=False))
            self.assertEqual(self.command('handoff', HANDOFF, **unrelated)['pending'], ['b'*32])
            for op in ('b'*32, 'c'*32):
                with self.assertRaises(Conflict):
                    self.command('query', dict(QUERY, operation_id=op, status_only=True), **original)
            for invalid in ({}, dict(original, epoch=True), dict(original, epoch=2),
                            dict(original, peer=SUCCESSOR), dict(original, peer=dict(WORKER, rescue_nodes=[])),
                            dict(original, peer=dict(WORKER, capabilities=['rescue.manage']))):
                with self.assertRaises(PermissionError):
                    self.command('handoff', HANDOFF, **invalid)
            for invalid in (dict(HANDOFF, query='battery'), dict(HANDOFF, generation=2)):
                with self.assertRaises(PermissionError):
                    self.command('handoff', invalid, **original)
            with self.assertRaises(ValueError):
                self.command('handoff', dict(HANDOFF, task_id=unrelated['task_id']), **original)
            self.now = 1090
            new = self.lease(SUCCESSOR)
            with self.assertRaisesRegex(PermissionError, 'capability_not_granted'):
                self.command('handoff', HANDOFF, **new)
            transmit.assert_not_called()

    def test_late_completion_settles_original_without_disclosing_to_expired_worker(self):
        self.enroll()
        original = self.lease(WORKER, create=True)
        self.command('grant', dict(node_id='peer', version=3, request_id='extend', expires_at=1099,
                                   capability_id='device.query', action='disk'))
        sent, deliver = threading.Event(), threading.Event()

        def disconnect(*args, **kwargs):
            result = self.transmit(*args, **kwargs)
            sent.set()
            if not deliver.wait(5):
                raise TimeoutError
            return result
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=disconnect) as tx:
            with ThreadPoolExecutor(max_workers=1) as pool:
                late = pool.submit(self.command, 'query', QUERY, **original)
                try:
                    self.assertTrue(sent.wait(5))
                    self.now = 1091
                    successor = self.lease(SUCCESSOR)
                    self.assertEqual(self.command('handoff', HANDOFF, **successor)['pending'], [OP])
                    blocked = self.command('query', dict(QUERY, operation_id='b'*32), **successor)
                    self.assertEqual(blocked['reason'], 'rescue_original_query_pending')
                finally:
                    deliver.set()
                with self.assertRaisesRegex(PermissionError, 'response_not_authorized'):
                    late.result(timeout=5)
            with self.assertRaises(PermissionError):
                self.command('handoff', HANDOFF, **original)
            with self.assertRaises(Conflict):
                self.command('query', QUERY, **successor)
            self.api = API(self.config)
            self.api.store.clock = lambda: self.now
            self.assertEqual(self.command('handoff', HANDOFF, **successor),
                             dict(HANDOFF, pending=[], latest_finished=OP, automatic_retry=False))
            result = self.command('query', dict(QUERY, status_only=True), **successor)
            self.assertEqual(result['state'], 'finished')
            self.assertEqual(result['actor']['node'], 'helper')
            self.assertEqual(result['actor']['epoch'], original['epoch'])
            self.assertEqual(self.calls.operation('peer', 'b'*32)['state'], 'missing')
            tx.assert_called_once()

    def adopt_pending(self, worker=SUCCESSOR):
        self.enroll()
        first = self.lease(WORKER, create=True)
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=self.drop_reply):
            self.command('query', QUERY, **first)
        self.api.store.update_task(first['task_id'], 'helper', first['epoch'], status='continuing')
        self.now += 31
        self.calls.paths.observe('peer', 1, 'near', authenticated_node='peer', capabilities=['device.query'])
        return self.lease(worker)

    def test_same_node_new_epoch_is_also_a_read_only_successor(self):
        new = self.adopt_pending(WORKER)
        with self.assertRaises(Conflict):
            self.command('query', QUERY, **new)
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=self.transmit):
            result = self.command('query', dict(QUERY, status_only=True), **new)
        self.assertEqual(result['actor']['epoch'], new['epoch'] - 1)
        self.assertEqual([event[1] for event in self.events], [False, True])

    def test_handoff_drain_only_settles_the_original_query(self):
        new = self.adopt_pending()
        self.command('drain', dict(node_id='peer', version=3, request_id='drain'))
        self.assertEqual(self.command('handoff', HANDOFF, **new)['pending'], [OP])
        with self.assertRaises(PermissionError):
            self.command('query', dict(QUERY, operation_id='d'*32), **new)
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=self.transmit):
            result = self.command('query', dict(QUERY, status_only=True), **new)
        self.assertEqual(result['state'], 'finished')
        self.assertEqual(self.members.inspect('peer')['state'], 'paused')
        self.assertEqual([event[1] for event in self.events], [False, True])
        with self.assertRaises(PermissionError):
            self.command('handoff', HANDOFF, **new)

    def test_handoff_revoke_in_flight_keeps_only_original_operator_receipt(self):
        new = self.adopt_pending()

        def revoke(*args, **kwargs):
            result = self.transmit(*args, **kwargs)
            self.command('revoke', dict(request_id='stop', node_id='peer', version=3))
            return result
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=revoke):
            with self.assertRaisesRegex(PermissionError, 'response_not_authorized'):
                self.command('query', dict(QUERY, status_only=True), **new)
        with self.assertRaises(PermissionError):
            self.command('handoff', HANDOFF, **new)
        self.assertEqual(self.calls.operation('peer', OP)['state'], 'finished')
        self.assertEqual(self.members.inspect('peer')['state'], 'revoked')
        self.assertEqual([event[1] for event in self.events], [False, True])

    def test_missing_at_target_and_rejoin_cannot_replay_an_unsettled_task(self):
        self.enroll()
        first = self.lease(WORKER, create=True)
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=TimeoutError):
            self.command('query', QUERY, **first)
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=self.transmit):
            result = self.command('query', dict(QUERY, status_only=True), **first)
        self.assertEqual((result['state'], result['observation']), ('unknown', 'missing'))
        self.command('leave', dict(request_id='exit', node_id='peer', version=3))
        self.command('invite', dict(INVITE, request_id='new', version=4, operation_id='check-2'))
        self.members.register(publication(operation_id='check-2'), decision(operation_id='check-2'))
        self.command('grant', dict(node_id='peer', version=6, request_id='fresh', expires_at=1090,
                                   capability_id='device.query', action='disk'))
        with patch('assistant_mesh.rescue_operations.transmit_query') as send:
            with self.assertRaises(PermissionError):
                self.command('handoff', HANDOFF, **first)
            self.assertEqual(self.command('handoff', dict(HANDOFF, generation=2), **first)['pending'], [])
            with self.assertRaises(Conflict):
                self.command('query', dict(QUERY, generation=2, status_only=True), **first)
            fresh = self.command('query', dict(QUERY, generation=2, operation_id='d'*32), **first)
            self.assertEqual(fresh['reason'], 'rescue_previous_generation_pending')
            send.assert_not_called()
        self.assertEqual(self.members.inspect('peer')['previous_in_flight'], [OP])
        self.assertEqual(self.command('drain', dict(request_id='drain', node_id='peer', version=7))['state'],
                         'paused')

    def test_unknown_native_work_cannot_be_resumed_by_handoff(self):
        self.enroll()
        first = self.lease(WORKER, create=True)
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=TimeoutError):
            self.command('query', QUERY, **first)
        store = self.api.store
        store.update_task(first['task_id'], 'helper', first['epoch'], checkpoint={'side_effect_started': True})
        self.now += 91
        store.heartbeat('next', ['rescue.use'])
        self.assertIsNone(store.claim('next'))
        with store.transaction() as db:
            state = db.execute('SELECT status FROM tasks WHERE id=?', (first['task_id'],)).fetchone()[0]
        self.assertEqual(state, 'needs_review')
        with self.assertRaisesRegex(PermissionError, 'original_lease_required'):
            self.command('handoff', HANDOFF, **dict(first, peer=SUCCESSOR, epoch=first['epoch'] + 1))
        self.assertEqual(self.calls.operation('peer', OP)['state'], 'unknown')

    def test_changed_control_binding_invalidates_claim_and_skips_bad_endpoint(self):
        self.enroll()
        self.now += 16
        paths = self.calls.paths
        pending = paths.claim_probe('peer', 1, allowed_paths={'usb'})
        self.bindings['/private/usb']['control_url'] = 'http://127.0.0.1:9001'
        with self.assertRaisesRegex(Conflict, 'stale_rescue_probe'):
            paths.observe('peer', 1, 'usb', authenticated_node='peer', capabilities=['device.query'],
                          claim=pending['claim'])
        self.assertEqual(paths.select('peer', 1, 'device.query')['path_id'], 'near')
        self.bindings['/private/usb'] = {'control_url': None}
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=self.transmit):
            self.assertEqual(self.command('query', QUERY)['path_id'], 'near')
        self.assertEqual(self.events, [('/private/wifi', False)])

    def test_material_change_loses_evidence_without_changing_the_alias(self):
        self.enroll()
        token = Path(self.bindings['/private/usb']['token_file'])
        replacement = token.with_suffix('.new')
        replacement.write_text(uuid4().hex)
        replacement.chmod(0o600)
        replacement.replace(token)
        with patch('assistant_mesh.rescue_operations.transmit_query') as send:
            self.assertEqual(self.command('query', QUERY)['state'], 'not_submitted')
            send.assert_not_called()
        self.assertEqual(self.members.inspect('peer')['in_flight'], [])

    def test_endpoint_changed_during_client_setup_cannot_receive_reserved_query(self):
        self.enroll()
        client = Mock()

        def changed(config):
            self.bindings['/private/usb'] = dict(config, control_url='http://127.0.0.1:9002')
            return client

        with patch('assistant_mesh.worker.Client', side_effect=changed) as setup:
            self.assertEqual(self.command('query', QUERY)['state'], 'unknown')
            self.assertEqual(self.command('query', QUERY)['state'], 'unknown')
            setup.assert_called_once()
            client.request.assert_not_called()
        self.assertEqual(self.members.inspect('peer')['in_flight'], [OP])
        self.assertEqual(self.calls.paths.select('peer', 1, 'device.query')['path_id'], 'near')

    def test_revoked_or_expired_lease_during_setup_fences_transport(self):
        self.enroll()
        store = self.api.store
        store.heartbeat('helper', ['rescue.use'])
        store.create_task('check space', ['rescue.use'])
        task = store.claim('helper')
        client = Mock()

        def expire(config):
            store.update_task(task['id'], 'helper', task['epoch'], status='completed', result='done')
            return client

        def revoke(config):
            self.command('revoke', dict(node_id='peer', version=3, request_id='revoke'))
            return client

        with patch('assistant_mesh.worker.Client', side_effect=expire) as setup:
            result = self.command('query', QUERY, WORKER, task_id=task['id'], epoch=task['epoch'])
            self.assertEqual(result['state'], 'unknown')
            setup.assert_called_once()
        self.assertEqual(self.calls.paths.select('peer', 1, 'device.query')['path_id'], 'usb')
        with patch('assistant_mesh.worker.Client', side_effect=revoke) as setup:
            result = self.command('query', dict(QUERY, operation_id=uuid4().hex, path_id='near'))
            self.assertEqual(result['state'], 'unknown')
            setup.assert_called_once()
        client.request.assert_not_called()

    def test_same_endpoint_cannot_be_disguised_by_address_spelling(self):
        expected = RescueOperations._destination(dict(control='/private/usb'))
        for url in ('http://localhost:8366', 'http://[::ffff:127.0.0.1]:8366'):
            self.bindings['/private/wifi']['control_url'] = url
            self.assertEqual(expected, RescueOperations._destination(dict(control='/private/wifi')))
        near = dict(config='/private/config', address='0:0:0:0:0:0:0:1', port=8366)
        self.assertEqual(expected, RescueOperations._destination(dict(near=near)))

    def test_interrupted_http_body_is_unknown_and_never_submitted_again(self):
        self.enroll()
        with patch('assistant_mesh.worker.Client') as client:
            client.return_value.request.side_effect = IncompleteRead(b'')
            self.assertEqual(self.command('query', QUERY)['state'], 'unknown')
            self.assertEqual(self.command('query', QUERY)['state'], 'unknown')
            client.return_value.request.assert_called_once()
        self.assertEqual(self.calls.paths.select('peer', 1, 'device.query')['path_id'], 'near')

    def test_lost_reply_uses_alternate_path_only_to_read_original(self):
        self.enroll()

        def dropped(*args, **kwargs):
            self.transmit(*args, **kwargs)
            raise TimeoutError
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=dropped):
            self.assertEqual(self.command('query', QUERY)['state'], 'unknown')
        self.assertEqual(self.calls.paths.select('peer', 1, 'device.query')['path_id'], 'near')
        self.api = API(self.config)
        self.api.store.clock = lambda: self.now
        self.assertEqual(self.command('query', QUERY)['state'], 'unknown')
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=self.transmit):
            saved = self.command('query', dict(QUERY, status_only=True))
            self.assertEqual(saved['result']['sample']['value']['available_bytes'], 4)
            self.assertEqual(saved['path_id'], 'usb')
            self.assertEqual(self.command('query', QUERY), saved)
        self.assertEqual(self.events, [('/private/usb', False), ('/private/wifi', True)])
        self.assertEqual(self.members.inspect('peer')['in_flight'], [])
        with self.assertRaises(Conflict):
            self.command('release', dict(node_id='peer', generation=1, path_id='usb',
                                         replacement='near', operation_id=OP))
        with self.target.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM mesh_executions').fetchone()[0], 1)

    def test_replacement_requires_independent_operation_and_matching_read(self):
        self.enroll()
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=self.transmit):
            self.command('query', dict(QUERY, path_id='near'))
            result = self.command('release', dict(node_id='peer', generation=1, path_id='usb',
                                                   replacement='near', operation_id=OP))
        self.assertEqual(result['state'], 'released')
        self.assertEqual(self.events, [('/private/wifi', False), ('/private/wifi', True)])
        self.assertEqual(self.calls.paths.select('peer', 1, 'device.query')['path_id'], 'near')

    def test_no_route_does_not_reserve_or_dispatch_unknown(self):
        self.enroll()
        self.now += 35
        self.assertEqual(self.command('query', QUERY)['state'], 'not_submitted')
        self.assertEqual(self.command('query', dict(QUERY, status_only=True))['state'], 'missing')
        self.assertEqual(self.members.inspect('peer')['in_flight'], [])

    def test_revoke_while_call_runs_prevents_next_action_and_retains_completion(self):
        self.enroll()

        def revoke(*args, **kwargs):
            self.command('revoke', dict(node_id='peer', version=3, request_id='stop'))
            return self.transmit(*args, **kwargs)
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=revoke):
            original = self.command('query', QUERY)
            self.assertFalse(original['release_evidence'])
            for path in ('usb', 'near'):
                with self.assertRaises(PermissionError):
                    self.command('query', dict(QUERY, path_id=path, operation_id='c'*32))
        self.assertEqual(self.command('operation', dict(node_id='peer', operation_id=OP))['state'], 'finished')
        self.assertEqual(self.members.inspect('peer')['state'], 'revoked')
        self.assertEqual(len(self.events), 1)

    def test_worker_binds_actor_and_runtime_epoch(self):
        self.enroll()
        store = self.api.store
        store.heartbeat('helper', ['rescue.use'])
        store.create_task('check space', ['rescue.use'])
        task = store.claim('helper')
        client = Mock()
        client.request.side_effect = lambda path, payload: self.api.dispatch('POST', path, payload, WORKER)
        worker = Worker({'node_id': 'helper'}, client=client)
        worker.current = task
        tool = {'tool': 'mesh', 'arguments': {'action': 'rescue', 'arguments':
                {'action': 'query', 'arguments': QUERY}}}
        with patch.object(worker, 'tick'), patch('assistant_mesh.rescue_operations.transmit_query',
                                                side_effect=self.transmit):
            self.assertTrue(worker.on_tool(tool)['success'])
        args = dict(task_id=task['id'], epoch=task['epoch'])
        self.assertEqual(self.calls.operation('peer', OP)['actor']['epoch'], task['epoch'])
        with self.assertRaises(PermissionError):
            self.command('query', QUERY, dict(WORKER, rescue_nodes=[]), **args)
        with self.assertRaises(ValueError):
            self.command('query', dict(QUERY, actor='operator'), WORKER, **args)
        store.update_task(task['id'], 'helper', task['epoch'], status='completed', result='ok')
        with self.assertRaises(PermissionError):
            self.command('query', QUERY, WORKER, **args)

    def test_ssh_timeout_persists_original_and_never_replays(self):
        self.enroll('shell', 'space')
        policy = dict(enabled=True, node_id='peer', generation=1, path_id='usb', ssh_alias='approved',
                      commands={'space': ['df', '-h']})
        with patch('assistant_mesh.networking.subprocess.Popen') as launch:
            launch.return_value.returncode = 255
            self.assertEqual(self.calls.shell('peer', 1, 'usb', OP, 'space', policy=policy)['state'], 'unknown')
            self.calls.paths.failed('peer', 1, 'usb')
            other = dict(policy, path_id='near')
            saved = self.calls.shell('peer', 1, 'near', OP, 'space', policy=other)
            self.assertEqual((saved['state'], saved['path_id']), ('unknown', 'usb'))
            self.assertEqual(launch.call_count, 1)
            self.assertIn('StrictHostKeyChecking=yes', launch.call_args.args[0])
            with self.assertRaises(Conflict):
                self.calls.shell('peer', 1, 'near', OP, 'space', policy=dict(other, commands={'space': ['other']}))
        with self.assertRaises(ValueError):
            self.command('shell', {'node_id': 'peer', 'argv': ['x']})

    def test_probe_read_has_no_effect_and_rejects_foreign_response(self):
        self.enroll()
        self.now += 31
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=self.transmit):
            self.command('probe', dict(node_id='peer', generation=1))
        self.assertTrue(self.events[0][1])
        with self.target.store.transaction() as db:
            self.assertFalse(db.execute('SELECT * FROM mesh_executions').fetchone())
        with patch('assistant_mesh.worker.Client') as client:
            client.return_value.request.return_value = {'state': 'finished', 'node_id': 'other', 'sample': {}}
            self.assertEqual(self.command('query', QUERY)['state'], 'unknown')
            client.return_value.request.assert_called_once()

    def test_drain_settles_existing_ticket_without_readmitting_work(self):
        self.enroll()

        def dropped(*args, **kwargs):
            self.transmit(*args, **kwargs)
            raise TimeoutError
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=dropped):
            self.assertEqual(self.command('query', QUERY)['state'], 'unknown')
        self.command('drain', dict(node_id='peer', version=3, request_id='stop'))
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=self.transmit):
            for additional in ({}, {'status_only': True}):
                with self.assertRaises(PermissionError):
                    self.command('query', dict(QUERY, operation_id='b'*32, **additional))
            with self.assertRaises(PermissionError):
                self.command('probe', dict(node_id='peer', generation=1))
            result = self.command('query', dict(QUERY, status_only=True, path_id='near'))
        self.assertEqual(result['state'], 'finished')
        self.assertEqual(self.members.inspect('peer')['state'], 'paused')
        self.assertEqual(self.events, [('/private/usb', False), ('/private/wifi', True)])

    def test_stale_path_receipt_cannot_prove_a_reconnection(self):
        self.enroll()

        def reconnect(*args, **kwargs):
            self.calls.paths.failed('peer', 1, 'near')
            self.calls.paths.observe('peer', 1, 'near', authenticated_node='peer', capabilities=['device.query'])
            return self.transmit(*args, **kwargs)
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=reconnect):
            result = self.command('query', dict(QUERY, path_id='near'))
        self.assertEqual(result['state'], 'finished')
        self.assertFalse(result['release_evidence'])
        with self.assertRaises(Conflict):
            self.command('release', dict(node_id='peer', generation=1, path_id='usb',
                                         replacement='near', operation_id=OP))

    def test_same_endpoint_or_expired_grant_cannot_authorize_release(self):
        self.enroll()
        args = dict(node_id='peer', generation=1, path_id='usb', replacement='near', operation_id=OP)
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=self.transmit):
            self.command('query', dict(QUERY, path_id='near'))
            with patch.dict(self.bindings, {'/private/wifi': self.bindings['/private/usb']}):
                with self.assertRaisesRegex(Conflict, 'independent'):
                    self.command('release', args)
        self.command('grant', dict(node_id='peer', version=3, request_id='short', expires_at=1002,
                                   capability_id='device.query', action='disk'))

        def expires(*args, **kwargs):
            self.now += 3
            return self.transmit(*args, **kwargs)
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=expires):
            with self.assertRaises(PermissionError):
                self.command('release', args)
        self.assertEqual(self.calls.paths.select('peer', 1, 'device.query')['path_id'], 'usb')

    def test_query_supervisor_ignores_paths_owned_by_other_adapters(self):
        self.enroll()
        self.calls.paths.discover('peer', 1, 'external', 'ssh')
        self.calls.paths.observe('peer', 1, 'external', authenticated_node='peer',
                                 capabilities=['shell', 'device.query'], latency_ms=0, ttl=30)
        self.now += 16
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=self.transmit):
            self.assertEqual(self.command('query', QUERY)['path_id'], 'usb')
            for _ in range(3):
                self.calls.probe('peer', 1)
        external = self.calls.paths.select('peer', 1, 'shell')
        self.assertEqual((external['attempts'], external['failures']), (1, 0))

    def test_ambiguous_peer_token_is_rejected_before_opening_rescue_authority(self):
        with patch('assistant_mesh.server.read_secret', return_value='a'*32):
            with self.assertRaisesRegex(ValueError, 'ambiguous_rescue_credential'):
                API(dict(self.config, peers=[dict(OWNER, token_file='one'), dict(WORKER, token_file='two')]))

    def test_malformed_sample_stays_unknown_and_cannot_be_used_for_release(self):
        self.enroll()
        with patch('assistant_mesh.worker.Client') as client:
            def bad_sample(route, request, **kwargs):
                response = self.transmit(request, 'control', 'test')
                response['sample']['sampled_at'] = True
                return response
            client.return_value.request.side_effect = bad_sample
            self.assertEqual(self.command('query', QUERY)['state'], 'unknown')
            client.return_value.request.assert_called_once()
        self.assertEqual(self.members.inspect('peer')['in_flight'], [OP])

    def test_passive_peer_can_request_one_authenticated_check_without_resuming_old_work(self):
        self.enroll()
        self.now += 7300
        args = dict(node_id='peer', generation=1)
        peer = dict(role='agent_peer', node='peer', capabilities=['rescue.return'],
                    rescue_path='near', rescue_generation=1)
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=self.transmit):
            self.assertEqual(self.command('probe', args)['mode'], 'passive')
            for foreign in (dict(peer, rescue_generation=2), dict(peer, capabilities=[]),
                            dict(peer, rescue_path='other'), OWNER, WORKER):
                with self.assertRaises(PermissionError):
                    self.command('reconnect', {}, foreign)
            with self.assertRaises(ValueError):
                self.command('reconnect', {'path_id': 'usb'}, peer)
            self.assertEqual(self.events, [])
            self.assertEqual(self.command('reconnect', {}, peer)['state'], 'verified')
            self.assertEqual(self.command('reconnect', {}, peer)['state'], 'deferred')
            self.assertEqual(self.command('paths', args)['mode'], 'connected')
            with self.assertRaises(PermissionError):
                self.command('query', QUERY)
            self.command('leave', dict(node_id='peer', version=3, request_id='exit'))
            with self.assertRaises(PermissionError):
                self.command('reconnect', {}, peer)
        self.assertEqual(self.events, [('/private/wifi', True)])
        self.assertEqual(self.members.identities(), {'device': 'peer'})

    def test_failed_passive_return_does_not_restart_the_probe_window(self):
        self.enroll()
        self.now += 7300
        args = dict(node_id='peer', generation=1)
        peer = dict(role='agent_peer', node='peer', capabilities=['rescue.return'],
                    rescue_path='near', rescue_generation=1)
        before = self.command('paths', args)
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=TimeoutError) as tx:
            self.assertEqual(self.command('reconnect', {}, peer)['state'], 'unconfirmed')
            self.now += 600
            after = self.command('probe', args)
            self.assertEqual(after['mode'], 'passive')
            self.assertEqual(after['probe_until'], before['probe_until'])
            tx.assert_called_once()

    def test_unknown_from_previous_membership_does_not_block_new_drain(self):
        self.enroll()
        with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=TimeoutError):
            self.assertEqual(self.command('query', QUERY)['state'], 'unknown')
        self.command('leave', dict(request_id='exit', node_id='peer', version=3))
        fresh = dict(INVITE, request_id='new', version=4, operation_id='check-2')
        self.command('invite', fresh)
        self.members.register(publication(operation_id='check-2'), decision(operation_id='check-2'))
        self.assertEqual(self.members.inspect('peer')['previous_in_flight'], [OP])
        stopped = self.command('drain', dict(request_id='drain', node_id='peer', version=6))
        self.assertEqual(stopped['state'], 'paused')
        self.assertEqual(self.calls.operation('peer', OP)['state'], 'unknown')
        with self.api.store.transaction() as db:
            self.members.settled(db, 'peer', OP)
        self.assertEqual(self.members.inspect('peer')['previous_in_flight'], [])
        self.assertEqual(self.members.inspect('peer')['state'], 'paused')

    def private(self, name, value):
        p = self.root / name
        p.write_text(value if isinstance(value, str) else json.dumps(value))
        p.chmod(0o600)
        return str(p)

    def loopback(self, config):
        ready = Queue()

        def running(server, api, channel):
            api.store.clock = lambda: self.now
            ready.put(server)
        thread = threading.Thread(target=serve, args=(dict(config, port=0), running), daemon=True)
        thread.start()
        server = ready.get(timeout=4)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        return 'http://127.0.0.1:' + str(server.server_port)

    def test_real_workers_lose_reply_change_lease_and_only_read_original_over_loopback(self):
        token = self.private('device-token', uuid4().hex)
        device = dict(node_id='peer', database=str(self.root / 'device'), peers=[dict(SOURCE, token_file=token)])
        for endpoint in self.bindings.values():
            endpoint.update(control_url=self.loopback(device), token_file=token)
        peers = [dict(peer, token_file=self.private(peer['node'], uuid4().hex)) for peer in (WORKER, SUCCESSOR)]
        url = self.loopback(dict(self.config, peers=peers))
        self.enroll()
        self.command('grant', dict(node_id='peer', version=3, request_id='extend', expires_at=1099,
                                   capability_id='device.query', action='disk'))
        self.api.store.create_task('check space', ['rescue.use'])

        def pick(peer):
            worker = Worker(dict(peer, node_id=peer['node'], control_url=url))
            worker.heartbeat()
            worker.current = worker.client.request('/v1/claim', {})['task']
            return worker

        def call(worker, action, args, success=True):
            request = dict(action=action, arguments=args)
            reply = worker.on_tool(dict(tool='mesh', arguments=dict(action='rescue', arguments=request)))
            self.assertEqual(reply['success'], success)
            return json.loads(reply['contentItems'][0]['text'])

        def exchange(request, link, endpoint, **kwargs):
            response = transmit_query(request, link, endpoint, **kwargs)
            if request['operation_id'] == OP:
                self.events.append((endpoint, request['status_only']))
                if not request['status_only']:
                    raise TimeoutError
            return response

        with patch('assistant_mesh.device_query.disk_usage', return_value={'available_bytes': 99}) as disk, \
                patch('assistant_mesh.rescue_operations.transmit_query', side_effect=exchange):
            first = pick(peers[0])
            self.assertEqual(call(first, 'query', QUERY, success=False)['state'], 'unknown')
            self.now += 91
            new = pick(peers[1])
            self.assertEqual(first.current['id'], new.current['id'])
            self.assertEqual(new.current['epoch'], first.current['epoch'] + 1)
            with self.assertRaises(HTTPError) as stale:
                first.client.request('/v1/mesh/rescue', dict(action='handoff', arguments=HANDOFF,
                                     task_id=first.current['id'], epoch=first.current['epoch']))
            self.assertEqual(stale.exception.code, 403)
            pending = call(new, 'handoff', HANDOFF)
            self.assertEqual(pending['pending'], [OP])
            for _ in range(2):
                self.command('probe', dict(node_id='peer', generation=1))
            blocked = call(new, 'query', dict(QUERY, operation_id='d'*32), success=False)
            self.assertEqual(blocked['state'], 'not_submitted')
            read = dict(HANDOFF, operation_id=pending['pending'][0], status_only=True, path_id='near')
            result = call(new, 'query', read)
            self.assertEqual(result['actor']['node'], 'helper')
            self.assertEqual(result['result']['sample']['value']['available_bytes'], 99)
            self.assertEqual(call(new, 'query', read), result)
            self.assertEqual(call(new, 'handoff', HANDOFF), dict(HANDOFF, pending=[], latest_finished=OP,
                                                                 automatic_retry=False))
            self.assertEqual(self.events, [('/private/usb', False), ('/private/wifi', True)])
            disk.assert_called_once()

    def test_real_loopback_and_node_opt_in(self):
        token = self.private('token', uuid4().hex)
        url = self.loopback(dict(node_id='peer', database=str(self.root / 'device'),
                                 peers=[dict(SOURCE, token_file=token)]))
        binding = self.private('endpoint', dict(control_url=url, token_file=token))
        self.config['rescue_routes']['peer']['paths'] = {'control': dict(kind='lan', control=binding)}
        self.enroll()
        self.now += 31
        # The control endpoint status read verifies the path without doing the query.
        self.calls.paths.discover('peer', 1, 'control', 'lan')
        with patch('assistant_mesh.device_query.disk_usage', return_value={'available_bytes': 99}) as disk:
            for _ in range(3):
                self.command('probe', dict(node_id='peer', generation=1))
            disk.assert_not_called()
            reply = self.command('query', QUERY)
            self.assertEqual(reply['result']['sample']['value']['available_bytes'], 99)
            disk.assert_called_once()
        self.config['peers'] = [dict(role='worker', token_file=token, node='authority', capabilities=['agent', 'mesh.node:authority'])]
        cfg = dict(node_id='authority', start_server=False, start_worker=False,
                   local_server_config=self.private('server', self.config),
                   local_worker_config=self.private('worker', dict(node_id='authority', token_file=token,
                       control_url='http://127.0.0.1:8888', capabilities=['agent', 'mesh.node:authority'])))
        node = Node(cfg, clock=lambda: self.now)
        self.addCleanup(node.stop)
        node.start()
        self.assertTrue(node.rescue_thread.is_alive())
        node.stop()
        self.assertFalse(node.rescue_thread.is_alive())
