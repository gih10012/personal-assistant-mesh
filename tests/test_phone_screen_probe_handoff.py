"""Real Source/Store routes with a synthetic clock and worker checkpoint.

No handset, scheduler, native capture, credentials or pixels are exercised.
"""
import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from assistant_mesh.allocations import Allocations
from assistant_mesh.ingress import Ingress
from assistant_mesh.ingress_backend import LocalIngressBackend
from assistant_mesh.ingress_results import IngressResults
from assistant_mesh.phone_authority import PhoneAuthority
from assistant_mesh.phone_screen_probe import FORMAT, PENDING_ACTION, STATUS_ROUTE, install_dispatch, selection_for
from assistant_mesh.phone_screen_probe_handoff import CANCEL_ROUTE, HANDOFF_FORMAT, HANDOFF_ROUTE, digest
from assistant_mesh.resources import Registry
from assistant_mesh.session_nodes import LocalSessionNodes
from assistant_mesh.store import Conflict, Store
from tests import test_phone_screen_probe as fixtures
from tests.test_enrollment_relay import owned
from tests.test_phone_control import blob


class DurablePhoneScreenProbeTests(unittest.TestCase):
    def setUp(self):
        self.base = fixtures.PhoneScreenProbeTests()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.f = self.base.f
        self.policy = self.base.service.screen_probe.handoff.path
        self.selection = selection_for(self.f.task['id'], self.f.task['epoch'], self.base.operation,
            self.base.phone.session, self.base.phone.cap, 1)
        self.request = dict(self.base.phone.task, operation_id=self.base.operation, selection=self.selection)
        self.rule = dict(self.base.phone.task, operation_id=self.base.operation, actor=self.f.actor,
                         selection_sha256=digest(self.selection), expires_at=int(self.f.now + 21600))
        owned(self.policy, {'format': HANDOFF_FORMAT, 'node_id': self.base.phone.config['nodes'][0]['node_id'],
            'session_id': self.base.phone.session, 'operations': [self.rule]})
        self.f.bridge.renew_pool('operator', 'shared', 1, lease_seconds=86400)

    def status(self):
        return self.base.worker(STATUS_ROUTE, {'operation_id': self.base.operation})

    @staticmethod
    def checkpoint():
        return {'thread_id': 'original-worker-thread', 'harness': 'codex', 'goal': None,
            'side_effect_started': False, 'native_lifecycle': {'thread_id': 'original-worker-thread',
                'controller_enabled': True, 'goal_managed': True, 'settled': True, 'quiescent': True,
                'runtime_closed': True, 'goal': None}}

    def assign(self):
        return self.base.worker(HANDOFF_ROUTE, self.request)

    def park(self, checkpoint=None):
        self.f.store.update_task(self.request['task_id'], 'laptop', self.request['task_epoch'],
            checkpoint=self.checkpoint() if checkpoint is None else checkpoint, status='completed')

    def queued(self):
        self.base.background()
        self.assertEqual('staged', self.assign()['state'])
        self.park()
        self.assertEqual('queued', self.status()['state'])

    def restart(self):
        store = Store(self.f.store.path, clock=lambda: self.f.now, recover_inflight=False)
        registry = Registry(store)
        ingress = Ingress(store, 'authority-fixture', {'owner_id': 'owner-fixture'})
        results = IngressResults(store, 'authority-fixture', {'owner_id': 'owner-fixture'})
        sessions = LocalSessionNodes(LocalIngressBackend(ingress, results), {
            'existing-chat': {'capabilities': ['agent'], 'visible_nodes': {}}})
        api = SimpleNamespace(store=store, resources=registry, allocations=Allocations(store, registry),
                             session_nodes=sessions, dispatch=lambda *unused: {'original': True})
        self.base.service = PhoneAuthority(api, self.base.phone.owner.phone.config_path)
        self.base.api = api
        install_dispatch(api, self.base.service)
        self.f.store, self.f.registry, self.f.bridge = store, registry, api.allocations

    def wake(self):
        self.queued()
        self.restart()
        self.f.now += 14400
        self.f.store.heartbeat('new-leader', ['leader', 'agent'])
        self.f.store.elect()

    def test_only_the_finished_original_worker_can_park_and_release_its_lease(self):
        before = [self.f.row_count(table) for table in ('capability_grants', 'capability_metrics', 'managed_allocations')]
        self.base.background()
        staged = self.assign()
        self.assertEqual('staged', staged['state'])
        self.assertEqual(staged, self.assign())
        self.assertEqual([], self.base.call(PENDING_ACTION)['probes'])
        self.assertEqual(before, [self.f.row_count(table) for table in ('capability_grants', 'capability_metrics', 'managed_allocations')])
        for checkpoint in ({}, {'side_effect_started': False},
                dict(self.checkpoint(), native_execution_intent={'settled': False}),
                dict(self.checkpoint(), side_effect_started=True),
                dict(self.checkpoint(), goal={'status': 'active'}),
                dict(self.checkpoint(), native_lifecycle=dict(self.checkpoint()['native_lifecycle'], runtime_closed=False))):
            with self.subTest(checkpoint=checkpoint):
                with self.assertRaises(Conflict):
                    self.park(checkpoint)
                self.assertEqual('running', self.f.store.task_status(self.request['task_id'])['status'])
        with self.assertRaises(Conflict):
            self.f.store.update_task(self.request['task_id'], 'foreign', self.request['task_epoch'],
                                    checkpoint=self.checkpoint(), status='completed')
        self.park()
        with self.f.store.transaction() as db:
            task = db.execute('SELECT status,node,deadline FROM tasks WHERE id=?',
                              (self.request['task_id'],)).fetchone()
        self.assertEqual(('waiting_remote', None, None), tuple(task))
        self.assertEqual('queued', self.status()['state'])
        with self.assertRaises(Conflict):
            self.f.store.update_task(self.request['task_id'], 'laptop', self.request['task_epoch'])

    def test_manual_first_claim_needs_no_native_turn_and_closes_on_original_result(self):
        worker, task_id = 'phone-fixture', 'phone-acceptance-fixture'
        cap, op = self.base.phone.cap, self.base.operation
        self.f.store.heartbeat(worker, ['mesh.node:' + worker])
        self.f.store.create_task('Finite owner diagnostic', required=['mesh.node:' + worker],
                                 task_id=task_id, context={'session_scope': 'manual:' + task_id})
        task = self.f.store.claim(worker, task_ids=[task_id])
        selection = selection_for(task_id, task['epoch'], op, self.base.phone.session, cap, 1)
        request = dict(task_id=task_id, task_epoch=task['epoch'], operation_id=op, selection=selection)
        rule = dict(self.rule, task_id=task_id, task_epoch=task['epoch'],
                    actor='node:' + worker, selection_sha256=digest(selection))
        owned(self.policy, {'format': HANDOFF_FORMAT, 'node_id': self.base.phone.config['nodes'][0]['node_id'],
                            'session_id': self.base.phone.session, 'operations': [rule]})
        self.base.background()
        self.assertEqual('staged', self.base.worker(HANDOFF_ROUTE, request, node=worker)['state'])
        with self.assertRaisesRegex(Conflict, 'quiescent_worker_checkpoint_required'):
            self.f.store.update_task(task_id, worker, task['epoch'],
                checkpoint={'native_execution_intent': {'settled': False}}, status='completed')
        self.f.store.update_task(task_id, worker, task['epoch'], status='completed')
        self.assertEqual('queued', self.base.worker(STATUS_ROUTE, {'operation_id': op}, node=worker)['state'])
        self.f.now += 14400
        self.f.store.heartbeat('new-leader', ['leader', 'agent'])
        self.f.store.elect()
        self.assertTrue(self.base.window()['window_open'])
        accepted = self.base.report('accept', epoch=1)
        started = self.base.report('start', epoch=accepted['epoch'])
        result_blob = blob(json.dumps({'format': FORMAT, 'state': 'canceled', 'start_code': 0,
                                       'state_code': 2, 'stop_code': 0, 'release_code': 0}).encode())
        result = self.base.report('result', result=result_blob)
        self.base.report('settle', epoch=started['epoch'], outcome='stopped',
                         evidence=dict(result, resource_quiescent=True))
        self.assertEqual('completed', self.f.store.task_status(task_id)['status'])
        self.assertEqual(result_blob, self.base.service.read_result('node:' + worker, op, cap))

    def test_four_hour_wait_restart_and_leader_change_materialize_one_original_callback(self):
        before = [self.f.row_count(table) for table in ('capability_grants', 'capability_metrics')]
        old_leader = self.f.task['leader_epoch']
        self.wake()
        self.assertIsNone(self.f.store.claim('new-leader'))
        pending, = self.base.call(PENDING_ACTION)['probes']
        self.assertEqual((self.base.operation, self.request['task_epoch']), (pending['operation_id'], pending['task_epoch']))
        self.assertEqual('queued', pending['state'])
        self.assertEqual(before, [self.f.row_count(table) for table in ('capability_grants', 'capability_metrics')])
        with self.assertRaisesRegex(Conflict, 'capability_not_available'):
            self.f.registry.request_grant(self.f.actor, self.base.phone.cap, 'inspect', self.selection['scope'], request_id='no-general-gui')
        opened = self.base.window()
        allocation = self.f.bridge.inspect(self.f.actor, self.base.operation)
        self.assertTrue(opened['window_open'])
        self.assertEqual(self.f.now + 30, allocation['deadline'])
        self.assertGreater(allocation['leader_epoch'], old_leader)
        self.assertEqual((self.base.operation, self.request['task_id'], self.request['task_epoch'], self.f.actor),
            tuple(allocation[key] for key in ('operation_id', 'task_id', 'task_epoch', 'actor')))
        selected, = allocation['plan']['selections']
        self.assertEqual(self.selection, {k: v for k, v in selected.items() if k not in ('grant_id', 'observations')})
        self.assertEqual([count + 1 for count in before], [self.f.row_count(table) for table in ('capability_grants', 'capability_metrics')])
        with self.f.store.transaction() as db:
            grant = db.execute('SELECT * FROM capability_grants WHERE id=?', (selected['grant_id'],)).fetchone()
            self.assertEqual((self.f.actor, self.base.phone.cap, self.f.now + 30, self.selection['scope']),
                (grant['principal'], grant['capability_id'], grant['deadline'], json.loads(grant['scope'])))
        self.assertEqual([], self.base.call(PENDING_ACTION)['probes'])
        self.f.now += 1
        self.assertEqual(opened['window_expires_at'], self.base.window()['window_expires_at'])
        with self.assertRaises(Conflict):
            self.base.window(window_id='replacement-callback')
        dispatch, = self.base.call('mesh_work_pull', pull_id='durable-pull', background_probe=self.base.context)['dispatch']
        self.assertEqual(self.base.operation, dispatch['operation_id'])
        accepted = self.base.report('accept', epoch=dispatch['epoch'])
        self.assertTrue(self.base.report('start', epoch=accepted['epoch'])['execute_once'])
        self.assertFalse(self.base.report('start', epoch=accepted['epoch'])['execute_once'])
        self.assertFalse(self.f.registry.describe(self.base.phone.cap)['available'])
        self.assertEqual((1, 1), (self.f.row_count('tasks'), self.f.row_count('managed_allocations')))

    def test_failed_materialization_rolls_back_window_grant_observation_and_allocation(self):
        self.wake()
        counts = [self.f.row_count(table) for table in ('capability_grants', 'capability_grant_requests', 'capability_metrics')]
        with patch.object(self.f.bridge, '_reserve_in_db', side_effect=Conflict('resource_pool_capacity_exhausted')):
            with self.assertRaisesRegex(Conflict, 'capacity_exhausted'):
                self.base.window()
        self.assertEqual(counts, [self.f.row_count(table) for table in ('capability_grants', 'capability_grant_requests', 'capability_metrics')])
        self.assertIsNone(self.status()['window_id'])
        self.assertIsNone(self.status()['observation'])
        self.assertEqual(0, self.f.row_count('managed_allocations'))
        self.assertTrue(self.base.window()['window_open'])
        self.assertEqual(1, self.f.row_count('managed_allocations'))

    def test_pause_before_callback_can_resume_wait_but_after_dispatch_cannot_rearm(self):
        self.wake()
        task_id = self.request['task_id']
        self.f.store.control_task(task_id, 'pause')
        self.assertEqual('paused', self.status()['state'])
        self.assertEqual([], self.base.call(PENDING_ACTION)['probes'])
        self.assertEqual('waiting_remote', self.f.store.control_task(task_id, 'resume')['status'])
        self.base.window()
        accepted = self.base.report('accept', epoch=1)
        self.f.store.control_task(task_id, 'pause')
        self.f.store.control_task(task_id, 'resume')
        with self.assertRaises(Conflict):
            self.base.report('start', epoch=accepted['epoch'])
        with self.assertRaises(Conflict):
            self.base.window(window_id='resume-does-not-rearm')
        self.assertEqual('accepted', self.f.bridge.inspect(self.f.actor, self.base.operation)['dispatch'][0]['state'])

    def test_cancel_staged_or_parked_never_creates_a_replacement_and_owner_can_stop(self):
        self.queued()
        cancelled = self.base.api.dispatch('POST', CANCEL_ROUTE, {'operation_id': self.base.operation}, {'role': 'operator'})
        self.assertEqual(('cancelled', True), (cancelled['state'], cancelled['cancellation_requested']))
        self.assertEqual(cancelled, self.assign())
        self.assertEqual('needs_review', self.f.store.task_status(self.request['task_id'])['status'])
        self.assertEqual([], self.base.call(PENDING_ACTION)['probes'])
        with self.assertRaises(Conflict):
            self.base.window()
        with self.assertRaises(PermissionError):
            self.base.api.dispatch('POST', CANCEL_ROUTE, {'operation_id': self.base.operation}, {'role': 'viewer'})
        self.assertEqual(0, self.f.row_count('managed_allocations'))

    def test_policy_pool_and_exact_original_operation_are_required_at_intake(self):
        self.policy.unlink()
        self.base.background()
        with self.assertRaises(PermissionError):
            self.assign()
        owned(self.policy, {'format': HANDOFF_FORMAT, 'node_id': self.base.phone.config['nodes'][0]['node_id'],
            'session_id': self.base.phone.session, 'operations': [dict(self.rule, actor='node:foreign')]})
        with self.assertRaises(PermissionError):
            self.assign()
        owned(self.policy, {'format': HANDOFF_FORMAT, 'node_id': self.base.phone.config['nodes'][0]['node_id'],
            'session_id': self.base.phone.session, 'operations': [self.rule]})
        changed = copy.deepcopy(self.request)
        changed['selection']['workload']['input'] = blob(b'{"command":"screen_capture_start_probe","pixels":true}')
        with self.assertRaises(PermissionError):
            self.base.worker(HANDOFF_ROUTE, changed)
        with self.assertRaises(PermissionError):
            self.base.worker(HANDOFF_ROUTE, self.request, node='foreign')
        self.assign()
        changed = copy.deepcopy(self.request)
        changed['operation_id'] = 'different-original'
        changed['selection']['scope']['operation_id'] = 'different-original'
        with self.assertRaisesRegex(Conflict, 'task_already_bound'):
            self.base.worker(HANDOFF_ROUTE, changed)
        self.assertEqual(1, self.f.row_count('phone_screen_probes'))

    def test_callback_and_start_recheck_current_policy_pool_grant_leader_and_cancellation(self):
        for change in ('policy', 'pool', 'grant', 'leader', 'cancel'):
            with self.subTest(change=change):
                self.setUp()
                self.wake()
                self.base.window()
                accepted = self.base.report('accept', epoch=1)
                if change == 'policy':
                    self.policy.unlink()
                elif change == 'pool':
                    self.f.bridge.revoke_pool('operator', 'shared', 1)
                elif change == 'grant':
                    allocation = self.f.bridge.inspect(self.f.actor, self.base.operation)
                    self.f.registry.revoke_grant('operator', allocation['plan']['selections'][0]['grant_id'])
                elif change == 'leader':
                    self.f.now += 91
                    self.f.store.heartbeat('third-leader', ['leader', 'agent'])
                    self.f.store.elect()
                else:
                    self.base.worker(CANCEL_ROUTE, {'operation_id': self.base.operation})
                with self.assertRaises((Conflict, PermissionError)):
                    self.base.report('start', epoch=accepted['epoch'])
                self.assertEqual('accepted', self.f.bridge.inspect(self.f.actor, self.base.operation)['dispatch'][0]['state'])
                self.assertEqual(1, self.f.row_count('managed_allocations'))

    def test_unknown_and_exact_state_result_survive_closed_window_and_policy_withdrawal(self):
        self.wake()
        self.base.window()
        accepted = self.base.report('accept', epoch=1)
        started = self.base.report('start', epoch=accepted['epoch'])
        unknown = self.base.report('unknown', epoch=started['epoch'])
        self.base.window('onWorkStop')
        self.policy.unlink()
        self.f.now += 3600
        self.restart()
        inspected = self.base.report('inspect')['dispatch'][0]
        self.assertEqual(('unknown', unknown['receipt_id']), (inspected['state'], inspected['receipt_id']))
        with self.assertRaises((Conflict, PermissionError)):
            self.base.report('start', report_id='no-restart-effect', epoch=accepted['epoch'])
        state = {'format': FORMAT, 'state': 'canceled', 'start_code': 0, 'state_code': 2,
                 'stop_code': 0, 'release_code': 0}
        with self.assertRaisesRegex(ValueError, 'state_only_result_required'):
            self.base.report('result', report_id='extra-field-rejected', result=blob(json.dumps(dict(state, pixels='forbidden')).encode()))
        result_blob = blob(json.dumps(state).encode())
        result = self.base.report('result', result=result_blob)
        self.base.report('settle', epoch=unknown['epoch'], outcome='stopped', evidence=dict(result, resource_quiescent=True))
        self.assertEqual('completed', self.status()['state'])
        self.assertEqual('pending', self.f.store.task_status(self.request['task_id'])['status'])
        self.f.store.heartbeat('new-leader', ['leader', 'agent'])
        self.f.store.elect()
        resumed = self.f.store.claim('new-leader')
        self.assertEqual(self.request['task_id'], resumed['id'])
        self.assertEqual(result_blob, self.base.service.read_result('node:new-leader', self.base.operation, self.base.phone.cap))
        with self.assertRaises(PermissionError):
            self.base.service.read_result('node:foreign', self.base.operation, self.base.phone.cap)
        self.assertEqual((1, 1), (self.f.row_count('tasks'), self.f.row_count('managed_allocations')))


if __name__ == '__main__':
    unittest.main()
