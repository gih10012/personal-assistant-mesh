import base64
import hashlib
import unittest
from unittest.mock import patch

from assistant_mesh.phone_authority import PhoneAuthority
from assistant_mesh.phone_workspace import FORMAT, SCHEDULED_SUFFIX, STATUS, SUFFIX, VERIFIER, WRITE
from assistant_mesh.session_nodes import LocalSessionNodes
from assistant_mesh.store import Conflict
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
