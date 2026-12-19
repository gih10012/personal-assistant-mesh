import unittest

from assistant_mesh import phone_maintenance_observation as observations
from assistant_mesh.store import Conflict
from tests import test_phone_authority as fixtures


class ScheduledObservationTests(unittest.TestCase):
    def test_original_scheduler_observation_does_not_advertise_presence_or_create_task(self):
        authority = fixtures.PhoneAuthorityTests()
        authority.setUp()
        self.addCleanup(authority.tearDown)
        fixture = authority.original
        node = authority.config['nodes'][0]
        args = dict(run_id='80e6b82c-84c6-4b99-aa41-48db2c17aa23', started_at_ms=int(fixture.now * 1000) - 200,
                    finished_at_ms=int(fixture.now * 1000), native_version_code=1000016,
                    data_version=2026120603, outcome='workspace_original_receipt_confirmed')
        self.assertNotIn('phone:maintenance', node['scope'])
        with self.assertRaises(PermissionError):
            authority.service.node('unknown-token', {'action': observations.ACTION, 'arguments': args})
        with self.assertRaises(PermissionError):
            authority.call('mesh_maintenance_submit')
        with self.assertRaises(PermissionError):
            authority.service.node(fixtures.NODE_TOKEN, {'action': observations.ACTION,
                'arguments': dict(args, session_id=node['node_id'] + ':workspace-scheduled-v1')})
        authority.call('mesh_node_update', control_id='original-member-background', capabilities=[], online=False)
        before = authority.call('mesh_discover')['session']['network']
        count = fixture.row_count('tasks')
        receipt = authority.call(observations.ACTION, **args)
        self.assertEqual('authenticated_device_report', receipt['verification'])
        self.assertFalse(receipt['live'])
        fixture.now += 60
        self.assertEqual(receipt, authority.call(observations.ACTION, **args))
        with self.assertRaises(Conflict):
            authority.call(observations.ACTION, **dict(args, data_version=2026120604))
        with self.assertRaises(Conflict):
            authority.call(observations.ACTION, **dict(args, run_id='ca87c2e0-493f-43d3-9b60-e6ba5d3d0d10'))
        self.assertEqual(receipt, observations.observe(authority.service, {'node_id': node['node_id']}))
        self.assertEqual(before, authority.call('mesh_discover')['session']['network'])
        self.assertEqual(count, fixture.row_count('tasks'))

    def test_original_phase_recovery_cannot_replace_newer_callback_or_renew_presence(self):
        authority = fixtures.PhoneAuthorityTests()
        authority.setUp()
        self.addCleanup(authority.tearDown)
        fixture = authority.original
        node = authority.config['nodes'][0]
        now = int(fixture.now * 1000)
        authority.call('mesh_node_update', control_id='foreground-left', capabilities=[], online=False)
        before = authority.call('mesh_discover')['session']['network']

        def observe():
            return observations.observe(authority.service, {'node_id': node['node_id']})

        def send(**args):
            return authority.call(observations.ACTION, **args)

        args = dict(run_id='80e6b82c-84c6-4b99-aa41-48db2c17aa23', started_at_ms=now - 500,
                    finished_at_ms=now - 400, native_version_code=1000016, data_version=None,
                    phase='registration', outcome='registered', error_code=0)
        registered = send(**args)
        self.assertEqual(registered, observe()['registration'])
        self.assertIsNone(observe()['report'])
        self.assertNotIn('callback_start', observe())
        start = dict(args, run_id='ca87c2e0-493f-43d3-9b60-e6ba5d3d0d10', started_at_ms=now - 350,
                     finished_at_ms=None, phase='callback_start', outcome='started')
        started = send(**start)
        self.assertEqual(started, observe()['callback_start'])
        self.assertIsNone(observe()['report'])
        end = dict(start, finished_at_ms=now, phase='callback_end', outcome='callback_failed', error_code=401)
        for invalid in (dict(start, finished_at_ms=now), dict(args, outcome='check_finished'),
                        dict(end, data_version=0), dict(end, error_code=True), dict(end, message='private')):
            with self.assertRaises(ValueError):
                send(**invalid)
        with self.assertRaises(Conflict):
            send(**dict(end, native_version_code=1000017))
        failed = send(**end)
        self.assertEqual(failed['report'], observe()['report'])
        delayed = dict(end, run_id='27673ee2-496f-4906-a3ae-120f67cc3892', started_at_ms=now - 14400000,
                       finished_at_ms=now - 14399900, outcome='stopped', error_code=-1)
        receipt = send(**delayed)
        self.assertEqual(receipt, send(**delayed))
        self.assertEqual(failed['report'], observe()['report'])
        self.assertFalse(observe()['live'])
        self.assertEqual(before, authority.call('mesh_discover')['session']['network'])
        with self.assertRaises(Conflict):
            send(**dict(delayed, error_code=0))

    def test_parameters_are_derived_only_for_known_successful_registration(self):
        authority = fixtures.PhoneAuthorityTests()
        authority.setUp()
        self.addCleanup(authority.tearDown)
        node = authority.config['nodes'][0]
        now = int(authority.original.now * 1000)
        for i, (version, outcome, code, expected) in enumerate([
                (1000020, 'registered', 0, None), (1000021, 'registration_unconfirmed', -3, None),
                (1000021, 'registered', 0, 'matched'), (1000021, 'registered', -2, 'incomplete'),
                (1000021, 'registered', -3, 'mismatch'), (1000021, 'registered', 9900001, None)]):
            args = dict(run_id='80e6b82c-84c6-4b99-aa41-48db2c17aa2%d' % i,
                        started_at_ms=now - 100 + i, finished_at_ms=now, data_version=None,
                        native_version_code=version, phase='registration', outcome=outcome, error_code=code)
            original = authority.call(observations.ACTION, **args)
            lookup = observations.observe(authority.service, {'node_id': node['node_id']})['registration']
            self.assertEqual(expected, lookup.pop('parameters_status', None))
            self.assertEqual(original, lookup)
            self.assertEqual(original, authority.call(observations.ACTION, **args))
