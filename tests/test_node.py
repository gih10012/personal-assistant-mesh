"""Real loopback RPC tests; no external hosts, credentials, models, or spend."""
import hashlib
import contextlib
import io
import json
import errno
import socket
import stat
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from assistant_mesh.codex import CodexError
from assistant_mesh.networking import PROTOCOL, digest, native_scope
from assistant_mesh.node import LOCAL_RUNTIME, LOCAL_WORKER, Node, run
from assistant_mesh.node import _FreshNotificationClient
from assistant_mesh.remote import Remote
from assistant_mesh.server import serve
from assistant_mesh.store import Store
from assistant_mesh.worker import Client, Worker


class UnavailableBackend:
    """Deliberately unavailable, not a fake model/inference success."""
    def __init__(self, *args, **kwargs):
        raise CodexError('no_local_backend_available')


class NodeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name)
        self.now = 1000
        self.nodes = []
        self.external_servers = []

    def tearDown(self):
        for node in reversed(self.nodes):
            node.stop()
            if node.server_thread is not None:
                self.assertFalse(node.server_thread.is_alive(), 'owned node HTTP thread did not stop')
        for server, thread in self.external_servers:
            if thread.is_alive():
                server.shutdown()
            thread.join(timeout=3)
            server.server_close()
            self.assertFalse(thread.is_alive(), 'external fixture HTTP thread did not stop')
        self.tmp.cleanup()

    def private(self, name, value):
        path = self.directory / name
        path.write_text(json.dumps(value), encoding='utf8')
        path.chmod(0o600)
        return str(path)

    def secret(self, name):
        path = self.directory / (name + '.token')
        if not path.exists():
            path.write_text(hashlib.sha256(('test-only:' + name).encode()).hexdigest())
            path.chmod(0o600)
        return str(path)

    def config(self, name, port=0, central=False, start_worker=False, other=None):
        capabilities = ['agent', 'mesh.node:' + name] + (['leader'] if central else [])
        server = {'node_id': name, 'database': str(self.directory / (name + '.db')), 'port': port,
                  'peers': [
                      {'role': 'operator', 'token_file': self.secret(name + '-operator')},
                      {'role': 'worker', 'node': name, 'capabilities': capabilities,
                       'token_file': self.secret(name + '-worker')}],
                  'network_peers': {other: {'send_allowed': True}} if other else {}}
        if other:
            server['peers'].append({'role': 'agent_peer', 'node': other,
                                   'capabilities': ['a2a.delegate', 'a2a.report'],
                                   'token_file': self.secret(name + '-from-' + other)})
        worker = {'node_id': name, 'control_url': 'http://127.0.0.1:' + str(port),
                  'token_file': self.secret(name + '-worker'), 'capabilities': capabilities,
                  'codex': {'workspace': str(self.directory), 'sandbox': 'read-only'}}
        return {'node_id': name, 'local_server_config': self.private(name + '-server.json', server),
                'local_worker_config': self.private(name + '-worker.json', worker),
                'start_server': not central, 'start_worker': start_worker,
                'auto_maintenance': True, 'peers': []}

    def node(self, config, **kwargs):
        path = self.private(config['node_id'] + '-node.json', config)
        node = Node(config, config_path=path, clock=lambda: self.now, **kwargs)
        self.nodes.append(node)
        return node

    def rewrite(self, path, **changes):
        value = json.loads(Path(path).read_text())
        value.update(changes)
        Path(path).write_text(json.dumps(value))

    def start_owned(self, node):
        try:
            node.start()
        except ValueError:
            error = node.server_error
            if error is None:
                raise
            self.fail('owned fixture start failed: type=%s errno=%s' %
                      (type(error).__name__, getattr(error, 'errno', None)))

    def start_external(self, config):
        value = json.loads(Path(config['local_server_config']).read_text())
        ready, errors = threading.Event(), []
        def installed(server, api, channel):
            api.store.clock = lambda: self.now
            # Let the actual listener retain its kernel-assigned port. Store
            # that bound address for clients and intentional same-port restart,
            # never sample and close a temporary "free port" socket.
            port = server.server_address[1]
            self.rewrite(config['local_server_config'], port=port)
            self.rewrite(config['local_worker_config'], control_url='http://127.0.0.1:' + str(port))
            self.external_servers.append((server, threading.current_thread()))
            ready.set()
        def run_server():
            try:
                serve(value, installed)
            except Exception as exc:
                errors.append(exc)
                ready.set()
        thread = threading.Thread(target=run_server, daemon=True)
        thread.start()
        self.assertTrue(ready.wait(3))
        if errors:
            thread.join(timeout=3)
            # No exception bodies: even fixture diagnostics should not teach
            # production callers to log credential-bearing URLs/arguments.
            self.fail('external fixture start failed: type=%s errno=%s' %
                      (type(errors[0]).__name__, getattr(errors[0], 'errno', None)))
        return self.external_servers[-1][0], thread

    def pair(self, client_factory=Client, maintenance=True, alice_grants=None, bob_grants=None):
        alice_config = self.config('alice', other='bob')
        bob_config = self.config('bob', central=True, other='alice')
        for config in (alice_config, bob_config):
            grants = alice_grants if config['node_id'] == 'alice' else bob_grants
            if grants is not None:
                value = json.loads(Path(config['local_server_config']).read_text())
                value['peers'][-1]['capabilities'] = grants
                Path(config['local_server_config']).write_text(json.dumps(value))
            config['auto_maintenance'] = maintenance

        def connect_peer(config, other, worker):
            client = {'control_url': worker['control_url'],
                      'token_file': self.secret(other + '-from-' + config['node_id'])}
            config['peers'] = [{'node': other, 'authority': other,
                                'client_config': self.private(config['node_id'] + '-to-' + other + '.json', client),
                                'report_results': True}]
        # Resolve each peer only after its real socket is already bound. The
        # two authorities cannot accidentally reserve the same released port.
        self.start_external(bob_config)
        bob_worker = json.loads(Path(bob_config['local_worker_config']).read_text())
        connect_peer(alice_config, 'bob', bob_worker)
        alice = self.node(alice_config, client_factory=client_factory, server_runner=serve)
        self.start_owned(alice)
        connect_peer(bob_config, 'alice', alice.worker_config)
        bob = self.node(bob_config)
        bob.start()
        # Actual credential-bound central-worker heartbeat/claim elects its
        # preconfigured central Leader, not the isolated node supervisor.
        central = Client(bob_worker)
        central.request('/v1/heartbeat', {'capabilities': bob_worker['capabilities']})
        central.request('/v1/claim', {})
        return alice, bob

    def message(self, to='bob', identity='m1', text='test task'):
        return {'protocol': PROTOCOL, 'id': identity, 'to': to, 'input': text,
                'project': 'test-project', 'agent': 'persistent-specialist'}

    def incidents(self, node, peer, runtime=False):
        with node.store.transaction() as db:
            table = 'node_runtime_incidents' if runtime else 'node_incidents'
            row = db.execute('SELECT * FROM ' + table + ' WHERE peer=?', (peer,)).fetchone()
            return dict(row) if row is not None else None

    def checkpoint(self, node, task_id):
        with node.store.transaction() as db:
            return json.loads(db.execute('SELECT checkpoint FROM tasks WHERE id=?', (task_id,)).fetchone()[0])

    def wait(self, predicate, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            threading.Event().wait(.01)
        self.fail('condition did not become true')

    def test_private_config_and_token_required(self):
        config = self.config('alice')
        Path(config['local_worker_config']).chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'private_config_requires'):
            self.node(config)
        Path(config['local_worker_config']).chmod(0o600)
        worker = json.loads(Path(config['local_worker_config']).read_text())
        Path(worker['token_file']).chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'secret_requires'):
            self.node(config)

    def test_offline_maintenance_keeps_native_paths_available(self):
        node = self.node(self.config('alice'))
        node._incident('bob', 'transport_unavailable')
        with node.store.transaction() as db:
            text = db.execute('SELECT input FROM tasks').fetchone()[0]
        self.assertIn('不拦截任何原生 Shell、网络或其他功能', text)
        self.assertIn('不同联网路径重新连接已授权 peer', text)
        self.assertIn('不要求原生工具或新路线先注册', text)
        self.assertIn('擅自信任新 peer', text)

    def test_node_worker_routing_and_identity_are_config_bound(self):
        for mutation in ('worker-route', 'server-route', 'server-node', 'worker-token', 'duplicate-role-token'):
            config = self.config('alice-' + mutation)
            worker = json.loads(Path(config['local_worker_config']).read_text())
            server = json.loads(Path(config['local_server_config']).read_text())
            if mutation == 'worker-route':
                worker['capabilities'] = ['agent']
            elif mutation == 'server-route':
                server['peers'][1]['capabilities'] = ['agent']
            elif mutation == 'server-node':
                server['peers'][1]['node'] = 'impostor'
            elif mutation == 'worker-token':
                worker['token_file'] = self.secret('wrong-worker')
            else:
                server['peers'][0]['token_file'] = worker['token_file']
            Path(config['local_worker_config']).write_text(json.dumps(worker))
            Path(config['local_server_config']).write_text(json.dumps(server))
            with self.assertRaises(ValueError):
                self.node(config)

    def test_embedded_authority_does_not_own_global_leader_or_channel(self):
        config = self.config('alice')
        worker = json.loads(Path(config['local_worker_config']).read_text())
        self.rewrite(config['local_worker_config'], capabilities=worker['capabilities'] + ['leader'])
        with self.assertRaisesRegex(ValueError, 'must_not_be_global_leader'):
            self.node(config)
        self.rewrite(config['local_worker_config'], capabilities=worker['capabilities'])
        self.rewrite(config['local_server_config'], ilink_account='/private/channel.json')
        with self.assertRaisesRegex(ValueError, 'second_channel_receiver'):
            self.node(config)

    def notification_config(self):
        config = self.config('notify-node', other='cloud')
        self.rewrite(config['local_server_config'], notification_policy={
            'mode': 'private', 'owner_relay': {'peer': 'cloud', 'authority': 'cloud'}})
        client = {'control_url': 'http://127.0.0.1:1', 'token_file': self.secret('notify-cloud')}
        config['peers'] = [{'node': 'cloud', 'authority': 'cloud',
                           'client_config': self.private('notify-client.json', client)}]
        return config

    def test_notification_loop_is_optional_without_second_receiver(self):
        node = self.node(self.config('alice'))
        node.start()
        self.assertIsNone(node.notification_thread)
        self.assertEqual('disabled', node.status()['owner_notifications']['status'])
        self.assertFalse(node.status()['owner_notifications']['delivery_verified'])

    def test_pending_notification_does_not_block_node_step_or_native_work(self):
        entered = threading.Event()

        class WaitingRelay:
            def __init__(self, *args):
                pass

            def serve(self, stop, on_report):
                on_report({'status': 'waiting', 'delivery_verified': False})
                entered.set()
                stop.wait(10)

        node = self.node(self.notification_config())
        with patch('assistant_mesh.notification_relay.NotificationRelay', WaitingRelay):
            node.start()
            self.assertTrue(entered.wait(1))
        self.assertTrue(node.notification_thread.is_alive())
        began = time.monotonic()
        # The notification loop has no event on the mesh probe path.
        with patch.object(node, 'probe'):
            status = node.step()
        self.assertLess(time.monotonic() - began, 1)
        self.assertTrue(status['local_work_allowed'])
        self.assertTrue(status['local_server_alive'])
        self.assertFalse(status['global_takeover_allowed'])
        self.assertEqual('waiting', status['owner_notifications']['status'])
        node.stop()
        self.assertFalse(node.notification_thread.is_alive())

    def test_notification_initialization_error_does_not_stop_native_node(self):
        node = self.node(self.notification_config())
        with patch('assistant_mesh.notification_relay.NotificationRelay', side_effect=ValueError('private detail')):
            node.start()
        self.assertIsNone(node.notification_thread)
        with patch.object(node, 'probe'):
            status = node.step()
        self.assertTrue(status['local_work_allowed'])
        self.assertTrue(status['local_server_alive'])
        self.assertEqual(['notification_runtime_failed'], status['owner_notifications']['diagnostics'])
        self.assertNotIn('private detail', json.dumps(status))

    def test_owner_relay_requires_exact_enrolled_peer_authority(self):
        config = self.notification_config()
        config['peers'][0]['authority'] = 'imposter'
        with self.assertRaisesRegex(ValueError, 'notification_relay_peer_not_enrolled'):
            self.node(config)

    def test_notification_token_rotation_preserves_fixed_peer_route(self):
        config = {'control_url': 'http://127.0.0.1:17680', 'token_file': self.secret('rotate-notification')}
        clients = []

        class ReadingClient(Client):
            def request(self, path, payload=None):
                clients.append(self)
                return {'url': self.url, 'token': self.token}

        relay = _FreshNotificationClient(ReadingClient, config)
        before = relay.request('/fixture-only')
        Path(config['token_file']).write_text('b' * 64, encoding='utf8')
        config['control_url'] = 'http://127.0.0.1:1'
        after = relay.request('/fixture-only')
        self.assertNotEqual(before['token'], after['token'])
        self.assertEqual(before['url'], after['url'])
        self.assertEqual(2, len(clients))

    def test_companion_reuses_existing_central_roles_without_launching_them(self):
        node = self.node(self.config('bob', central=True))
        node.start()
        status = node.step()
        self.assertFalse(status['local_server_owned'])
        self.assertFalse(status['local_worker_alive'])
        self.assertFalse(status['global_takeover_allowed'])

    def test_companion_open_does_not_recover_other_services_inflight_submissions(self):
        for name, central in (('bob', True), ('alice', False)):
            config = self.config(name, central=central)
            server = json.loads(Path(config['local_server_config']).read_text())
            store = Store(server['database'], clock=lambda: self.now)
            store.enqueue('test-send', 'private fixture')
            with store.transaction() as db:
                db.execute("UPDATE outbox SET status='submitting' WHERE id='test-send'")
                db.execute("INSERT INTO steering VALUES('test-steer','test-task',1,'fixture','submitting')")
            node = self.node(config)
            with node.store.transaction() as db:
                expected = 'submitting' if central else 'unknown'
                self.assertEqual(expected, db.execute('SELECT status FROM outbox').fetchone()[0])
                self.assertEqual(expected, db.execute('SELECT state FROM steering').fetchone()[0])

    def test_remote_plaintext_and_identity_mismatch_local_config_rejected(self):
        config = self.config('alice')
        config['peers'] = [{'node': 'bob', 'control_url': 'http://192.0.2.1',
                            'token_file': self.secret('remote')}]
        with self.assertRaisesRegex(ValueError, 'control_requires_tls'):
            self.node(config)
        config['peers'] = []
        self.rewrite(config['local_worker_config'], node_id='wrong')
        with self.assertRaisesRegex(ValueError, 'local_node_identity_mismatch'):
            self.node(config)

    def test_real_ephemeral_loopback_server_and_private_worker_config(self):
        node = self.node(self.config('alice', port=0))
        node.start()
        self.assertGreater(node.server.server_address[1], 0)
        response = Client(node.worker_config).request('/v1/mesh/hello')
        self.assertEqual('alice', response['node'])
        self.assertTrue(response['a2a_idempotent_receive'])
        path = Path(node.runtime_config_path)
        self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
        self.assertEqual(node.worker_config, json.loads(path.read_text()))
        node.stop()
        self.assertFalse(path.exists())

    def test_single_owned_supervisor_lock_releases_after_stop(self):
        config = self.config('bob', central=True)
        one, two = self.node(config), self.node(config)
        one.start()
        with self.assertRaisesRegex(ValueError, 'already_running'):
            two.start()
        one.stop()
        two.start()
        self.assertIsNotNone(two.lock_file)

    def test_pair_binds_kernel_ports_before_constructing_peer_clients(self):
        configured_ports = []
        actual_serve = serve

        def observed_serve(config, ready=None):
            configured_ports.append(config['port'])
            return actual_serve(config, ready)

        # Discovery loads test_node; package-mode runners use tests.test_node.
        # Observe this actual module, never import/patch a second fixture copy.
        with patch(__name__ + '.serve', observed_serve):
            alice, bob = self.pair()
        self.assertEqual([0, 0], configured_ports)
        alice_port = alice.server.server_address[1]
        bob_port = self.external_servers[-1][0].server_address[1]
        self.assertGreater(alice_port, 0)
        self.assertGreater(bob_port, 0)
        self.assertNotEqual(alice_port, bob_port)
        self.assertEqual('http://127.0.0.1:' + str(alice_port), alice.worker_config['control_url'])
        self.assertEqual('http://127.0.0.1:' + str(bob_port), bob.worker_config['control_url'])
        self.assertEqual(alice.worker_config['control_url'], bob.peers['alice']['client']['control_url'])
        self.assertEqual(bob.worker_config['control_url'], alice.peers['bob']['client']['control_url'])
        self.assertEqual(bob_port, json.loads(Path(bob.config['local_server_config']).read_text())['port'])
        self.assertTrue(alice.probe('bob'))
        self.assertTrue(bob.probe('alice'))

    def test_real_occupied_listener_exposes_original_failure_and_stops_owned_thread(self):
        with socket.socket() as occupied:
            occupied.bind(('127.0.0.1', 0))
            occupied.listen()
            node = self.node(self.config('alice', port=occupied.getsockname()[1]))
            with self.assertRaisesRegex(AssertionError, 'type=OSError errno=' + str(errno.EADDRINUSE)):
                self.start_owned(node)
            self.assertIsInstance(node.server_error, OSError)
            self.assertEqual(errno.EADDRINUSE, node.server_error.errno)
            self.assertFalse(node.server_thread.is_alive())
            self.assertIsNone(node.lock_file)

    def test_external_fixture_bind_failure_reports_type_errno_without_thread_traceback(self):
        with socket.socket() as occupied:
            occupied.bind(('127.0.0.1', 0))
            occupied.listen()
            config = self.config('bob', central=True, port=occupied.getsockname()[1])
            with self.assertRaisesRegex(AssertionError, 'type=OSError errno=' + str(errno.EADDRINUSE)):
                self.start_external(config)
        self.assertEqual([], self.external_servers)

    def test_real_a2a_disconnect_local_work_and_reconnect_same_scope(self):
        alice, bob = self.pair()
        self.assertEqual('connected', alice.step()['mode'])
        central_server, central_thread = self.external_servers[-1]
        central_server.shutdown()
        central_thread.join(timeout=3)
        central_server.server_close()
        self.now += 20
        disconnected = alice.step()
        self.assertEqual('autonomous', disconnected['mode'])
        self.assertTrue(disconnected['local_work_allowed'])
        self.assertFalse(disconnected['global_takeover_allowed'])
        first_incident = self.incidents(alice, 'bob')
        self.assertEqual(1, first_incident['episode'])
        alice.step()  # no probe/maintenance retry storm inside backoff
        self.assertEqual(first_incident, self.incidents(alice, 'bob'))
        operator_config = dict(alice.worker_config, token_file=self.secret('alice-operator'))
        local = Client(operator_config).request('/v1/mesh/local', {'message': self.message('alice', 'offline-local')})
        alice.store.heartbeat('other-worker', ['agent'])
        self.assertIsNone(alice.store.claim('other-worker'))
        alice.store.heartbeat('alice', ['agent', 'mesh.node:alice'])
        task = alice.store.claim('alice')  # first, node maintenance task
        self.assertEqual(first_incident['task_id'], task['id'])
        self.assertEqual('local:alice', task['context']['authority'])
        alice.store.update_task(task['id'], 'alice', task['epoch'], status='completed', result='checked locally')
        offline_task = alice.store.claim('alice')
        self.assertEqual(local['task_id'], offline_task['id'])
        self.assertEqual(native_scope('alice', 'test-project', 'persistent-specialist', 'operator'), offline_task['scope'])
        self.assertIsNone(alice.store.status()['leader']['node'])
        # A different project can run without sharing the global Leader thread;
        # finishing the local task is a ledger fixture, NOT an inference claim.
        alice.store.update_task(offline_task['id'], 'alice', offline_task['epoch'], status='completed', result='local fixture')
        self.start_external(bob.config)
        self.now += 10
        self.assertEqual('connected', alice.step()['mode'])
        self.assertEqual(0, self.incidents(alice, 'bob')['active'])
        again = Client(operator_config).request('/v1/mesh/local', {'message': self.message('alice', 'offline-local-next')})
        self.assertEqual(offline_task['scope'], alice.store.task_status(again['task_id'])['scope'])
        self.assertNotEqual('leader:owner', offline_task['scope'])

    def test_real_uncertain_a2a_receipt_retries_same_message_once_receiver_proven(self):
        sends, lost = [], [False]
        class LossAfterAcceptance(Client):
            def request(client, path, body=None):
                response = super(LossAfterAcceptance, client).request(path, body)
                if path == '/v1/mesh/send':
                    sends.append(body['message'])
                    if not lost[0]:
                        lost[0] = True
                        raise urllib.error.URLError('test receipt loss after real server acceptance')
                return response
        alice, bob = self.pair(client_factory=LossAfterAcceptance, maintenance=False)
        alice.network.enqueue('bob', self.message())
        alice.step()
        self.assertEqual(1, len(sends))
        self.assertEqual(1, bob.store.status()['tasks']['pending'])
        self.assertFalse(alice.deliver('bob'))  # receiver contract must be refreshed
        self.now += 10
        alice.step()
        self.assertEqual([self.message(), self.message()], sends)
        self.assertEqual(1, bob.store.status()['tasks']['pending'])
        with alice.store.transaction() as db:
            delivery = db.execute('SELECT * FROM mesh_deliveries').fetchone()
            self.assertEqual('accepted', delivery['state'])
            self.assertEqual(2, delivery['attempt'])
        # Destination ownership cannot be reassigned by a more capable worker.
        bob.store.heartbeat('elsewhere', ['agent', 'leader', 'gpu'])
        self.assertIsNone(bob.store.claim('elsewhere'))
        self.assertIsNotNone(bob.store.claim('bob'))

    def test_real_auth_rejection_rotated_credentials_recover_deduplicated_episode(self):
        alice, bob = self.pair()
        client_path = alice.config['peers'][0]['client_config']
        client = json.loads(Path(client_path).read_text())
        # Node refreshes the referenced token file, not mutable client JSON.
        token_path = Path(client['token_file'])
        correct = token_path.read_text()
        token_path.write_text(hashlib.sha256(b'wrong-test-only').hexdigest())
        self.assertFalse(alice.probe('bob'))
        self.assertEqual('authentication_rejected', self.incidents(alice, 'bob')['code'])
        self.assertFalse(alice.network.probe_due('bob'))
        before = self.incidents(alice, 'bob')
        alice.step()
        self.assertEqual(before, self.incidents(alice, 'bob'))
        token_path.write_text(correct)
        self.now += 10
        self.assertTrue(alice.probe('bob'))
        alice.step()  # a complete healthy round, not hello alone, resolves it
        self.assertEqual(0, self.incidents(alice, 'bob')['active'])
        token_path.write_text(hashlib.sha256(b'wrong-again-test-only').hexdigest())
        self.assertFalse(alice.probe('bob'))
        self.assertEqual(2, self.incidents(alice, 'bob')['episode'])

    def test_peer_identity_authority_protocol_and_idempotence_all_required(self):
        for change, code in (({'node': 'impostor'}, 'peer_identity_mismatch'),
                             ({'authority': 'impostor'}, 'peer_authority_mismatch'),
                             ({'protocol': 'unknown/1'}, 'peer_protocol_mismatch'),
                             ({'a2a_idempotent_receive': False}, 'receiver_idempotence_not_confirmed')):
            alice, bob = self.pair(maintenance=False)
            old = alice.client_factory
            class MutatedHello(Client):
                def request(client, path, body=None):
                    response = super(MutatedHello, client).request(path, body)
                    return dict(response, **change) if path == '/v1/mesh/hello' else response
            alice.client_factory = MutatedHello
            alice.network.enqueue('bob', self.message())
            alice.step()
            self.assertEqual(code, self.incidents(alice, 'bob')['code'])
            self.assertEqual({}, bob.store.status()['tasks'])
            alice.client_factory = old
            alice.stop()
            # Stop this pair's external server before the next private pair.
            server, thread = self.external_servers[-1]
            server.shutdown()
            thread.join(timeout=3)
            server.server_close()
            # Each scenario needs a new private ledger, not old tasks/leases.
            self.nodes.remove(alice)
            self.nodes.remove(bob)
            bob.stop()
            self.external_servers.pop()
            for path in self.directory.glob('*.db*'):
                path.unlink()

    def test_revoked_send_grant_blocks_previously_queued_delivery(self):
        alice, bob = self.pair(maintenance=False)
        alice.network.enqueue('bob', self.message())
        alice.server_config['network_peers']['bob']['send_allowed'] = False
        alice.step()
        self.assertEqual({}, bob.store.status()['tasks'])
        with alice.store.transaction() as db:
            self.assertEqual('denied', db.execute('SELECT state FROM mesh_deliveries').fetchone()[0])

    def test_definite_403_is_denied_without_retry_or_maintenance_storm(self):
        alice, bob = self.pair(bob_grants=['a2a.report'])
        alice.network.enqueue('bob', self.message())
        alice.step()
        with alice.store.transaction() as db:
            delivery = dict(db.execute('SELECT * FROM mesh_deliveries').fetchone())
        self.assertEqual('denied', delivery['state'])
        self.assertTrue(json.loads(delivery['response'])['delivery_not_accepted'])
        self.assertEqual({}, bob.store.status()['tasks'])
        self.assertEqual(1, self.incidents(alice, 'bob')['episode'])
        self.now += 10
        alice.step()
        self.assertEqual(1, self.incidents(alice, 'bob')['episode'])
        self.assertEqual(0, self.incidents(alice, 'bob')['active'])
        self.assertIsNone(alice.network.claim_delivery('bob'))
        self.assertEqual(1, alice.store.status()['tasks']['pending'])

    def test_hello_success_does_not_reset_operation_backoff_or_failure_episode(self):
        sends = []
        class BadReceipt(Client):
            def request(client, path, body=None):
                response = super(BadReceipt, client).request(path, body)
                if path == '/v1/mesh/send':
                    sends.append(body['message']['id'])
                    return dict(response, fingerprint='test-invalid-receipt')
                return response
        alice, bob = self.pair(client_factory=BadReceipt)
        alice.network.enqueue('bob', self.message())
        alice.step()
        self.now += 3
        alice.step()
        self.assertEqual(['m1', 'm1'], sends)
        with alice.store.transaction() as db:
            row = dict(db.execute('SELECT * FROM node_peer_backoff WHERE peer=?', ('bob',)).fetchone())
        self.assertEqual(2, row['failures'])
        self.assertGreater(row['retry_at'], self.now + 4)
        self.assertEqual(1, self.incidents(alice, 'bob')['episode'])
        self.assertEqual(1, alice.store.status()['tasks']['pending'])
        self.now += 3
        alice.step()
        self.assertEqual(['m1', 'm1'], sends)
        self.assertEqual(1, bob.store.status()['tasks']['pending'])

    def test_refusal_after_lost_receipt_keeps_unknown_and_never_claims_non_delivery(self):
        lost = [False]
        class LossThenRefusal(Client):
            def request(client, path, body=None):
                if path == '/v1/mesh/send' and lost[0]:
                    error = urllib.error.HTTPError('http://127.0.0.1', 403, 'test refusal', {}, io.BytesIO())
                    error.close()
                    raise error
                response = super(LossThenRefusal, client).request(path, body)
                if path == '/v1/mesh/send':
                    lost[0] = True
                    raise urllib.error.URLError('test accepted receipt lost')
                return response
        alice, bob = self.pair(client_factory=LossThenRefusal)
        alice.network.enqueue('bob', self.message())
        alice.step()
        self.now += 10
        alice.step()
        with alice.store.transaction() as db:
            row = dict(db.execute('SELECT * FROM mesh_deliveries').fetchone())
        self.assertEqual('unknown', row['state'])
        self.assertFalse(json.loads(row['response'])['delivery_not_accepted'])
        self.assertEqual(1, bob.store.status()['tasks']['pending'])
        self.assertEqual(1, self.incidents(alice, 'bob')['episode'])
        alice.server_config['network_peers']['bob']['send_allowed'] = False
        alice.step()
        with alice.store.transaction() as db:
            blocked_attempt = db.execute('SELECT attempt FROM mesh_deliveries').fetchone()[0]
        alice.step()
        with alice.store.transaction() as db:
            self.assertEqual(blocked_attempt, db.execute('SELECT attempt FROM mesh_deliveries').fetchone()[0])

    def delegated_parent(self, alice):
        receipt = alice.network.receive('operator', self.message('alice', 'parent-fixture'))
        alice.store.heartbeat('alice', ['agent', 'mesh.node:alice'])
        parent = alice.store.claim('alice')
        self.assertEqual(receipt['task_id'], parent['id'])
        remote = Remote(alice.store, alice.network)
        child = remote.delegate(parent['id'], 'alice', parent['epoch'], 'child-call', 'bob',
                                {'input': 'remote fixture task', 'project': 'test-project', 'agent': 'specialist'})
        alice.store.update_task(parent['id'], 'alice', parent['epoch'], status='waiting_children')
        alice.config['reconcile_remote_children'] = True
        return parent, child

    def test_real_authenticated_remote_completion_settles_child_and_wakes_parent(self):
        alice, bob = self.pair(maintenance=False)
        parent, child = self.delegated_parent(alice)
        alice.step()
        self.assertEqual('waiting_remote', alice.store.task_status(child['id'])['status'])
        destination = bob.store.claim('bob')
        bob.store.update_task(destination['id'], 'bob', destination['epoch'], status='completed', result='remote fixture evidence')
        alice.step()
        completed = alice.store.task_status(child['id'])
        self.assertEqual('completed', completed['status'])
        self.assertEqual('remote fixture evidence', completed['result'])
        self.assertEqual('pending', alice.store.task_status(parent['id'])['status'])
        checkpoint = self.checkpoint(alice, child['id'])
        self.assertTrue(checkpoint['remote_result_verified'])
        self.assertEqual(destination['id'], checkpoint['remote_task_id'])

    def test_definite_refusal_and_restart_gap_recover_child_needs_review_not_fake_completion(self):
        alice, bob = self.pair(maintenance=False, bob_grants=['a2a.report'])
        parent, child = self.delegated_parent(alice)
        # Simulate death after durable refusal but before callback settlement.
        alice.config['reconcile_remote_children'] = False
        alice.step()
        self.assertEqual('waiting_remote', alice.store.task_status(child['id'])['status'])
        alice.config['reconcile_remote_children'] = True
        alice.step()
        reviewed = alice.store.task_status(child['id'])
        self.assertEqual('needs_review', reviewed['status'])
        self.assertEqual('pending', alice.store.task_status(parent['id'])['status'])
        self.assertFalse(self.checkpoint(alice, child['id']).get('remote_result_verified', False))
        self.assertEqual({}, bob.store.status()['tasks'])

    def test_unknown_refusal_does_not_settle_remote_child(self):
        alice, bob = self.pair(maintenance=False)
        parent, child = self.delegated_parent(alice)
        delivery = alice.network.claim_delivery('bob')
        bob.network.receive('alice', delivery['message'])
        alice.network.finish_delivery(delivery)  # acceptance receipt lost
        retry = alice.network.claim_delivery('bob')
        self.assertEqual('unknown', alice.network.reject_delivery(retry)['state'])
        alice._reconcile_denials('bob')
        self.assertEqual('waiting_remote', alice.store.task_status(child['id'])['status'])
        self.assertEqual('waiting_children', alice.store.task_status(parent['id'])['status'])

    def test_mismatched_authenticated_read_cannot_settle_remote_child(self):
        alice, bob = self.pair(maintenance=False)
        parent, child = self.delegated_parent(alice)
        class WrongTask(Client):
            def request(client, path, body=None):
                response = super(WrongTask, client).request(path, body)
                return dict(response, task_id='impostor') if path.startswith('/v1/mesh/task?') else response
        alice.client_factory = WrongTask
        alice.step()
        self.assertEqual('waiting_remote', alice.store.task_status(child['id'])['status'])
        self.assertEqual('waiting_children', alice.store.task_status(parent['id'])['status'])
        self.assertEqual('task_receipt_identity_mismatch', self.incidents(alice, 'bob')['code'])

    def test_poll_and_report_use_actual_ownerbound_task_and_do_not_broadcast_local_work(self):
        alice, bob = self.pair(maintenance=False)
        alice.network.enqueue('bob', self.message())
        alice.step()
        task = bob.store.claim('bob')
        bob.store.update_task(task['id'], 'bob', task['epoch'], status='completed', result='verified fixture')
        alice.step()
        with alice.store.transaction() as db:
            remote = dict(db.execute('SELECT * FROM node_remote_tasks').fetchone())
        self.assertEqual('completed', remote['status'])
        self.assertEqual(1, remote['terminal'])
        self.assertEqual('verified fixture', json.loads(remote['result']))
        bob.network.receive('operator', self.message('bob', 'private-autonomous'))
        local = bob.store.claim('bob')
        bob.store.update_task(local['id'], 'bob', local['epoch'], status='completed', result='do not broadcast')
        bob.step()
        with alice.store.transaction() as db:
            reports = [json.loads(row['body']) for row in db.execute('SELECT body FROM mesh_reports')]
        self.assertFalse(any(report.get('result') == 'do not broadcast' for report in reports))
        self.assertTrue(any(report.get('result') == 'verified fixture' for report in reports))
        with bob.store.transaction() as db:
            self.assertEqual(1, db.execute('SELECT COUNT(*) FROM node_report_receipts WHERE accepted=1').fetchone()[0])

    def test_independent_report_route_keeps_original_id_when_main_peer_is_offline(self):
        config = self.config('laptop', other='cloud')
        config['auto_maintenance'] = False
        legacy = 'http://127.0.0.1:1'
        reporting = 'http://127.0.0.1:2'
        token = self.secret('cloud-from-laptop')
        config['peers'] = [{'node': 'cloud', 'report_results': True,
            'client_config': self.private('old-cloud.json', {'control_url': legacy, 'token_file': token}),
            'report_client_config': self.private('report-cloud.json', {'control_url': reporting, 'token_file': token})}]
        reports = []

        class ReportClient(Client):
            def request(self, path, body=None, *, timeout=15):
                if self.parsed_url.port == 1:
                    raise OSError('old host offline')
                if path == '/v1/mesh/hello':
                    return {'node': 'cloud', 'authority': 'cloud', 'protocol': PROTOCOL,
                            'a2a_report_receive': True, 'a2a_idempotent_receive': False}
                if path == '/v1/mesh/report':
                    reports.append(body)
                    return {'id': body['id'], 'recorded': True}
                raise AssertionError(path)

        node = self.node(config, client_factory=ReportClient)
        self.start_owned(node)
        task_id = node.network.receive('cloud', self.message('laptop', 'original'))['task_id']
        node.store.heartbeat('laptop', ['agent', 'mesh.node:laptop'])
        task = node.store.claim('laptop')
        self.assertEqual(task_id, task['id'])
        node.store.update_task(task_id, 'laptop', task['epoch'], status='completed', result='device result')
        for _ in range(2):
            self.assertFalse(node.step()['a2a_reachable'])
        self.assertEqual(1, len(reports))
        self.assertEqual(task_id, reports[0]['body']['task_id'])
        with node.store.transaction() as db:
            receipt = db.execute('SELECT report_id,accepted FROM node_report_receipts').fetchone()
        self.assertEqual((reports[0]['id'], 1), tuple(receipt))

    def test_real_local_worker_without_backend_waits_not_fake_offline_inference(self):
        config = self.config('alice', port=0, start_worker=True)
        def worker_factory(worker_config, config_path=None):
            return Worker(worker_config, config_path=config_path, backend=UnavailableBackend)
        node = self.node(config, worker_factory=worker_factory)
        node.start()
        operator = Client(dict(node.worker_config, token_file=self.secret('alice-operator')))
        receipt = operator.request('/v1/mesh/local', {'message': self.message('alice', 'no-model')})
        self.wait(lambda: node.store.task_status(receipt['task_id'])['status'] == 'waiting_backend')
        task = node.store.task_status(receipt['task_id'])
        self.assertIn('no_local_backend_available', task['result'])
        self.assertNotIn('completed', task['status'])
        self.assertIsNone(node.store.status()['leader']['node'])
        self.assertEqual('not_verified_by_transport', node.step()['model_availability'])

    def canonical_runtime(self, config):
        package = self.directory / 'diagnostic-package'
        package.mkdir(mode=0o700)
        for name in ('bin', 'codex-resources', 'codex-path'):
            (package / name).mkdir(mode=0o700)
        executable, helper = package / 'bin/codex', package / 'bin/codex-code-mode-host'
        for path in (executable, helper):
            path.write_bytes(b'fixture metadata only, must not execute')
            path.chmod(0o755)
        (package / 'codex-package.json').write_text(json.dumps({
            'layoutVersion': 1, 'variant': 'codex', 'version': '0.159.2',
            'target': 'x86_64-unknown-linux-musl', 'entrypoint': 'bin/codex',
            'resourcesDir': 'codex-resources', 'pathDir': 'codex-path'}))
        (package / 'codex-package.json').chmod(0o644)
        worker = json.loads(Path(config['local_worker_config']).read_text())
        worker['codex']['executable'] = str(executable)
        self.rewrite(config['local_worker_config'], codex=worker['codex'])
        return package, helper

    def test_external_companion_observes_missing_helper_and_unique_maintenance_episode(self):
        config = self.config('alice', central=True, start_worker=False)
        package, helper = self.canonical_runtime(config)
        helper.unlink()
        node = self.node(config)
        with patch('subprocess.Popen', side_effect=AssertionError('no native/model execution')):
            node._observe_runtime(force=True)
            node._observe_runtime(force=True)
        incident = self.incidents(node, LOCAL_RUNTIME, runtime=True)
        self.assertEqual(1, incident['episode'])
        self.assertEqual(1, incident['active'])
        self.assertEqual(1, node.store.status()['tasks']['pending'])
        self.assertEqual('missing', node.status()['runtime_observation']['runtimes'][0]['layout'])
        self.assertTrue(node.status()['runtime_attention_required'])
        self.assertFalse(node.status()['runtime_execution_verified'])
        self.assertEqual('external_or_not_started', node.status()['worker_management'])
        with node.store.transaction() as db:
            task = db.execute('SELECT input,context,required FROM tasks WHERE id=?', (incident['task_id'],)).fetchone()
        self.assertIn('坏 Shell', task['input'])
        self.assertIn('真实执行验收', task['input'])
        self.assertNotEqual('leader:owner', json.loads(task['context'])['session_scope'])
        self.assertEqual(['agent', 'mesh.node:alice'], json.loads(task['required']))

    def test_layout_repair_or_owned_heartbeat_is_not_execution_incident_recovery(self):
        config = self.config('alice', central=True)
        package, helper = self.canonical_runtime(config)
        helper.unlink()
        node = self.node(config)
        node._observe_runtime(force=True)
        helper.write_bytes(b'restored fixture, not an execution proof')
        helper.chmod(0o755)
        node.store.heartbeat('alice', ['agent', 'mesh.node:alice', 'leader'])
        node._observe_runtime(force=True)
        self.assertEqual('complete', node.status()['runtime_observation']['runtimes'][0]['layout'])
        self.assertTrue(node.status()['runtime_attention_required'])
        self.assertEqual(1, self.incidents(node, LOCAL_RUNTIME, runtime=True)['active'])
        self.assertFalse(node.status()['runtime_execution_verified'])

    def test_unknown_layout_never_creates_runtime_incident_or_blocks_worker(self):
        config = self.config('alice', central=True)
        # A valid noncanonical entrypoint is intentionally unknown to this
        # optional package observer. Do not depend on the host PATH lacking a
        # canonical Codex package: official Cloud VMs can provide one.
        executable = self.directory / 'standalone-runtime'
        executable.write_bytes(b'fixture metadata only; never executed')
        executable.chmod(0o755)
        worker = json.loads(Path(config['local_worker_config']).read_text())
        worker['codex']['executable'] = str(executable)
        self.rewrite(config['local_worker_config'], codex=worker['codex'])
        node = self.node(config)
        node._observe_runtime(force=True)
        self.assertEqual('unknown', node.status()['runtime_observation']['runtimes'][0]['layout'])
        self.assertIsNone(self.incidents(node, LOCAL_RUNTIME, runtime=True))
        self.assertTrue(node.status()['local_work_allowed'])

    def test_disabled_maintenance_still_records_runtime_attention_without_model_task(self):
        config = self.config('alice', central=True)
        config['auto_maintenance'] = False
        package, helper = self.canonical_runtime(config)
        helper.unlink()
        node = self.node(config)
        node._observe_runtime(force=True)
        self.assertTrue(node.status()['runtime_attention_required'])
        self.assertIsNone(self.incidents(node, LOCAL_RUNTIME, runtime=True)['task_id'])
        self.assertEqual(0, node.store.status()['tasks'].get('pending', 0))

    def test_config_binding_drift_and_private_errors_are_unknown_not_applied(self):
        config = self.config('alice', central=True)
        node = self.node(config)
        self.rewrite(config['local_worker_config'], node_id='other-node',
                     secret_payload='NEVER_OUTPUT_PRIVATE_CONFIG')
        node._observe_runtime(force=True)
        report = node.status()['runtime_observation']
        self.assertEqual('runtime_observation_unavailable', report['error'])
        self.assertNotIn('NEVER_OUTPUT', json.dumps(report))
        self.assertEqual('alice', node.worker_config['node_id'])
        self.assertIsNone(self.incidents(node, LOCAL_RUNTIME, runtime=True))

    def test_optional_observer_failure_and_interval_do_not_change_native_worker(self):
        node = self.node(self.config('alice', central=True))
        with patch('assistant_mesh.node.diagnose_runtime', side_effect=RuntimeError('PRIVATE_PROVIDER_BODY')) as observer:
            node._observe_runtime(force=True)
            node._observe_runtime()
        self.assertEqual(1, observer.call_count)
        self.assertNotIn('PRIVATE_PROVIDER_BODY', json.dumps(node.status()))
        self.assertFalse(node.status()['runtime_attention_required'])
        self.assertTrue(node.status()['local_work_allowed'])

    def test_optional_observation_write_failure_is_redacted_and_does_not_stop_worker_start(self):
        config = self.config('alice', central=True, start_worker=True)
        node = self.node(config, worker_factory=UnavailableBackend)
        original_set = node.store.set
        def fail_observation(key, value):
            if key == 'node_runtime_observation':
                raise OSError('PRIVATE_DATABASE_PATH_AND_BODY')
            return original_set(key, value)
        with patch.object(node.store, 'set', side_effect=fail_observation):
            node.start()
            node.step()
        self.assertEqual(1, node.store.get('node_worker_failure')['failures'])
        status = node.status()
        self.assertFalse(status['runtime_observation_persisted'])
        self.assertEqual('runtime_observation_record_failed', status['runtime_observation']['persistence_error'])
        self.assertNotIn('PRIVATE_DATABASE', json.dumps(status))
        self.assertTrue(status['local_work_allowed'])

    def test_optional_runtime_incident_write_failure_keeps_in_memory_attention(self):
        config = self.config('alice', central=True)
        package, helper = self.canonical_runtime(config)
        helper.unlink()
        node = self.node(config)
        with patch.object(node, '_incident', side_effect=OSError('PRIVATE_INCIDENT_ERROR')):
            node._observe_runtime(force=True)
        status = node.status()
        self.assertTrue(status['runtime_attention_required'])
        self.assertFalse(status['runtime_observation_persisted'])
        self.assertFalse(status['runtime_execution_verified'])
        self.assertNotIn('PRIVATE_INCIDENT', json.dumps(status))

    def test_valid_peer_local_runtime_cannot_clear_internal_runtime_incident(self):
        config = self.config('alice', central=True)
        config['peers'] = [{'node': LOCAL_RUNTIME, 'client_config': config['local_worker_config']}]
        package, helper = self.canonical_runtime(config)
        helper.unlink()
        node = self.node(config)
        node._observe_runtime(force=True)
        node._incident(LOCAL_RUNTIME, 'connection_unavailable')
        native = self.incidents(node, LOCAL_RUNTIME, runtime=True)
        remote = self.incidents(node, LOCAL_RUNTIME)
        self.assertNotEqual(native['task_id'], remote['task_id'])
        with node.store.transaction() as db:
            tasks = [dict(row) for row in db.execute('SELECT input,context FROM tasks')]
            events = [dict(row) for row in db.execute('SELECT peer,operation,detail FROM node_events')]
        self.assertEqual(2, len(tasks))
        self.assertEqual(1, sum('坏 Shell' in task['input'] for task in tasks))
        self.assertTrue(any(json.loads(task['context'])['origin'].get('component') == LOCAL_RUNTIME for task in tasks))
        self.assertTrue(any(json.loads(task['context'])['origin'].get('peer') == LOCAL_RUNTIME for task in tasks))
        self.assertTrue(any(event['peer'] is None and event['operation'] == 'runtime_layout_degraded'
                            and json.loads(event['detail']).get('component') == LOCAL_RUNTIME for event in events))
        node._connected(LOCAL_RUNTIME)
        self.assertEqual(0, self.incidents(node, LOCAL_RUNTIME)['active'])
        self.assertEqual(1, self.incidents(node, LOCAL_RUNTIME, runtime=True)['active'])
        self.assertTrue(node.status()['runtime_attention_required'])

    def test_optional_incident_select_failure_does_not_stop_healthy_native_child(self):
        class HealthyWorker:
            def __init__(worker, *args, **kwargs):
                worker.stop = threading.Event()
            def run(worker):
                worker.stop.wait(5)
        node = self.node(self.config('alice', central=True, start_worker=True), worker_factory=HealthyWorker)
        node.start()
        transaction = node.store.transaction
        class AdvisoryFailure:
            def __init__(proxy, db):
                proxy.db = db
            def execute(proxy, statement, *args):
                if statement.startswith('SELECT active FROM node_runtime_incidents'):
                    raise OSError('PRIVATE_INCIDENT_READ_BODY')
                return proxy.db.execute(statement, *args)
        @contextlib.contextmanager
        def failed_optional_read():
            with transaction() as db:
                yield AdvisoryFailure(db)
        with patch.object(node.store, 'transaction', side_effect=failed_optional_read):
            snapshot = node.step()
        self.assertTrue(node.worker_thread.is_alive())
        self.assertFalse(node.worker.stop.is_set())
        self.assertEqual('unknown', snapshot['runtime_incident_status'])
        self.assertTrue(snapshot['runtime_attention_required'])
        self.assertNotIn('PRIVATE_INCIDENT_READ', json.dumps(snapshot))

    def test_legacy_runtime_fault_survives_layout_repair_upgrade_without_task_replay(self):
        config = self.config('alice', central=True)
        self.canonical_runtime(config)
        old = self.node(config)
        task = 'maintenance-' + digest(['alice', LOCAL_RUNTIME, 3])
        with old.store.transaction() as db:
            db.execute('INSERT INTO node_incidents VALUES(?,?,?,?,?,?)',
                       (LOCAL_RUNTIME, 3, 0, 'native_runtime_components_missing', task, self.now))
            db.execute('INSERT INTO node_events(peer,operation,code,detail,created) VALUES(?,?,?,?,?)',
                       (LOCAL_RUNTIME, 'runtime_layout_degraded', 'native_runtime_components_missing',
                        json.dumps({'episode': 3, 'maintenance_task': task}), self.now))
        old.stop()
        with patch('subprocess.Popen', side_effect=AssertionError('migration must not execute')):
            node = self.node(config)
            node._observe_runtime(force=True)
        incident = self.incidents(node, LOCAL_RUNTIME, runtime=True)
        self.assertEqual(1, incident['active'])
        self.assertEqual(task, incident['task_id'])
        self.assertEqual(0, self.incidents(node, LOCAL_RUNTIME)['active'])
        self.assertEqual('complete', node.status()['runtime_observation']['runtimes'][0]['layout'])
        self.assertTrue(node.status()['runtime_attention_required'])
        self.assertFalse(node.status()['runtime_execution_verified'])
        self.assertEqual(0, node.store.status()['tasks'].get('pending', 0))

    def test_legacy_fault_without_component_evidence_is_unknown_not_silent_recovery(self):
        config = self.config('alice', central=True)
        self.canonical_runtime(config)
        old = self.node(config)
        with old.store.transaction() as db:
            db.execute('INSERT INTO node_incidents VALUES(?,?,?,?,?,?)',
                       (LOCAL_RUNTIME, 1, 1, 'native_runtime_components_missing', None, self.now))
        node = self.node(config)
        node._observe_runtime(force=True)
        self.assertEqual('unknown', node.status()['runtime_incident_status'])
        self.assertTrue(node.status()['runtime_attention_required'])
        self.assertEqual(0, node.store.status()['tasks'].get('pending', 0))

    def test_legacy_printable_peer_name_is_not_reinterpreted_as_runtime_fault(self):
        config = self.config('alice', central=True)
        self.canonical_runtime(config)
        old = self.node(config)
        old._incident(LOCAL_RUNTIME, 'connection_unavailable')
        with old.store.transaction() as db:
            db.execute('UPDATE node_events SET operation=? WHERE peer=?', ('runtime_layout_degraded', LOCAL_RUNTIME))
        node = self.node(config)
        node._observe_runtime(force=True)
        self.assertIsNone(self.incidents(node, LOCAL_RUNTIME, runtime=True))
        self.assertEqual(1, self.incidents(node, LOCAL_RUNTIME)['active'])
        self.assertFalse(node.status()['runtime_attention_required'])
        self.assertEqual(1, node.store.status()['tasks']['pending'])

    def test_optional_schema_creation_failure_does_not_prevent_native_worker_start(self):
        class HealthyWorker:
            def __init__(worker, *args, **kwargs):
                worker.stop = threading.Event()
            def run(worker):
                worker.stop.wait(5)
        transaction = Store.transaction
        class AdvisoryFailure:
            def __init__(proxy, db):
                proxy.db = db
            def __getattr__(proxy, key):
                return getattr(proxy.db, key)
            def execute(proxy, statement, *args):
                if statement.startswith('CREATE TABLE IF NOT EXISTS node_runtime_incidents'):
                    raise OSError('PRIVATE_SCHEMA_ERROR_BODY')
                return proxy.db.execute(statement, *args)
        @contextlib.contextmanager
        def restricted_create(store):
            with transaction(store) as db:
                yield AdvisoryFailure(db)
        with patch.object(Store, 'transaction', restricted_create):
            node = self.node(self.config('alice', central=True, start_worker=True), worker_factory=HealthyWorker)
            node.start()
            snapshot = node.step()
        self.assertTrue(node.worker_thread.is_alive())
        self.assertFalse(node.worker.stop.is_set())
        self.assertEqual('unknown', snapshot['runtime_incident_status'])
        self.assertTrue(snapshot['runtime_attention_required'])
        self.assertNotIn('PRIVATE_SCHEMA_ERROR', json.dumps(snapshot))

    def test_reachable_peer_without_global_leader_is_not_a_transport_outage(self):
        alice, bob = self.pair()
        alice.step()
        bob.step()
        local, central = alice.status(), bob.status()
        self.assertTrue(local['a2a_reachable'])
        self.assertTrue(local['leader_reachable'])
        self.assertEqual('connected', local['mode'])
        self.assertTrue(central['a2a_reachable'])
        self.assertFalse(central['leader_reachable'])
        self.assertEqual('autonomous', central['mode'])
        self.assertTrue(central['local_work_allowed'])

    def test_worker_constructor_failure_and_unexpected_exit_have_durable_backoff(self):
        calls = []
        def failed(*args, **kwargs):
            calls.append(True)
            raise ValueError('credential-value-must-not-be-logged')
        config = self.config('alice', port=0, start_worker=True)
        node = self.node(config, worker_factory=failed)
        node.start()
        node.step()
        self.assertEqual(1, len(calls))
        self.assertEqual(1, node.store.get('node_worker_failure')['failures'])
        self.assertEqual(1, node.store.status()['tasks']['pending'])
        self.now += 3
        node.step()
        self.assertEqual(2, len(calls))
        self.assertEqual(2, node.store.get('node_worker_failure')['failures'])
        self.assertEqual(1, node.store.status()['tasks']['pending'])
        with node.store.transaction() as db:
            self.assertNotIn('credential-value-must-not-be-logged', str([dict(row) for row in db.execute('SELECT * FROM node_events')]))
        class ExitedWorker:
            def __init__(worker, *args, **kwargs):
                worker.stop = threading.Event()
            def run(worker):
                return
        node.worker_factory = ExitedWorker
        self.now += 5
        node.step()
        self.wait(lambda: node.store.get('node_worker_failure')['failures'] == 3)
        node.step()
        self.assertEqual(3, node.store.get('node_worker_failure')['failures'])

    def test_server_runtime_failure_is_not_reported_as_live(self):
        node = self.node(self.config('alice', port=0))
        node.start()
        node.server.shutdown()
        node.server_thread.join(timeout=3)
        with self.assertRaisesRegex(ValueError, 'local_node_server_stopped'):
            node.step()
        self.assertFalse(node.status()['local_server_alive'])

    def test_worker_runtime_failure_clears_only_after_stable_owned_heartbeat(self):
        class HeartbeatWorker:
            def __init__(worker, config, config_path=None):
                worker.config, worker.stop = config, threading.Event()
            def run(worker):
                Client(worker.config).request('/v1/heartbeat', {'capabilities': worker.config['capabilities']})
                worker.stop.wait(5)
        node = self.node(self.config('alice', port=0, start_worker=True), worker_factory=HeartbeatWorker)
        node.store.set('node_worker_failure', {'failures': 2, 'retry_at': 0})
        node._incident(LOCAL_WORKER, 'local_worker_runtime_failed', runtime=True)
        node._incident(LOCAL_WORKER, 'connection_unavailable')
        node._incident(LOCAL_RUNTIME, 'native_runtime_components_missing', runtime=True)
        node.start()
        self.wait(lambda: bool(node.store.status()['nodes']))
        node.step()
        self.assertEqual(2, node.store.get('node_worker_failure')['failures'])
        node.worker_started_at -= 31  # injected elapsed time, not inference
        node.step()
        self.assertEqual(0, node.store.get('node_worker_failure')['failures'])
        self.assertEqual(0, self.incidents(node, LOCAL_WORKER, runtime=True)['active'])
        self.assertEqual(1, self.incidents(node, LOCAL_WORKER)['active'])
        self.assertEqual(1, self.incidents(node, LOCAL_RUNTIME, runtime=True)['active'])
        self.assertFalse(node.status()['runtime_execution_verified'])

    def test_same_named_peer_reconnect_never_settles_owned_worker_failure(self):
        config = self.config('alice', central=True)
        config['peers'] = [{'node': LOCAL_WORKER, 'client_config': config['local_worker_config']}]
        node = self.node(config)
        node._worker_failed(ValueError('PRIVATE_ERROR'))
        node._incident(LOCAL_WORKER, 'connection_unavailable')
        owned = self.incidents(node, LOCAL_WORKER, runtime=True)
        peer = self.incidents(node, LOCAL_WORKER)
        self.assertNotEqual(owned['task_id'], peer['task_id'])
        self.assertEqual(2, node.store.status()['tasks']['pending'])
        node._connected(LOCAL_WORKER)
        self.assertEqual(1, self.incidents(node, LOCAL_WORKER, runtime=True)['active'])
        self.assertEqual(0, self.incidents(node, LOCAL_WORKER)['active'])
        self.assertTrue(node.status()['worker_attention_required'])
        with node.store.transaction() as db:
            event = db.execute('SELECT peer,operation,detail FROM node_events WHERE operation=?', ('worker_degraded',)).fetchone()
            task = db.execute('SELECT input,context FROM tasks WHERE id=?', (owned['task_id'],)).fetchone()
        self.assertIsNone(event['peer'])
        self.assertEqual(LOCAL_WORKER, json.loads(event['detail'])['component'])
        self.assertEqual(LOCAL_WORKER, json.loads(task['context'])['origin']['component'])
        self.assertIn('不等于原生 Shell', task['input'])
        self.assertNotIn('原生运行包组件缺失', task['input'])

    def test_legacy_worker_fault_preserves_task_without_replay_or_peer_rewrite(self):
        config = self.config('alice', central=True)
        old = self.node(config)
        task = 'maintenance-' + digest(['alice', LOCAL_WORKER, 4])
        with old.store.transaction() as db:
            db.execute('INSERT INTO node_incidents VALUES(?,?,?,?,?,?)',
                       (LOCAL_WORKER, 4, 0, 'local_worker_runtime_failed', task, self.now))
            db.execute('INSERT INTO node_events(peer,operation,code,detail,created) VALUES(?,?,?,?,?)',
                       (None, 'worker_failed', 'local_worker_runtime_failed', '{}', self.now))
            db.execute('INSERT INTO node_events(peer,operation,code,detail,created) VALUES(?,?,?,?,?)',
                       (LOCAL_WORKER, 'link_degraded', 'local_worker_runtime_failed',
                        json.dumps({'episode': 4, 'maintenance_task': task}), self.now))
        node = self.node(config)
        owned = self.incidents(node, LOCAL_WORKER, runtime=True)
        self.assertEqual(4, owned['episode'])
        self.assertEqual(task, owned['task_id'])
        self.assertEqual(1, owned['active'])
        self.assertEqual(0, self.incidents(node, LOCAL_WORKER)['active'])
        self.assertEqual(0, node.store.status()['tasks'].get('pending', 0))
        self.assertTrue(node.status()['worker_attention_required'])

    def test_ambiguous_legacy_worker_fault_is_unknown_not_peer_reinterpreted(self):
        for name, code in (('ambiguous', 'local_worker_runtime_failed'), ('actual-peer', 'connection_unavailable')):
            config = self.config(name, central=True)
            old = self.node(config)
            with old.store.transaction() as db:
                db.execute('INSERT INTO node_incidents VALUES(?,?,?,?,?,?)',
                           (LOCAL_WORKER, 1, 1, code, None, self.now))
            node = self.node(config)
            self.assertIsNone(self.incidents(node, LOCAL_WORKER, runtime=True))
            self.assertEqual('unknown' if name == 'ambiguous' else 'clear', node.status()['worker_incident_status'])
            self.assertEqual(1, self.incidents(node, LOCAL_WORKER)['active'])
            self.assertEqual(0, node.store.status()['tasks'].get('pending', 0))

    def test_legacy_worker_task_event_requires_owned_failure_source(self):
        config = self.config('alice', central=True)
        old = self.node(config)
        with old.store.transaction() as db:
            db.execute('INSERT INTO node_events(peer,operation,code,detail,created) VALUES(?,?,?,?,?)',
                       (LOCAL_WORKER, 'link_degraded', 'local_worker_runtime_failed',
                        json.dumps({'episode': 1, 'maintenance_task': None}), self.now))
        node = self.node(config)
        self.assertIsNone(self.incidents(node, LOCAL_WORKER, runtime=True))
        self.assertEqual('unknown', node.status()['worker_incident_status'])

    def test_worker_incident_write_failure_keeps_backoff_without_blocking_start(self):
        node = self.node(self.config('alice', central=True, start_worker=True), worker_factory=UnavailableBackend)
        with patch.object(node, '_incident', side_effect=OSError('PRIVATE_INCIDENT_WRITE')):
            node.start()
        self.assertEqual(1, node.store.get('node_worker_failure')['failures'])
        self.assertTrue(node.status()['worker_attention_required'])
        self.assertEqual('unknown', node.status()['worker_incident_status'])
        self.assertNotIn('PRIVATE_INCIDENT_WRITE', json.dumps(node.status()))
        node._observe_runtime(force=True)
        self.assertEqual('unknown', node.status()['worker_incident_status'])
        self.assertTrue(node.status()['worker_attention_required'])

    def test_worker_health_rejects_prestart_stale_future_and_wrong_node_heartbeats(self):
        class HealthyWorker:
            def __init__(worker, *args, **kwargs):
                worker.stop = threading.Event()
            def run(worker):
                worker.stop.wait(5)
        node = self.node(self.config('alice', central=True, start_worker=True), worker_factory=HealthyWorker)
        node._incident(LOCAL_WORKER, 'local_worker_runtime_failed', runtime=True)
        node.start()
        node.worker_started_at -= 31
        node.store.heartbeat('other-node', ['agent'])
        node._worker_healthy()
        self.assertFalse(node.worker_health_recorded)
        node.store.heartbeat('alice', ['agent', 'mesh.node:alice', 'leader'])
        for seen in (node.worker_started_clock - 1, self.now - 61, self.now + 1):
            with node.store.transaction() as db:
                db.execute('UPDATE nodes SET seen=? WHERE id=?', (seen, 'alice'))
            node._worker_healthy()
            self.assertFalse(node.worker_health_recorded)
            self.assertEqual(1, self.incidents(node, LOCAL_WORKER, runtime=True)['active'])
        node.store.heartbeat('alice', ['agent', 'mesh.node:alice', 'leader'])
        node._worker_healthy()
        self.assertTrue(node.worker_health_recorded)
        self.assertEqual(0, self.incidents(node, LOCAL_WORKER, runtime=True)['active'])
        node._worker_healthy()
        with node.store.transaction() as db:
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM node_events WHERE operation='worker_recovered'").fetchone()[0])

    def test_old_recovered_worker_incident_cannot_hide_new_optional_write_failure(self):
        node = self.node(self.config('alice', central=True))
        node._incident(LOCAL_WORKER, 'local_worker_runtime_failed', runtime=True)
        with node.store.transaction() as db:
            db.execute('UPDATE node_runtime_incidents SET active=0 WHERE peer=?', (LOCAL_WORKER,))
        with patch.object(node, '_incident', side_effect=OSError('PRIVATE_NEW_INCIDENT_WRITE')):
            node._worker_failed(ValueError('PRIVATE_FAILURE'))
        node._observe_runtime(force=True)
        self.assertEqual(0, self.incidents(node, LOCAL_WORKER, runtime=True)['active'])
        self.assertEqual(1, node.store.get('node_worker_failure')['failures'])
        self.assertEqual('unknown', node.status()['worker_incident_status'])
        self.assertTrue(node.status()['worker_attention_required'])
        self.assertNotIn('PRIVATE_', json.dumps(node.status()))

    def test_optional_worker_status_meta_failure_never_stops_healthy_child(self):
        class HealthyWorker:
            def __init__(worker, *args, **kwargs):
                worker.stop = threading.Event()
            def run(worker):
                worker.stop.wait(5)
        node = self.node(self.config('alice', central=True, start_worker=True), worker_factory=HealthyWorker)
        node.start()
        get = node.store.get
        def fail_worker_meta(key, *args):
            if key == 'node_worker_failure':
                raise OSError('PRIVATE_WORKER_META')
            return get(key, *args)
        with patch.object(node.store, 'get', side_effect=fail_worker_meta):
            snapshot = node.step()
        self.assertTrue(node.worker_thread.is_alive())
        self.assertFalse(node.worker.stop.is_set())
        self.assertEqual('unknown', snapshot['worker_incident_status'])
        self.assertTrue(snapshot['worker_attention_required'])
        self.assertNotIn('PRIVATE_WORKER_META', json.dumps(snapshot))

    def test_failure_generation_blocks_old_heartbeat_from_clearing_new_failure(self):
        class HealthyWorker:
            def __init__(worker, *args, **kwargs):
                worker.stop = threading.Event()
            def run(worker):
                worker.stop.wait(5)
        node = self.node(self.config('alice', central=True, start_worker=True), worker_factory=HealthyWorker)
        node.start()
        node.store.heartbeat('alice', ['agent', 'mesh.node:alice', 'leader'])
        node.worker_started_at -= 31
        node._worker_failed(ValueError('PRIVATE_NEW_FAILURE'))
        node._worker_healthy()
        self.assertEqual(1, node.store.get('node_worker_failure')['failures'])
        self.assertEqual(1, self.incidents(node, LOCAL_WORKER, runtime=True)['active'])
        self.assertFalse(node.worker_health_recorded)

    def test_optional_worker_recovery_write_failure_keeps_native_child_and_retries(self):
        class HealthyWorker:
            def __init__(worker, *args, **kwargs):
                worker.stop = threading.Event()
            def run(worker):
                worker.stop.wait(5)
        node = self.node(self.config('alice', central=True, start_worker=True), worker_factory=HealthyWorker)
        node._incident(LOCAL_WORKER, 'local_worker_runtime_failed', runtime=True)
        node.start()
        node.store.heartbeat('alice', ['agent', 'mesh.node:alice', 'leader'])
        node.worker_started_at -= 31
        transaction = node.store.transaction
        class AdvisoryFailure:
            def __init__(proxy, db):
                proxy.db = db
            def execute(proxy, statement, *args):
                if statement.startswith('UPDATE node_runtime_incidents SET active=0'):
                    raise OSError('PRIVATE_RECOVERY_WRITE')
                return proxy.db.execute(statement, *args)
        @contextlib.contextmanager
        def fail_recovery():
            with transaction() as db:
                yield AdvisoryFailure(db)
        with patch.object(node.store, 'transaction', side_effect=fail_recovery):
            node._worker_healthy()
        self.assertTrue(node.worker_thread.is_alive())
        self.assertFalse(node.worker.stop.is_set())
        self.assertFalse(node.worker_health_recorded)
        self.assertEqual(1, self.incidents(node, LOCAL_WORKER, runtime=True)['active'])
        self.assertEqual('unknown', node.status()['worker_incident_status'])
        node._worker_healthy()
        self.assertTrue(node.worker_health_recorded)
        self.assertEqual(0, self.incidents(node, LOCAL_WORKER, runtime=True)['active'])
        self.assertEqual('clear', node.status()['worker_incident_status'])

    def test_cli_runner_rechecks_private_config_before_start(self):
        config = self.config('bob', central=True)
        path = self.private('entry.json', config)
        with self.assertRaisesRegex(ValueError, 'changed_before_start'):
            run(dict(config, node_id='impostor'), path)
        with patch('assistant_mesh.node.Node.run_forever', return_value='stopped') as runner:
            self.assertEqual('stopped', run(config, path))
            runner.assert_called_once()


if __name__ == '__main__':
    unittest.main()
