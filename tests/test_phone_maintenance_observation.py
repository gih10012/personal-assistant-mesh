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
