import hashlib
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
                    finished_at_ms=int(fixture.now * 1000), native_version_code=1000015,
                    data_version=2026120601, outcome='check_finished')
        with self.assertRaises(PermissionError):
            authority.call(observations.ACTION, **args)
        node['scope'].append('phone:maintenance')
        fixtures.owned(authority.config_path, authority.config)
        authority.service.reload_installed(hashlib.sha256(authority.config_path.read_bytes()).hexdigest())
        authority.call('mesh_node_update', control_id='original-member-background', capabilities=[], online=False)
        before = authority.call('mesh_discover')['session']['network']
        count = fixture.row_count('tasks')
        receipt = authority.call(observations.ACTION, **args)
        self.assertEqual('authenticated_device_report', receipt['verification'])
        self.assertFalse(receipt['live'])
        fixture.now += 60
        self.assertEqual(receipt, authority.call(observations.ACTION, **args))
        with self.assertRaises(Conflict):
            authority.call(observations.ACTION, **dict(args, data_version=2026120602))
        with self.assertRaises(Conflict):
            authority.call(observations.ACTION, **dict(args, run_id='ca87c2e0-493f-43d3-9b60-e6ba5d3d0d10'))
        self.assertEqual(receipt, observations.observe(authority.service, {'node_id': node['node_id']}))
        self.assertEqual(before, authority.call('mesh_discover')['session']['network'])
        self.assertEqual(count, fixture.row_count('tasks'))
