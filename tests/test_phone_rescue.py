"""Independent synthetic phone and Pad sessions on the same loopback authority."""
import hashlib
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from assistant_mesh import phone_rescue, rescue_files
from assistant_mesh.networking import digest
from assistant_mesh.phone_authority import PhoneAuthority
from assistant_mesh.phone_http import handler
from assistant_mesh.server import API, ThreadingHTTPServer
from assistant_mesh.store import Conflict
from tests.test_enrollment_relay import owned
from tests.test_rescue_members import INVITE, OWNER, decision, publication


class PhoneRescueTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.now = 1000
        self.path = self.root / 'phone'
        self.credential = {device: uuid4().hex for device in ('mobile', 'tablet', 'plain')}
        self.config = dict(format='mesh-phone-authority/1', enabled=True, nodes=[])
        for device, token in self.credential.items():
            self.config['nodes'].append(dict(node_id=device, subject='subject-' + device, session_id='s-' + device,
                token_sha256=hashlib.sha256(token.encode()).hexdigest(), enabled=True, capabilities=[],
                scope=['phone:node'], enrollment={'fixture': True}))
        self.mobile, self.tablet, self.plain = self.config['nodes']
        self.mobile['rescue_view'] = {'peer': '书房电脑'}
        self.tablet['rescue_view'] = {'other': 'Notebook'}
        owned(self.path, self.config)
        token = self.root / 'endpoint-token'
        owned(token, uuid4().hex.encode())
        endpoint = self.root / 'control'
        owned(endpoint, dict(control_url='https://private.invalid', token_file=str(token)))
        self.api = API(dict(database=str(self.root / 'ledger'), peers=[], node_id='authority',
                            ingress={'owner_id': 'owner'}, rescue=dict(mesh_id='mesh', owner_binding='owner'),
                            session_nodes=dict(mesh_id='mesh', subjects={
                                'existing': {'capabilities': ['agent'], 'visible_nodes': {}}}),
                            rescue_routes={'peer': {'generation': 1, 'paths': {
                                'private-path-name': dict(kind='wifi', control=str(endpoint))}}}))
        self.api.store.clock = lambda: self.now
        self.service = PhoneAuthority(self.api, self.path)
        self.members = self.api.rescue
        for device in self.credential:
            self.connect(device)
        self.register('peer', 'device', 'check-1')
        self.register('other', 'separate-private-device', 'check-2')

    def register(self, target, device, check):
        args = dict(node_id=target, device_id=device, operation_id=check)
        self.members.dispatch('invite', dict(INVITE, request_id='invite-' + target, **args), peer=OWNER)
        self.members.register(publication(node_id=target, operation_id=check), decision(**args))
        self.members.dispatch('grant', dict(node_id=target, version=2, request_id='grant-' + target,
            expires_at=1090, capability_id='device.query', action='disk'), peer=OWNER)

    def connect(self, device):
        return self.service.node(self.credential[device], dict(action='mesh_connect', arguments=dict(
            session_id='s-' + device, control_id=uuid4().hex, capabilities=[])))

    def call(self, device='mobile', **kwargs):
        args = dict(session_id='s-' + device)
        args.update(kwargs)
        return self.service.node(self.credential[device], dict(action='mesh_rescue_status', arguments=args))

    def device(self):
        return self.call()['rescue']['devices'][0]

    def observe(self):
        paths = self.api.rescue_calls.paths
        paths.discover('peer', 1, 'private-path-name', 'wifi')
        return paths.observe('peer', 1, 'private-path-name', authenticated_node='peer', capabilities=['device.query'],
                             latency_ms=5, throughput_bps=1000000, ttl=12)

    def test_loopback_private_foreground_views_and_token_isolation(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler(self.service, 'https://mesh.example.test',
                                                              trusted_proxy_peers=('127.0.0.1',)))
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=.01), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(device, **fields):
            conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            args = dict(session_id='s-' + device)
            args.update(fields)
            conn.request('POST', '/phone/node', json.dumps(dict(action='mesh_rescue_status', arguments=args)),
                         headers={'Host': 'mesh.example.test', 'X-Forwarded-Proto': 'https',
                                  'Authorization': 'Bearer ' + self.credential[device], 'Content-Type': 'application/json'})
            response = conn.getresponse()
            self.assertEqual(response.getheader('Cache-Control'), 'no-store')
            body = json.loads(response.read().decode())
            conn.close()
            return response.status, body

        with patch.object(self.api.rescue_calls, 'probe') as probe:
            for device, expected in [('mobile', '书房电脑'), ('tablet', 'Notebook')]:
                status, reply = request(device)
                self.assertEqual(status, 200)
                self.assertEqual([d['label'] for d in reply['rescue']['devices']], [expected])
                self.assertEqual(reply['rescue']['node_id'], device)
                self.assertEqual(reply['rescue']['session_id'], 's-' + device)
                self.assertEqual(reply['rescue']['authority_id'], 'authority')
            for added in [dict(session_id='s-tablet'), dict(node_id='other'), dict(role='operator'),
                          dict(action='leave'), dict(operation_id=uuid4().hex)]:
                self.assertEqual(request('mobile', **added)[0], 403)
            self.assertEqual(request('plain')[0], 403)
            probe.assert_not_called()

    def test_observation_expires_and_passive_view_cannot_trigger_network(self):
        self.observe()
        self.assertEqual(self.call()['rescue']['ttl_ms'], 12000)
        first = self.device()
        self.assertEqual(first['connection'], 'connected')
        self.assertEqual(first['links'], [dict(kind='wifi', latency_ms=5, throughput_bps=1000000,
                                               stability=1.0, last_used=False)])
        self.assertEqual(first['capabilities'], [dict(capability='device.query', total=1, granted=1,
                                                      verified=1, usable=1)])
        self.now += 13
        self.assertEqual(self.device()['connection'], 'probing')
        self.now += 7200
        with self.assertRaises(Conflict):
            self.device()
        self.connect('mobile')
        self.assertEqual(self.device()['connection'], 'passive')
        self.assertEqual(self.device()['capabilities'][0]['verified'], 0)
        self.assertEqual(self.device()['links'], [])

    def test_redacted_in_flight_then_successor_no_raw_actor_or_task(self):
        path = self.observe()
        op = uuid4().hex
        self.api.store.heartbeat('sensitive-worker', ['rescue.use'])
        self.api.store.create_task('unrelated-private-text', ['rescue.use'])
        task = self.api.store.claim('sensitive-worker')
        actor = dict(role='worker', task_id=task['id'], node='sensitive-worker', epoch=task['epoch'])
        with self.api.store.transaction() as db:
            self.api.rescue_calls._start(db, 'peer', 1, op, 'device.query', 'disk', actor, path,
                                          digest(['rescue.query', actor, 1, 'disk']))
        first = self.device()
        self.assertEqual(first['receipt'], dict(operation_id=op, capability='device.query',
                                                state='unknown', handoff='running'))
        self.assertEqual(first['pending'], 1)
        self.assertTrue(first['links'][0]['last_used'])
        self.now += 91
        self.api.store.heartbeat('next-worker', ['rescue.use'])
        next_task = self.api.store.claim('next-worker')
        self.assertEqual(next_task['id'], task['id'])
        self.connect('mobile')
        self.api.rescue_calls._finish('peer', op, {'sensitive': 'private-output'})
        second = self.device()
        self.assertEqual(second['pending'], 0)
        self.assertEqual(second['receipt']['state'], 'finished')
        self.assertEqual(second['receipt']['handoff'], 'taken_over')
        for value in [task['id'], 'sensitive-worker', 'next-worker', 'private-output', 'private-path-name',
                      'private.invalid', 'unrelated-private-text', 'disk', 'check-1', 'device_id', 'peer']:
            self.assertNotIn(value, json.dumps([first, second]))

    def test_dedicated_file_summary_stops_on_exit(self):
        op = uuid4().hex
        with self.api.store.transaction() as db:
            self.api.store._set(db, rescue_files._latest('peer', 1), op)
            self.api.store._set(db, rescue_files._key('peer', op), dict(operation_id=op, node_id='peer', generation=1,
                file_id='private-alias', path_id='private-path-name', offset=30, size=60, updated_at=1000,
                prefix_sha256='private-hash', state='partial', selection_reason='path_changed'))
        self.assertEqual(self.device()['file'], dict(operation_id=op, offset=30, size=60,
                                                      state='partial', selection_reason='path_changed'))
        self.members.dispatch('leave', dict(node_id='peer', version=3, request_id='leave'), peer=OWNER)
        row = self.device()
        self.assertEqual(row['state'], 'left')
        self.assertIsNone(row['file'])
        self.assertIsNone(row['receipt'])
        self.assertEqual(row['capabilities'], [])
        self.assertEqual(row['links'], [])

    def test_read_rechecks_private_permission_and_disallows_implicit_widening(self):
        original = phone_rescue._device
        def revoke(*args):
            result = original(*args)
            self.mobile.pop('rescue_view')
            owned(self.path, self.config)
            return result
        with patch.object(phone_rescue, '_device', side_effect=revoke):
            with self.assertRaises(PermissionError):
                self.device()
        with self.assertRaises(PermissionError):
            self.device()
        self.mobile['rescue_view'] = {'other': 'Added'}
        owned(self.path, self.config)
        with self.assertRaises(PermissionError):
            self.device()
        self.assertEqual(self.call('tablet')['rescue']['devices'][0]['label'], 'Notebook')

    def test_changed_installation_or_unverified_path_never_reported_as_live(self):
        self.observe()
        self.api.config['rescue_routes']['peer']['paths'].clear()
        self.assertEqual(self.device()['links'], [])
        self.assertNotEqual(self.device()['connection'], 'connected')
        self.service.sessions.mesh_id = 'other'
        with self.assertRaises(PermissionError):
            self.call()

    def test_owner_reload_enables_exact_original_session_without_pairing_or_new_task(self):
        self.plain['rescue_view'] = {'peer': 'Laptop'}
        owned(self.path, self.config)
        with self.assertRaises(PermissionError):
            self.call('plain')
        result = self.service.reload_installed(hashlib.sha256(self.path.read_bytes()).hexdigest())
        self.assertTrue(result['identity_preserved'])
        self.assertFalse(result['credentials_rotated'])
        self.assertEqual(self.call('plain')['rescue']['devices'][0]['label'], 'Laptop')
        self.assertEqual(self.device()['label'], '书房电脑')
        with self.api.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM tasks').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM mesh_executions').fetchone()[0], 0)
        self.plain['rescue_view'] = {}
        owned(self.path, self.config)
        with self.assertRaises(PermissionError):
            self.call('plain')

    def test_credential_and_session_expiry_fence_withdrawn_view(self):
        self.now += 59
        self.assertEqual(self.call()['rescue']['ttl_ms'], 1000)
        self.now += 1
        with self.assertRaises(Conflict):
            self.call()
        self.connect('mobile')
        self.connect('tablet')
        self.mobile['enabled'] = False
        owned(self.path, self.config)
        with self.assertRaises(PermissionError):
            self.call()
        self.assertEqual(len(self.call('tablet')['rescue']['devices']), 1)

    def test_proxy_or_file_access_cannot_be_inferred_from_shell_or_query(self):
        paths = self.api.rescue_calls.paths
        paths.discover('peer', 1, 'stale-token', 'ssh')
        paths.observe('peer', 1, 'stale-token', authenticated_node='peer',
                      capabilities=['shell', 'file.read', 'device.query'], ttl=12)
        row = self.device()
        self.assertEqual(row['links'], [])
        self.assertEqual(row['connection'], 'unconfirmed')
        self.assertEqual(row['capabilities'][0]['usable'], 0)

    def test_allowlist_validation(self):
        for view in [None, [], {'*': '../path'}, {'peer': 'https://example.invalid'},
                     {'peer': 'Same', 'other': 'Same'}, {str(i): str(i) for i in range(17)}]:
            with self.assertRaises(ValueError):
                phone_rescue.validate_view(view)
