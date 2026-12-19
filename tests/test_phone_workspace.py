import base64
import hashlib
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from assistant_mesh.allocations import Allocations
from assistant_mesh.ingress import Ingress
from assistant_mesh.ingress_backend import LocalIngressBackend
from assistant_mesh.ingress_results import IngressResults
from assistant_mesh.phone_authority import PhoneAuthority
from assistant_mesh.phone_http import start
from assistant_mesh.phone_workspace import (ASSIGNMENT, ASSIGNMENT_STATUS, FORMAT, READ, SCHEDULED_SUFFIX,
                                           STATUS, SUFFIX, VERIFIER, WRITE)
from assistant_mesh.phone_workspace_handoff import CANCEL, FORMAT as HANDOFF_FORMAT, HANDOFF
from assistant_mesh.resources import Registry, _json
from assistant_mesh.server import ThreadingHTTPServer
from assistant_mesh.session_nodes import LocalSessionNodes
from assistant_mesh.store import Conflict, Store
from tests import test_phone_authority as fixture
from tests.test_enrollment_relay import owned


class PhoneWorkspaceTest(unittest.TestCase):
    def test_authentication_observation_and_original_write_receipt(self):
        self.workspace_write(scheduled=False)

    def test_scheduled_window_uses_the_original_grant_and_isolates_presence(self):
        self.workspace_write(scheduled=True)

    def workspace_write(self, scheduled):
        handset = fixture.PhoneAuthorityTests()
        handset.setUp()
        self.addCleanup(handset.tearDown)
        node = handset.config['nodes'][0]
        policy = handset.config_path.with_name('workspace-owner.json')
        owned(policy, {'format': FORMAT, 'node_id': node['node_id'], 'session_id': node['session_id']})
        handset.api.session_nodes = LocalSessionNodes(handset.service.sessions.backend, {
            'existing-chat': {'capabilities': ['agent'], 'visible_nodes': {}}})
        f = handset.original
        with patch.object(f.registry, 'advertise', side_effect=TypeError('frozen registry has no health parameter')):
            handset.service = PhoneAuthority(handset.api, handset.config_path)
        cap = node['node_id'] + SUFFIX
        self.assertTrue(handset.call(STATUS)['workspace']['enabled'])
        self.assertFalse(f.registry.describe(cap)['available'])
        session = node['node_id'] + SCHEDULED_SUFFIX

        def call(action, **args):
            if not scheduled:
                return handset.call(action, **args)
            return handset.service.node(fixture.NODE_TOKEN, {
                'action': action, 'arguments': dict(args, session_id=session)})

        def report(action, report_id, **args):
            return call('mesh_work_report', report_id=report_id,
                        provider={'action': action, 'arguments': args})['provider']

        if scheduled:
            with self.assertRaises(PermissionError):
                call('mesh_connect', control_id='scheduled-gui-rejected', capabilities=[cap, 'target'])
            online = call('mesh_connect', control_id='workspace-ready', capabilities=[cap])['session']
            self.assertEqual('work-scheduler', online['lifecycle'])
            self.assertEqual([cap], online['managed_capabilities'])
            handset.call('mesh_node_update', control_id='foreground-offline', online=False, capabilities=[], agent_state='idle')
        else:
            call('mesh_connect', control_id='workspace-ready', capabilities=['target', cap])
        self.assertTrue(f.registry.describe(cap)['available'])
        f.registry.trusted_verifiers |= {VERIFIER}
        f.binding(cap)

        task = {'task_id': f.task['id'], 'task_epoch': f.task['epoch']}
        path = 'agent-note.txt'
        content = b'original workspace data'
        size = len(content)
        digest = hashlib.sha256(content).hexdigest()
        inputs = {'bytes': size, 'sha256': digest, 'base64': base64.b64encode(content).decode()}
        scope = dict(task, path=path)
        f.registry.request_grant(f.actor, cap, WRITE, scope, request_id='workspace-owner-grant')
        grant = f.registry.grant('operator', 'workspace-owner-grant')['id']
        selection = {'capability_id': cap, 'epoch': 1, 'action': WRITE, 'scope': scope,
                     'workload': {'path': path, 'input': inputs}, 'grant_id': grant}
        with self.assertRaises(ValueError):
            handset.service.workspace.observe(f.actor, dict(task, selection=dict(selection,
                workload={'path': '../escape', 'input': inputs})))
        observation = handset.service.workspace.observe(f.actor, dict(task, selection=selection))
        selection['observations'] = [observation]
        op = 'original-workspace-write'
        f.reserve(operation=op, plan={'target': cap, 'selections': [selection]})
        pulled = call('mesh_work_pull', pull_id='original-workspace-pull')['dispatch']
        self.assertEqual([op], [row['operation_id'] for row in pulled])
        args = {'operation_id': op, 'capability_id': cap, 'receipt_id': 'original-device-write'}
        accepted = report('accept', 'original-workspace-accept', epoch=pulled[0]['epoch'], **args)
        started = report('start', 'first-start', epoch=accepted['epoch'], **args)
        self.assertTrue(started['execute_once'])
        repeated = report('start', 'same-operation-repeat', epoch=accepted['epoch'], **args)
        self.assertFalse(repeated['execute_once'])
        if scheduled:
            verified = report('result', 'original-workspace-result', result=inputs, **args)
            evidence = {'resource_quiescent': True, 'result_reference': verified['result_reference'],
                        'sha256': digest, 'bytes': size, 'adapter_handle': 'harmony-native-v1', 'invocation_nonce': 'once'}
            completed = report('settle', 'original-workspace-settlement', epoch=started['epoch'],
                               outcome='completed', evidence=evidence, **args)
            self.assertEqual('completed', completed['state'])
            self.assertEqual(args['receipt_id'], completed['receipt_id'])
            handset.call('mesh_node_update', control_id='foreground-capabilities', capabilities=['target', cap])
            call('mesh_node_update', control_id='scheduled-finished', capabilities=[], online=False, agent_state='idle')
            stale = call('mesh_connect', control_id='workspace-ready', capabilities=[cap])['session']
            self.assertEqual('offline', stale['network']['state'])
            with self.assertRaises(Conflict):
                call('mesh_work_pull', pull_id='after-scheduled-finished')
            self.assertIn(cap, handset.call('mesh_discover')['session']['managed_capabilities'])
            self.assertTrue(f.registry.describe(cap)['available'])
        policy.unlink()
        self.assertFalse(handset.call(STATUS)['workspace']['enabled'])
        self.assertEqual('completed' if scheduled else 'running', f.bridge.inspect(f.actor, op)['state'])


