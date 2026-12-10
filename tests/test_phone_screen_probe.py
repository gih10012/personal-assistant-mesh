"""Source routes against real durable admission; no device/capture is exercised."""
import copy
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

from assistant_mesh.allocations import Allocations
from assistant_mesh.ingress import Ingress
from assistant_mesh.ingress_backend import LocalIngressBackend
from assistant_mesh.ingress_results import IngressResults
from assistant_mesh.phone_authority import PhoneAuthority
from assistant_mesh.phone_screen_probe import (FORMAT, PENDING_ACTION, POOL_BIND_ROUTE, REQUEST_ROUTE, STATUS_ROUTE, WINDOW_ACTION,
    install_dispatch, selection_for)
from assistant_mesh.resources import Registry
from assistant_mesh.session_nodes import LocalSessionNodes
from assistant_mesh.store import Conflict, Store
from tests import test_phone_screen_share_launch as fixtures
from tests.test_phone_authority import NODE_TOKEN
from tests.test_phone_control import blob


class PhoneScreenProbeTests(unittest.TestCase):
    def setUp(self):
        self.phone = fixtures.ScreenShareLaunchTests()
        self.phone.setUp()
        self.addCleanup(self.phone.doCleanups)
        self.f, self.service, self.api = self.phone.f, self.phone.service, self.phone.api
        self.phone.adapter['screen_share_standing_allowed'] = True
        self.phone.owner.reload(self.phone.owner.write(self.phone.config))
        self.phone.connect('owner-standing-probe')
        install_dispatch(self.api, self.service)
        self.operation, self.window_id = 'background-start-probe', 'original-os-callback'
        self.context = {'operation_id': self.operation, 'window_id': self.window_id}
        self.selection = selection_for(self.f.task['id'], self.f.task['epoch'], self.operation,
            self.phone.session, self.phone.cap, 1, 'grant-background-probe')
        self.selection['grant_id'] = self.phone.grant('inspect', self.selection['scope'], 'background-probe')
        self.request = dict(self.phone.task, operation_id=self.operation, selection=self.selection, expires_at=self.f.now + 80)

    def worker(self, route, payload, node='laptop'):
        return self.api.dispatch('POST', route, payload, {'role': 'worker', 'node': node})

    def call(self, action, **args):
        args['session_id'] = self.phone.session
        return self.service.node(NODE_TOKEN, {'action': action, 'arguments': args})

    def register(self):
        return self.worker(REQUEST_ROUTE, self.request)

    def background(self):
        self.call('mesh_node_update', control_id='ui-really-left', online=False, capabilities=[])
        self.assertFalse(self.f.registry.describe(self.phone.cap)['available'])

    def window(self, event='onWorkStart', window_id=None):
        return self.call(WINDOW_ACTION, operation_id=self.operation, window_id=window_id or self.window_id, event=event)['probe']

    def reserve(self, *, operation=None, selection=None):
        observed = self.worker(STATUS_ROUTE, {'operation_id': self.operation})['observation']
        selected = dict(self.selection if selection is None else selection, observations=[observed])
        return self.f.bridge.reserve(self.f.actor, operation or self.operation, self.f.task['id'], self.f.task['epoch'],
            {'target': self.phone.cap, 'selections': [selected], 'route': []}, lease_seconds=30)

    def report(self, action, report_id=None, **args):
        args.setdefault('operation_id', self.operation)
        args.setdefault('capability_id', self.phone.cap)
        if action in ('accept', 'start', 'result', 'settle'):
            args.setdefault('receipt_id', 'original-probe-receipt')
        return self.call('mesh_work_report', report_id=report_id or action, background_probe=self.context,
                         provider={'action': action, 'arguments': args})['provider']

    def prepared(self):
        self.register()
        self.background()
        self.window()
        return self.f.bridge.inspect(self.f.actor, self.operation)

    def test_background_window_admits_only_original_operation_without_publishing_gui(self):
        request = self.register()
        self.assertFalse(request['execution_authorized'])
        self.background()
        pending = self.call(PENDING_ACTION)
        self.assertEqual([self.operation], [row['operation_id'] for row in pending['probes']])
        self.assertFalse(pending['execution_authorized'])
        with self.assertRaises((Conflict, PermissionError)):
            self.reserve()
        opened = self.window()
        self.assertEqual([], self.call(PENDING_ACTION)['probes'])
        self.assertTrue(opened['window_open'])
        self.assertFalse(opened['capture_verified'])
        self.assertEqual('phone_reported', opened['callback_verification'])
        allocated = self.f.bridge.inspect(self.f.actor, self.operation)
        self.assertEqual(self.f.now + 30, allocated['deadline'])
        self.assertFalse(self.reserve()['reservation_created'])
        self.assertFalse(self.f.registry.describe(self.phone.cap)['available'])
        # A different operation cannot borrow this callback even with identical
        # task, capability and grant; changing its own scope also loses the grant.
        with self.assertRaises(PermissionError):
            self.reserve(operation='other-operation')
        altered = copy.deepcopy(self.selection)
        altered['scope']['operation_id'] = 'other-operation'
        with self.assertRaises(PermissionError):
            self.reserve(operation='other-operation', selection=altered)
        pulled = self.call('mesh_work_pull', pull_id='background-pull', background_probe=self.context)
        self.assertEqual([self.operation], [item['operation_id'] for item in pulled['dispatch']])
        self.assertFalse(pulled['execution_authorized'])
        accepted = self.report('accept', epoch=1)
        started = self.report('start', epoch=accepted['epoch'])
        self.assertTrue(started['execute_once'])
        self.assertFalse(self.report('start', epoch=accepted['epoch'])['execute_once'])
        self.assertEqual(1, self.f.row_count('tasks'))
        self.assertEqual(1, self.f.row_count('managed_allocations'))
        self.assertFalse(self.f.registry.describe(self.phone.cap)['available'])
        with self.assertRaises(Conflict):
            self.call('mesh_work_pull', pull_id='ordinary-gui-pull')

    def test_registration_and_callback_ids_are_durable_nonrenewing_and_stop_is_a_tombstone(self):
        initial = self.register()
        self.background()
        opened = self.window()
        self.f.now += 5
        self.assertEqual(initial['expires_at'], self.register()['expires_at'])
        self.assertEqual(opened['window_expires_at'], self.window()['window_expires_at'])
        with self.assertRaises(Conflict):
            self.window(window_id='new-callback')
        self.assertFalse(self.window('onWorkStop')['window_open'])
        self.assertFalse(self.window()['window_open'])
        with self.assertRaises(Conflict):
            self.report('accept', epoch=1)
        self.assertFalse(self.reserve()['reservation_created'])
        with self.assertRaises(Conflict):
            self.worker(REQUEST_ROUTE, dict(self.request, expires_at=self.f.now + 50))
        with self.assertRaises(PermissionError):
            self.worker(STATUS_ROUTE, {'operation_id': self.operation}, node='elsewhere')

    def test_stop_before_delayed_start_cannot_open_window(self):
        self.register()
        self.assertFalse(self.window('onWorkStop')['window_open'])
        self.assertFalse(self.window()['window_open'])
        self.assertIsNone(self.worker(STATUS_ROUTE, {'operation_id': self.operation})['observation'])
        self.assertEqual(0, self.f.row_count('managed_allocations'))

    def test_owner_can_bind_only_declared_single_session_capacity_while_phone_is_offline(self):
        self.background()
        pool = self.f.bridge.define_pool('operator', self.phone.cap + ':foreground',
                                        {'screen.read.concurrent': {'capacity': 1, 'unit': 'session'}})
        args = {'node_id': 'cloud', 'pool_epoch': pool['epoch']}
        with self.assertRaises(PermissionError):
            self.worker(POOL_BIND_ROUTE, args)
        with self.assertRaisesRegex(Conflict, 'binding_capability_stale'):
            self.f.bridge.bind_pool('operator', self.phone.cap, 1, pool['id'], pool['epoch'],
                                    'screen.read.concurrent', 1, 'session')
        with self.assertRaisesRegex(ValueError, 'invalid_installed_capability_check'):
            self.f.bridge.bind_pool('operator', self.phone.cap, 1, pool['id'], pool['epoch'],
                                    'screen.read.concurrent', 1, 'session', installed_capability_check=True)
        owner = {'role': 'operator'}
        bound = self.api.dispatch('POST', POOL_BIND_ROUTE, args, owner)
        self.assertEqual(pool['id'], bound['pool_id'])
        self.assertEqual(0, bound['new_spend_minor'])
        self.assertEqual(bound, self.api.dispatch('POST', POOL_BIND_ROUTE, args, owner))
        self.f.now += 91
        replacement = self.f.bridge.define_pool('operator', pool['id'],
            {'screen.read.concurrent': {'capacity': 1, 'unit': 'session'}}, expected_epoch=pool['epoch'])
        next_args = dict(args, pool_epoch=replacement['epoch'])
        with self.assertRaisesRegex(Conflict, 'stale_binding_epoch'):
            self.api.dispatch('POST', POOL_BIND_ROUTE, next_args, owner)
        rebound = self.api.dispatch('POST', POOL_BIND_ROUTE, dict(next_args, binding_epoch=bound['epoch']), owner)
        self.assertEqual((replacement['epoch'], bound['epoch'] + 1), (rebound['pool_epoch'], rebound['epoch']))
        self.assertFalse(self.f.registry.describe(self.phone.cap)['available'])
        self.assertEqual(0, self.f.row_count('phone_screen_probes'))
        self.assertEqual(0, self.f.row_count('managed_allocations'))

    def test_failed_callback_reservation_does_not_leave_a_live_observation_or_window(self):
        self.register()
        self.background()
        with patch.object(self.f.bridge, '_reserve_in_db', side_effect=Conflict('capacity_exhausted')):
            with self.assertRaisesRegex(Conflict, 'capacity_exhausted'):
                self.window()
        status = self.worker(STATUS_ROUTE, {'operation_id': self.operation})
        self.assertFalse(status['window_open'])
        self.assertIsNone(status['window_id'])
        self.assertIsNone(status['observation'])
        self.assertEqual(0, self.f.row_count('managed_allocations'))
        with self.f.store.transaction() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM capability_metrics WHERE metric='phone.screen-probe.reachable'").fetchone())

    def test_direct_provider_or_foreground_report_cannot_replace_callback_admission(self):
        self.prepared()
        with self.assertRaisesRegex(PermissionError, 'node_route_required'):
            self.f.bridge.accept('node:cloud', self.operation, self.phone.cap, 1, 'other-receipt')
        self.phone.connect('foreground-returned')
        with self.assertRaisesRegex(PermissionError, 'original_window_required'):
            self.call('mesh_work_report', report_id='foreground-accept', provider={'action': 'accept', 'arguments': {
                'operation_id': self.operation, 'capability_id': self.phone.cap, 'epoch': 1, 'receipt_id': 'other-receipt'}})
        wrong = dict(self.context, window_id='other-callback')
        with self.assertRaises(PermissionError):
            self.call('mesh_work_pull', pull_id='wrong-window', background_probe=wrong)
        with self.assertRaises(PermissionError):
            self.call('mesh_connect', control_id='fake-ready', capabilities=[self.phone.cap], background_probe=self.context)

    def test_callback_cannot_inspect_other_work_on_same_phone_control_capability(self):
        scope = dict(self.phone.task, purpose='screen_share')
        body = {'format': 'amita-phone-screen-share/1', 'command': 'screen_share',
                'duration_ms': 30000, 'max_fps': 1}
        selection = {'capability_id': self.phone.cap, 'epoch': 1, 'action': 'inspect',
                     'scope': scope, 'workload': {'input': blob(json.dumps(body).encode())},
                     'grant_id': self.phone.grant('inspect', scope, 'ordinary-release')}
        self.phone.reserve(selection)
        self.prepared()

        args = {'operation_id': 'launch-op', 'capability_id': self.phone.cap}
        with self.assertRaisesRegex(PermissionError, 'original_allocation_required'):
            self.report('inspect', report_id='ordinary-inspect', **args)

        self.phone.connect('owner-foreground-original-control')
        reply = self.call('mesh_work_report', report_id='ordinary-inspect',
                          provider={'action': 'inspect', 'arguments': args})
        self.assertEqual('launch-op', reply['provider']['operation_id'])

    def test_accept_start_and_pull_recheck_current_grant_task_pool_and_observation(self):
        for change in ('grant', 'task', 'pool', 'observation', 'capability', 'adapter', 'standing', 'expiry'):
            with self.subTest(change=change):
                self.setUp()
                self.prepared()
                accepted = self.report('accept', epoch=1)
                with self.f.store.transaction() as db:
                    if change == 'grant':
                        db.execute('UPDATE capability_grants SET revoked=1 WHERE id=?', (self.selection['grant_id'],))
                    elif change == 'task':
                        db.execute("UPDATE tasks SET status='paused' WHERE id=?", (self.f.task['id'],))
                    elif change == 'pool':
                        db.execute('UPDATE resource_pools SET revoked=1 WHERE id=?', ('shared',))
                    elif change == 'observation':
                        db.execute('DELETE FROM capability_metrics WHERE metric=?', ('phone.screen-probe.reachable',))
                    elif change == 'capability':
                        db.execute('UPDATE capabilities SET revoked=1 WHERE id=?', (self.phone.cap,))
                if change == 'adapter':
                    candidate = copy.deepcopy(self.phone.config)
                    candidate['nodes'][0]['installed_control_adapter']['enabled'] = False
                    self.phone.owner.reload(self.phone.owner.write(candidate))
                elif change == 'standing':
                    candidate = copy.deepcopy(self.phone.config)
                    candidate['nodes'][0]['installed_control_adapter']['screen_share_standing_allowed'] = False
                    self.phone.owner.reload(self.phone.owner.write(candidate))
                elif change == 'expiry':
                    self.f.now += 31
                with self.assertRaises((Conflict, PermissionError, ValueError)):
                    self.report('start', epoch=accepted['epoch'])
                # Original receipt stays inspectable; a failed admission never
                # changes it to running or invents a replacement operation.
                inspected = self.f.bridge.inspect(self.f.actor, self.operation)
                self.assertEqual('accepted', inspected['dispatch'][0]['state'])

    def test_pull_rechecks_independent_measurement_in_the_original_transaction(self):
        self.prepared()
        with self.f.store.transaction() as db:
            db.execute('UPDATE capability_metrics SET actor=? WHERE metric=?', ('node:cloud', 'phone.screen-probe.reachable'))
        pulled = self.call('mesh_work_pull', pull_id='unverified', background_probe=self.context)
        self.assertEqual([], pulled['dispatch'])
        self.assertEqual(self.operation, pulled['rejected_dispatch'][0]['operation_id'])

    def test_concurrent_start_gets_one_durable_execute_once_and_restart_reconciles_without_rearming(self):
        self.prepared()
        accepted = self.report('accept', epoch=1)
        barrier = threading.Barrier(2)
        def start(index):
            barrier.wait()
            return self.report('start', report_id='concurrent-start-' + str(index), epoch=accepted['epoch'])
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(start, range(2)))
        self.assertEqual([False, True], sorted(row['execute_once'] for row in results))
        started = next(row for row in results if row['execute_once'])
        restarted = Store(self.f.store.path, clock=lambda: self.f.now, recover_inflight=False)
        registry = Registry(restarted, trusted_verifiers=self.f.registry.trusted_verifiers)
        ingress = Ingress(restarted, 'authority-fixture', {'owner_id': 'owner-fixture'})
        results = IngressResults(restarted, 'authority-fixture', {'owner_id': 'owner-fixture'})
        sessions = LocalSessionNodes(LocalIngressBackend(ingress, results), {
            'existing-chat': {'capabilities': ['agent'], 'visible_nodes': {}}})
        api = SimpleNamespace(store=restarted, resources=registry, allocations=Allocations(restarted, registry), session_nodes=sessions)
        self.service = PhoneAuthority(api, self.phone.owner.phone.config_path)
        self.assertFalse(self.window()['window_open'])
        inspected = self.report('inspect')['dispatch'][0]
        self.assertEqual(started['receipt_id'], inspected['receipt_id'])
        self.assertEqual('running', inspected['state'])
        with self.assertRaises((Conflict, PermissionError)):
            self.report('start', report_id='after-restart', epoch=accepted['epoch'])
        unknown = self.report('unknown', epoch=started['epoch'])
        self.assertEqual('unknown', unknown['state'])
        self.assertEqual(self.operation, unknown['operation_id'])

    def test_state_only_result_and_original_settlement_work_after_window_closes(self):
        self.prepared()
        accepted = self.report('accept', epoch=1)
        started = self.report('start', epoch=accepted['epoch'])
        self.window('onWorkStop')
        self.f.now += 100
        with self.assertRaisesRegex(ValueError, 'state_only_result_required'):
            self.report('result', report_id='no-pixels', result=blob(b'\xff\xd8\xffpixels'))
        with self.assertRaisesRegex(PermissionError, 'original_window_required'):
            self.call('mesh_work_report', report_id='ordinary-result', provider={'action': 'result', 'arguments': {
                'operation_id': self.operation, 'capability_id': self.phone.cap, 'receipt_id': 'original-probe-receipt',
                'result': blob(b'\xff\xd8\xffpixels')}})
        state = {'format': FORMAT, 'state': 'canceled', 'start_code': 0, 'state_code': 2,
                 'stop_code': 0, 'release_code': 0}
        result = self.report('result', result=blob(json.dumps(state).encode()))
        evidence = dict(result, resource_quiescent=True)
        settled = self.report('settle', epoch=started['epoch'], outcome='stopped', evidence=evidence)
        self.assertEqual('stopped', settled['state'])
        self.assertEqual('provider_reported', settled['execution_verification'])
        self.assertEqual('completed', self.f.bridge.inspect(self.f.actor, self.operation)['state'])

    def test_routes_and_exact_owner_scope_reject_widening(self):
        for role in ('operator', 'viewer', 'phone'):
            with self.assertRaises(PermissionError):
                self.api.dispatch('POST', REQUEST_ROUTE, self.request, {'role': role, 'node': 'laptop'})
        for path in (REQUEST_ROUTE + '?other=1', REQUEST_ROUTE + '/other', STATUS_ROUTE + '#fragment'):
            with self.assertRaises(PermissionError):
                self.worker(path, self.request)
        for field, value in (('action', 'action'), ('epoch', 2), ('grant_id', 'grant-other')):
            changed = copy.deepcopy(self.request)
            changed['selection'][field] = value
            with self.assertRaises((ValueError, PermissionError)):
                self.worker(REQUEST_ROUTE, changed)
        changed = copy.deepcopy(self.request)
        changed['selection']['scope']['session_id'] = 'other-session'
        with self.assertRaises(PermissionError):
            self.worker(REQUEST_ROUTE, changed)
        changed = copy.deepcopy(self.request)
        changed['selection']['workload']['input'] = blob(b'{"format":"amita-phone-screen-start-probe/1","command":"screen_capture_start_probe","timeout_ms":10000,"pixels":true}')
        with self.assertRaises(PermissionError):
            self.worker(REQUEST_ROUTE, changed)


if __name__ == '__main__':
    unittest.main()
