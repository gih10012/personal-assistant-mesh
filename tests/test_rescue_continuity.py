"""One original task over authenticated loopback, synthetic accounts and two mobile sessions."""
import hashlib
import json
from queue import Queue
import threading
import time
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from assistant_mesh import rescue_files
from assistant_mesh.device_query import transmit_query
from assistant_mesh.governance_worker import make_worker
from assistant_mesh.leader_governance import Governance
from assistant_mesh.phone_authority import PhoneAuthority
from assistant_mesh.quota_recovery import binding
from assistant_mesh.rescue_file_rpc import CHUNK, ControlSource
from assistant_mesh.server import serve
from assistant_mesh.worker import Client, Worker
from tests.test_leader_governance import FakeCodex, POLICY, rating
from tests.test_quota_recovery import SCOPE, quota
from tests.test_rescue_file_rpc import ExportFixture
from tests.test_rescue_members import INVITE, OWNER, decision, publication


class RescueContinuityTests(ExportFixture, TestCase):
    def setUp(self):
        super().setUp()
        # Move the synthetic lease clock forward without sleeping. The final
        # file operation reuses the same writer with its normal system clock.
        self.now = int(time.time()) - 95
        self.peer['capabilities'].append('device.query')
        endpoint = self.start()
        self.destination = self.root / 'private-inbox'
        self.destination.mkdir(mode=0o700)
        self.devices, self.workers = {}, {}
        self.config = dict(
            database=str(self.root / 'ledger'), node_id='authority', port=0, peers=[],
            ingress=dict(owner_id='owner'),
            session_nodes=dict(mesh_id='mesh', subjects={
                'existing': dict(capabilities=['agent'], visible_nodes={})}),
            rescue=dict(owner_binding='owner', mesh_id='mesh'),
            rescue_routes={'peer': dict(generation=1, paths=dict(local=dict(kind='wifi', control=endpoint)))},
            rescue_files={'peer': {'note': dict(directory=str(self.destination), manifest=self.spec,
                                                routes=dict(local=dict(kind='wifi', control=endpoint)))}})
        for name, value in [('instances', []), ('quotas', {'first-home': quota(self.now + 600)})]:
            stub = patch.object(FakeCodex, name, value)
            stub.start()
            self.addCleanup(stub.stop)
        for name in ('first', 'second', 'third'):
            policy = Governance(self.root / (name + '.db'), POLICY, clock=lambda: self.now)
            worker = dict(node_id=name, capabilities=['agent', 'rescue.use'],
                          codex=dict(workspace='/unused', auth_home=name+'-home', egress_id='test-'+name),
                          codex_accounts=[dict(auth_home=name+'-home', account_id=name)])
            token = self.private(name+'-token', uuid4().hex)
            self.config['peers'].append(dict(role='worker', node=name, token_file=token,
                capabilities=worker['capabilities'], rescue_nodes=['peer'],
                model_recovery=binding(policy, worker, [SCOPE])))
            self.workers[name] = (make_worker(Worker, FakeCodex, policy, scopes=[SCOPE]), worker, token)
        self.installed = self.private('authority', self.config)
        ready = Queue()
        thread = threading.Thread(target=serve, args=(self.config, lambda srv, api, _: ready.put((srv, api))),
                                  daemon=True)
        thread.start()
        server, self.api = ready.get(timeout=5)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        self.url = 'http://127.0.0.1:' + str(server.server_port)
        self.api.store.clock = lambda: self.now
        self.members = self.api.rescue
        self.authorize('device.query', 'disk', 'original-query-check', 0)
        self.authorize('file.read', 'note', self.spec['verification_id'], 3)

    def authorize(self, capability, action, op, version):
        cap = dict(capability_id=capability, action=action, expires_at=self.now + 500)
        params = dict(cap, operation_id=op)
        self.members.dispatch('invite', dict(INVITE, version=version, request_id='invite-'+op, **params), peer=OWNER)
        self.members.register(publication(**params), decision(**params))
        self.members.dispatch('grant', dict(cap, node_id='peer', version=version+2, request_id='grant-'+op), peer=OWNER)

    def worker(self, name):
        cls, config, token = self.workers[name]
        return cls(config, client=Client(dict(control_url=self.url, token_file=token)))

    def claim(self, name, epoch):
        worker = self.worker(name)
        worker.heartbeat()
        worker.current = worker.client.request('/v1/claim', {})['task']
        self.assertEqual((self.task, epoch, epoch), tuple(worker.current[k] for k in ('id', 'epoch', 'attempts')))
        worker.open_backend().close()
        return worker

    def request(self, worker, action, **extra):
        args = dict(node_id='peer', generation=1, query='disk', **extra)
        command = dict(action='rescue', arguments=dict(action=action, arguments=args))
        reply = worker.on_tool(dict(tool='mesh', arguments=command))
        return json.loads(reply['contentItems'][0]['text'])

    def connect(self):
        self.devices = {name: uuid4().hex for name in ('phone', 'pad')}
        policy = dict(format='mesh-phone-authority/1', enabled=True, nodes=[])
        for name, token in self.devices.items():
            policy['nodes'].append(dict(node_id=name, session_id='s-'+name, enabled=True,
                subject='subject-'+name, capabilities=[], token_sha256=hashlib.sha256(token.encode()).hexdigest(),
                scope=['phone:node'], enrollment={'fixture': True}, rescue_view={'peer': 'Companion'}))
        self.phone = PhoneAuthority(self.api, self.private('mobile-config', policy))
        for name, token in self.devices.items():
            self.phone.node(token, dict(action='mesh_connect', arguments=dict(
                session_id='s-'+name, control_id=uuid4().hex, capabilities=[])))

    def view(self, name):
        result = self.phone.node(self.devices[name], dict(action='mesh_rescue_status',
            arguments=dict(session_id='s-'+name)))['rescue']
        self.assertEqual(result['node_id'], name)
        for value in [str(self.root), self.task, self.token, 'available_bytes', self.body[:18].decode(), 'auth_home']:
            self.assertNotIn(value, json.dumps(result))
        return result['devices'][0]

    def test_quota_then_lost_ack_then_takeover_file_resume_and_exit(self):
        calls = self.api.rescue_calls
        calls.probe('peer', 1)
        self.task = self.api.store.create_task('synthetic', ['agent', 'rescue.use'],
            context=dict(session_scope=SCOPE, governance=rating()))
        self.assertTrue(self.worker('first').run_once())
        self.assertFalse(self.worker('first').run_once())
        second = self.claim('second', 2)
        operation = uuid4().hex

        def lose_ack(request, *args, **kwargs):
            receipt = transmit_query(request, *args, **kwargs)
            if request['operation_id'] == operation and not request['status_only']:
                raise TimeoutError('synthetic lost response')
            return receipt

        with patch('assistant_mesh.device_query.disk_usage', return_value={'available_bytes': 31}) as sample, \
                patch('assistant_mesh.rescue_operations.transmit_query', side_effect=lose_ack):
            self.assertEqual('unknown', self.request(second, 'query', operation_id=operation)['state'])
            self.now += 91
            self.assertFalse(self.worker('first').run_once())
            third = self.claim('third', 3)
            self.assertEqual([operation], self.request(third, 'handoff')['pending'])
            self.assertEqual('not_submitted', self.request(third, 'query', operation_id=uuid4().hex)['state'])
            calls.probe('peer', 1)
            reply = self.request(third, 'query', operation_id=operation, status_only=True)
            self.assertEqual(reply['actor']['node'], 'second')
            self.assertEqual(reply['result']['sample']['value']['available_bytes'], 31)
            self.assertEqual(1, sample.call_count)
        self.api.store.clock = time.time
        self.connect()
        self.assertEqual('taken_over', self.view('phone')['receipt']['handoff'])
        self.assertEqual(operation, self.view('pad')['receipt']['operation_id'])
        third.client.request('/v1/task/update', dict(id=self.task, epoch=3, status='completed'))
        self.assertEqual('completed', self.view('pad')['receipt']['handoff'])

        read = ControlSource.read

        def drop_after_first(source, offset, count):
            if offset:
                raise ConnectionError('synthetic disconnect')
            return read(source, offset, count)
        with patch.object(ControlSource, 'read', drop_after_first):
            progress = rescue_files.execute(self.installed, 'fetch', 'peer', self.op, file_id='note')
        self.assertEqual(progress['state'], 'partial')
        self.assertEqual(CHUNK, self.view('phone')['file']['offset'])
        self.assertFalse((self.destination / (self.op + '-note')).exists())
        finished = rescue_files.execute(self.installed, 'resume', 'peer', self.op)
        self.assertEqual('finished', finished['state'])
        self.assertEqual(self.body, (self.destination / (self.op + '-note')).read_bytes())
        tablet = self.view('pad')
        self.assertEqual(self.op, tablet['file']['operation_id'])
        self.assertEqual(len(self.body), tablet['file']['offset'])
        self.assertEqual('finished', tablet['receipt']['state'])
        self.members.dispatch('leave', dict(node_id='peer', version=6, request_id='exit'), peer=OWNER)
        with patch.object(ControlSource, 'read') as offline:
            self.assertEqual('left', self.view('phone')['state'])
            self.assertIsNone(self.view('pad')['file'])
            self.assertEqual(finished, rescue_files.execute(self.installed, 'file-status', 'peer', self.op))
            self.assertEqual('finished', calls.operation('peer', operation)['state'])
            offline.assert_not_called()