class PhoneWorkspaceAssignmentTest(unittest.TestCase):
    def setUp(self):
        self.handset = fixture.PhoneAuthorityTests()
        self.handset.setUp()
        self.addCleanup(self.handset.tearDown)
        self.f = self.handset.original
        node = self.handset.config['nodes'][0]
        self.cap = node['node_id'] + SUFFIX
        self.scheduled = node['node_id'] + SCHEDULED_SUFFIX
        self.peer = {'role': 'worker', 'node': self.f.actor[5:]}
        owned(self.handset.config_path.with_name('workspace-owner.json'),
              {'format': FORMAT, 'node_id': node['node_id'], 'session_id': node['session_id']})
        self.install(self.f.store, self.f.registry, self.f.bridge)
        self.handset.call('mesh_connect', control_id='first-workspace-presence', capabilities=['target', self.cap])
        self.f.binding(self.cap)

    def install(self, store, registry, allocations):
        owner = {'owner_id': 'owner-fixture'}
        backend = LocalIngressBackend(Ingress(store, 'authority-fixture', owner),
                                      IngressResults(store, 'authority-fixture', owner))
        sessions = LocalSessionNodes(backend, {'existing-chat': {'capabilities': ['agent'], 'visible_nodes': {}}})
        api = SimpleNamespace(store=store, resources=registry, allocations=allocations,
                              session_nodes=sessions, dispatch=lambda *args: None)
        # The ready hook requires a fixed port in installations. Let the test
        # listener claim a free loopback port from the OS instead.
        with patch('assistant_mesh.phone_http.ThreadingHTTPServer',
                   side_effect=lambda addr, handler: ThreadingHTTPServer((addr[0], 0), handler)):
            server, self.handset.service = start(api, self.handset.config_path, origin='https://mesh.example.test', port=22080)
        self.api, self.server = api, server
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def request(self, op, action=WRITE):
        task = {'task_id': self.f.task['id'], 'task_epoch': self.f.task['epoch']}
        scope = dict(task, path='test-file')
        self.f.registry.request_grant(self.f.actor, self.cap, action, scope, request_id=op + '-grant')
        grant = self.f.registry.grant('operator', op + '-grant')['id']
        data = b'queued write'
        blob = {'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest(),
                'base64': base64.b64encode(data).decode()}
        workload = {'path': scope['path'], 'input': blob} if action == WRITE else {'path': scope['path'], 'max_bytes': 64}
        selection = {'capability_id': self.cap, 'epoch': 1, 'action': action, 'scope': scope,
                     'grant_id': grant, 'workload': workload}
        return dict(task, operation_id=op, selection=selection)

    def offline(self):
        self.handset.call('mesh_node_update', control_id='offline', capabilities=[], online=False, agent_state='idle')
        self.assertFalse(self.f.registry.describe(self.cap)['available'])

    def call(self, action, **args):
        return self.handset.service.node(fixture.NODE_TOKEN, {
            'action': action, 'arguments': dict(args, session_id=self.scheduled)})

    def status(self, op):
        return self.api.dispatch('POST', ASSIGNMENT_STATUS, {'operation_id': op}, self.peer)['state']

    def handoff(self, op, action=WRITE):
        # Durable intake may retain existing capacity, never auto-renew it.
        self.f.bridge.renew_pool('operator', 'shared', 1, lease_seconds=86400)
        task = {'task_id': self.f.task['id'], 'task_epoch': self.f.task['epoch']}
        scope = dict(task, path='test-file')
        data = b'durable queued write'
        blob = {'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest(),
                'base64': base64.b64encode(data).decode()}
        workload = {'path': scope['path'], 'input': blob} if action == WRITE else {'path': scope['path'], 'max_bytes': 64}
        selection = {'capability_id': self.cap, 'epoch': 1, 'action': action, 'scope': scope, 'workload': workload}
        node = self.handset.config['nodes'][0]
        rule = {'operation_id': op, 'task_id': task['task_id'], 'actor': self.f.actor, 'action': action,
                'path': scope['path'], 'workload_sha256': hashlib.sha256(_json(workload, 'test').encode()).hexdigest(),
                'expires_at': int(self.f.now + 21600)}
        self.policy = self.handset.config_path.with_name('workspace-handoff-owner.json')
        owned(self.policy, {'format': HANDOFF_FORMAT, 'node_id': node['node_id'], 'session_id': node['session_id'],
                            'operations': [rule]})
        return dict(task, operation_id=op, selection=selection)

    def restart(self):
        self.server.shutdown()
        self.server.server_close()
        store = Store(self.f.store.path, clock=lambda: self.f.now, recover_inflight=False)
        registry = Registry(store)
        self.install(store, registry, Allocations(store, registry))
        return store

    def test_handoff_releases_source_lease_and_survives_leader_change_and_owner_controls(self):
        request = self.handoff('durable-original-write')
        self.offline()
        grants_before = self.f.row_count('capability_grants')
        old_epoch = self.f.task['leader_epoch']
        queued = self.api.dispatch('POST', HANDOFF, request, self.peer)
        self.assertEqual(('queued', old_epoch), (queued['state'], queued['source_leader_epoch']))
        self.assertEqual(queued, self.api.dispatch('POST', HANDOFF, request, self.peer))
        with self.assertRaises(Conflict):
            self.f.store.update_task(request['task_id'], self.peer['node'], request['task_epoch'])
        self.assertEqual(0, self.f.row_count('managed_allocations'))
        self.assertEqual(grants_before, self.f.row_count('capability_grants'))

        store = self.restart()
        self.f.now += 14400
        store.heartbeat('new-leader', ['agent', 'leader'])
        self.assertIsNone(store.claim('new-leader'))
        self.assertGreater(store.elect()['epoch'], old_epoch)
        self.assertEqual('queued', self.status(request['operation_id']))
        self.assertEqual('paused', store.control_task(request['task_id'], 'pause')['status'])
        self.assertEqual('paused', self.status(request['operation_id']))
        self.assertEqual('waiting_remote', store.control_task(request['task_id'], 'resume')['status'])
        self.assertEqual('queued', self.status(request['operation_id']))
        self.assertIsNone(store.claim('new-leader'))
        cancelled = self.api.dispatch('POST', CANCEL, {'operation_id': request['operation_id']}, {'role': 'operator'})
        self.assertEqual('cancelled', cancelled['state'])
        self.assertEqual(cancelled, self.api.dispatch('POST', HANDOFF, request, self.peer))
        self.assertEqual('needs_review', store.task_status(request['task_id'])['status'])

    def test_handoff_does_not_take_an_unsettled_native_turn(self):
        request = self.handoff('durable-guarded-read', READ)
        self.offline()
        store = self.f.store
        task_id, epoch, node = request['task_id'], request['task_epoch'], self.peer['node']
        store.update_task(task_id, node, epoch, checkpoint={'side_effect_started': True})
        with self.assertRaises(PermissionError):
            self.api.dispatch('POST', HANDOFF, request, {'role': 'worker', 'node': 'foreign'})
        staged = self.api.dispatch('POST', HANDOFF, request, self.peer)
        self.assertEqual('staged', staged['state'])
        self.assertEqual('running', store.task_status(task_id)['status'])
        store.update_task(task_id, node, epoch, checkpoint={'side_effect_started': False}, status='completed')
        self.assertEqual('queued', self.status(request['operation_id']))
        self.assertEqual('waiting_remote', store.task_status(task_id)['status'])

    def wake_handoff(self, request):
        self.offline()
        self.api.dispatch('POST', HANDOFF, request, self.peer)
        store = self.restart()
        self.f.now += 14400
        store.heartbeat('new-leader', ['agent', 'leader'])
        store.elect()
        self.call('mesh_connect', control_id='durable-background-window', capabilities=[self.cap])
        return store

    def handoff_report(self, request, action, report_id=None, **args):
        return self.call('mesh_work_report', report_id=report_id or 'durable-' + action,
            provider={'action': action, 'arguments': dict(args, operation_id=request['operation_id'],
                                                         capability_id=self.cap)})['provider']

    def test_durable_handoff_materializes_same_operation_after_sleep_and_leader_change(self):
        request = self.handoff('durable-same-operation')
        grants_before = self.f.row_count('capability_grants')
        metrics_before = self.f.row_count('capability_metrics')
        store = self.wake_handoff(request)
        self.assertIsNone(store.claim('new-leader'))
        dispatch, = self.call('mesh_work_pull', pull_id='durable-original-pull')['dispatch']
        self.assertEqual((request['operation_id'], request['task_id'], request['task_epoch']),
                         (dispatch['operation_id'], dispatch['task_id'], dispatch['task_epoch']))
        self.assertEqual(request['selection']['scope'], dispatch['selection']['scope'])
        self.assertEqual(request['selection']['workload'], dispatch['selection']['workload'])
        self.assertEqual(grants_before + 1, self.f.row_count('capability_grants'))
        self.assertEqual(metrics_before + 1, self.f.row_count('capability_metrics'))
        allocation = self.api.allocations.inspect(self.f.actor, request['operation_id'])
        self.assertGreater(allocation['leader_epoch'], self.f.task['leader_epoch'])
        selection, = allocation['plan']['selections']
        self.assertEqual(request['operation_id'], selection['scope']['operation_id'])
        with store.transaction() as db:
            grant_row = db.execute('SELECT * FROM capability_grants WHERE id=?', (selection['grant_id'],)).fetchone()
            grant = self.api.resources._grant_view(grant_row, self.f.now)
        self.assertEqual(selection['scope'], grant['scope'])
        receipt = 'durable-original-device-receipt'
        accepted = self.handoff_report(request, 'accept', epoch=dispatch['epoch'], receipt_id=receipt)
        inspected = self.handoff_report(request, 'inspect')
        self.assertEqual(request['selection']['scope'], inspected['plan']['selections'][0]['scope'])
        started = self.handoff_report(request, 'start', epoch=accepted['epoch'], receipt_id=receipt)
        self.assertTrue(started['execute_once'])
        repeated = self.handoff_report(request, 'start', report_id='durable-repeat', epoch=accepted['epoch'], receipt_id=receipt)
        self.assertFalse(repeated['execute_once'])
        unknown = self.handoff_report(request, 'unknown', epoch=started['epoch'])
        self.assertEqual('unknown', self.status(request['operation_id']))
        self.f.now += 14400
        self.restart()
        with self.assertRaises(Conflict):
            self.call('mesh_work_pull', pull_id='closed-window')
        # Withdrawal and a closed window cannot erase a started receipt.
        self.policy.unlink()
        self.call('mesh_node_update', control_id='durable-window-finished', capabilities=[], online=False, agent_state='idle')
        self.handset.config_path.with_name('workspace-owner.json').unlink()
        self.restart()
        result = request['selection']['workload']['input']
        saved = self.handoff_report(request, 'result', receipt_id=receipt, result=result)
        self.handoff_report(request, 'settle', epoch=unknown['epoch'], receipt_id=receipt, outcome='completed',
                            evidence=dict(saved, resource_quiescent=True))
        self.assertEqual('completed', self.status(request['operation_id']))
        self.assertEqual('pending', store.task_status(request['task_id'])['status'])
        self.assertEqual(1, self.f.row_count('managed_allocations'))
        self.assertEqual(result, self.api.dispatch('POST', '/v1/phone/result',
            {'operation_id': request['operation_id'], 'capability_id': self.cap}, self.peer))
        store.heartbeat('new-leader', ['agent', 'leader'])
        resumed = store.claim('new-leader')
        self.assertEqual(request['task_id'], resumed['id'])
        self.assertEqual(result, self.api.dispatch('POST', '/v1/phone/result',
            {'operation_id': request['operation_id'], 'capability_id': self.cap},
            {'role': 'worker', 'node': 'new-leader'}))
        with self.assertRaises(PermissionError):
            self.api.dispatch('POST', '/v1/phone/result',
                {'operation_id': request['operation_id'], 'capability_id': self.cap},
                {'role': 'worker', 'node': 'unrelated-worker'})

    def test_handoff_rebuilds_only_indexes_and_rolls_back_failed_materialization(self):
        request = self.handoff('durable-capacity-retry')
        store = self.wake_handoff(request)
        with store.transaction() as db:
            db.execute("DELETE FROM meta WHERE key LIKE 'amita.phone.workspace.handoff:%' OR key LIKE 'amita.phone.workspace.handoff.waiting:%' OR key LIKE 'amita.phone.workspace.task:%'")
        self.restart()
        self.call('mesh_connect', control_id='restored-durable-window', capabilities=[self.cap])
        counts = [self.f.row_count(table) for table in ('capability_grants', 'capability_metrics')]
        with patch.object(self.api.allocations, '_reserve_in_db', side_effect=Conflict('resource_pool_capacity_exhausted')):
            self.assertEqual([], self.call('mesh_work_pull', pull_id='capacity-full')['dispatch'])
        self.assertEqual(counts, [self.f.row_count(table) for table in ('capability_grants', 'capability_metrics')])
        dispatch, = self.call('mesh_work_pull', pull_id='capacity-restored')['dispatch']
        self.assertEqual(request['operation_id'], dispatch['operation_id'])
        self.assertEqual(1, self.f.row_count('phone_workspace_handoffs'))
        self.assertEqual(1, self.f.row_count('managed_allocations'))

    def test_handoff_admission_honors_grant_revocation_and_pause(self):
        request = self.handoff('durable-admission-fence')
        store = self.wake_handoff(request)
        dispatch, = self.call('mesh_work_pull', pull_id='before-pause')['dispatch']
        store.control_task(request['task_id'], 'pause')
        with self.assertRaises(Conflict):
            self.handoff_report(request, 'accept', epoch=dispatch['epoch'], receipt_id='paused-receipt')
        store.control_task(request['task_id'], 'resume')
        # Resume advances the fence and cannot revive an already issued claim.
        with self.assertRaises(Conflict):
            self.handoff_report(request, 'accept', report_id='after-resume', epoch=dispatch['epoch'], receipt_id='paused-receipt')
        self.assertEqual(1, self.f.row_count('managed_allocations'))

    def test_handoff_revocation_before_start_keeps_original_reservation(self):
        request = self.handoff('durable-revoked-grant')
        self.wake_handoff(request)
        dispatch, = self.call('mesh_work_pull', pull_id='before-revoke')['dispatch']
        receipt = 'revoked-device-receipt'
        accepted = self.handoff_report(request, 'accept', epoch=dispatch['epoch'], receipt_id=receipt)
        allocation = self.api.allocations.inspect(self.f.actor, request['operation_id'])
        grant_id = allocation['plan']['selections'][0]['grant_id']
        self.api.resources.revoke_grant('operator', grant_id)
        with self.assertRaises(PermissionError):
            self.handoff_report(request, 'start', epoch=accepted['epoch'], receipt_id=receipt)
        self.api.dispatch('POST', CANCEL, {'operation_id': request['operation_id']}, {'role': 'operator'})
        self.assertEqual('accepted', self.status(request['operation_id']))
        self.assertEqual(1, self.f.row_count('managed_allocations'))

    def test_handoff_rejects_rebinding_and_a_different_scheduled_window(self):
        request = self.handoff('durable-exact-scope')
        store = self.wake_handoff(request)
        dispatch, = self.call('mesh_work_pull', pull_id='exact-scope')['dispatch']
        allocation = self.api.allocations.inspect(self.f.actor, request['operation_id'])
        with self.assertRaises(Conflict):
            self.api.allocations.reserve(self.f.actor, request['operation_id'], request['task_id'],
                                         request['task_epoch'], allocation['plan'])
        store.heartbeat(self.peer['node'], ['agent'])
        store.create_task('different valid task', required=['agent'], task_id='other-live-task')
        other = store.claim(self.peer['node'], task_ids=['other-live-task'])
        with self.assertRaisesRegex(PermissionError, 'scheduled_handoff_required'):
            self.api.allocations.reserve(self.f.actor, 'different-operation', other['id'], other['epoch'], allocation['plan'])
        receipt = 'exact-window-receipt'
        accepted = self.handoff_report(request, 'accept', epoch=dispatch['epoch'], receipt_id=receipt)
        self.call('mesh_connect', control_id='different-authenticated-window', capabilities=[self.cap])
        with self.assertRaisesRegex(Conflict, 'original_scheduled_window_required'):
            self.handoff_report(request, 'start', epoch=accepted['epoch'], receipt_id=receipt)
        self.assertEqual('accepted', self.status(request['operation_id']))
        self.assertEqual(1, self.f.row_count('managed_allocations'))

    def test_offline_request_survives_receiver_restart_and_materializes_on_original_pull(self):
        request = self.request('queued-original-write')
        op = request['operation_id']
        self.offline()
        metrics_before = self.f.row_count('capability_metrics')
        queued = self.api.dispatch('POST', ASSIGNMENT, request, self.peer)
        self.assertEqual('queued', queued['state'])
        self.assertEqual(queued, self.api.dispatch('POST', ASSIGNMENT, request, self.peer))
        with self.assertRaises(PermissionError):
            self.api.dispatch('POST', ASSIGNMENT_STATUS, {'operation_id': op}, {'role': 'worker', 'node': 'another'})
        with self.assertRaises(PermissionError):
            self.api.dispatch('POST', ASSIGNMENT, request, {'role': 'operator'})
        with self.assertRaises(Conflict):
            self.api.dispatch('POST', ASSIGNMENT, dict(request, task_epoch=request['task_epoch'] + 1), self.peer)
        self.assertEqual(0, self.f.row_count('managed_allocations'))
        self.assertEqual(metrics_before, self.f.row_count('capability_metrics'))

        self.server.shutdown()
        self.server.server_close()
        store = Store(self.f.store.path, clock=lambda: self.f.now, recover_inflight=False)
        registry = Registry(store)
        self.install(store, registry, Allocations(store, registry))
        self.assertEqual('queued', self.status(op))
        self.f.now += 12
        self.call('mesh_connect', control_id='original-background-window', capabilities=[self.cap])
        self.assertEqual(0, self.f.row_count('managed_allocations'))
        dispatch, = self.call('mesh_work_pull', pull_id='original-queued-pull')['dispatch']
        self.assertEqual((op, request['task_id'], request['task_epoch']),
                         (dispatch['operation_id'], dispatch['task_id'], dispatch['task_epoch']))
        self.assertEqual(request['selection']['workload'], dispatch['selection']['workload'])
        self.assertLessEqual(dispatch['deadline'], self.f.now + 30)
        self.assertEqual('reserved', self.status(op))
        self.assertEqual(metrics_before + 1, self.f.row_count('capability_metrics'))

        def report(action, **args):
            arguments = dict(args, operation_id=op, capability_id=self.cap)
            return self.call('mesh_work_report', report_id='queued-' + action,
                             provider={'action': action, 'arguments': arguments})['provider']

        receipt = 'original-device-receipt'
        accepted = report('accept', epoch=dispatch['epoch'], receipt_id=receipt)
        started = report('start', epoch=accepted['epoch'], receipt_id=receipt)
        self.assertTrue(started['execute_once'])
        report('unknown', epoch=started['epoch'])
        self.assertEqual('unknown', self.status(op))
        self.assertEqual('unknown', self.api.dispatch('POST', ASSIGNMENT, request, self.peer)['state'])
        self.assertEqual([], self.call('mesh_work_pull', pull_id='retry-original-queued-pull')['dispatch'])
        self.assertEqual(1, self.f.row_count('managed_allocations'))
        result = request['selection']['workload']['input']
        saved = report('result', receipt_id=receipt, result=result)
        report('settle', epoch=started['epoch'] + 1, receipt_id=receipt, outcome='completed',
               evidence=dict(saved, resource_quiescent=True))
        self.assertEqual('completed', self.status(op))
        self.assertEqual(result, self.api.dispatch('POST', '/v1/phone/result',
                                                  {'operation_id': op, 'capability_id': self.cap}, self.peer))

    def test_queue_honors_the_original_path_grant_and_task_fence(self):
        revoked = self.request('queued-revoked-read', READ)
        stale = self.request('queued-stale-task', READ)
        with self.assertRaisesRegex(ValueError, 'exact_path_scope'):
            invalid = dict(stale['selection'], workload={'path': '../outside', 'max_bytes': 64})
            self.api.dispatch('POST', ASSIGNMENT, dict(stale, selection=invalid), self.peer)
        self.offline()
        self.api.dispatch('POST', ASSIGNMENT, revoked, self.peer)
        self.f.registry.revoke_grant('operator', revoked['selection']['grant_id'])
        self.assertEqual('stale', self.status(revoked['operation_id']))
        self.call('mesh_connect', control_id='after-revocation', capabilities=[self.cap])
        self.assertEqual([], self.call('mesh_work_pull', pull_id='revoked')['dispatch'])

        self.api.dispatch('POST', ASSIGNMENT, stale, self.peer)
        self.f.store.update_task(self.f.task['id'], self.f.actor[5:], self.f.task['epoch'], status='completed')
        self.assertEqual('stale', self.status(stale['operation_id']))
        self.assertEqual([], self.call('mesh_work_pull', pull_id='stale-task')['dispatch'])
        self.assertEqual(0, self.f.row_count('managed_allocations'))
