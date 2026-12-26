import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from assistant_mesh import cli
from assistant_mesh.rescue_members import RescueMembers
from assistant_mesh.server import API
from assistant_mesh.store import Conflict, Store


OWNER = {'role': 'operator'}
BINDING = dict(mesh_id='mesh', owner_binding='owner', authority_id='authority')
INVITE = dict(request_id='invite-1', version=0, node_id='peer', device_id='device',
              operation_id='check-1', purpose='recover', capability_id='device.query',
              action='disk', expires_at=1150)


def decision(**changes):
    value = dict(INVITE, **BINDING, request_sha256='a'*64, revision=1)
    value.update(changes)
    return value


def publication(**changes):
    value = {k: v for k, v in decision().items() if k not in
             ('request_id', 'version', 'device_id', 'purpose')}
    value.update(format='mesh-enrollment-publication/1', expires_at=1100)
    value.update(changes)
    return value


class MembershipTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = 1000
        self.store = Store(self.root / 'db', clock=lambda: self.now)
        self.members = RescueMembers(self.store, **BINDING)

    def command(self, name, **args):
        return self.members.dispatch(name, args, peer=OWNER)

    def control(self, name, request_id, version, **kwargs):
        return self.command(name, request_id=request_id, node_id='peer', version=version, **kwargs)

    def join(self):
        self.command('invite', **INVITE)
        self.assertTrue(self.members.authorize(decision()))
        self.members.register(publication(), decision())

    def grant(self):
        self.control('grant', 'grant-1', 2, capability_id='device.query', action='disk', expires_at=1090)

    def test_identity_verification_and_grant_are_independent(self):
        self.join()
        self.assertEqual(self.members.identities(), {'device': 'peer'})
        self.assertIsNone(self.store.status()['leader']['node'])
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM nodes').fetchone()[0], 0)
            with self.assertRaises(PermissionError):
                self.members.require(db, 'peer', 1, 'device.query', 'disk')
        for action, until in [('battery', 1050), ('disk', 1101)]:
            with self.assertRaises(PermissionError):
                self.control('grant', 'grant-1', 2, capability_id='device.query', action=action, expires_at=until)
        self.grant()
        self.assertTrue(self.members.inspect('peer')['capabilities'][0]['allowed'])
        self.control('promote', 'promote', 3)
        self.assertEqual(self.members.inspect('peer')['kind'], 'formal')
        self.assertTrue(self.members.inspect('peer')['capabilities'][0]['allowed'])
        self.now += 20000
        self.assertFalse(self.members.inspect('peer')['capabilities'][0]['allowed'])
        with self.store.transaction() as db, self.assertRaises(PermissionError):
            self.members.require(db, 'peer', 1, 'device.query', 'disk')

    def test_control_replay_conflicts_and_restart(self):
        self.join()
        first = self.control('pause', 'stop', 2)
        self.assertEqual(first['state'], 'paused')
        self.control('resume', 'continue', 3)
        self.members = RescueMembers(self.store, **BINDING)
        self.assertEqual(first, self.control('pause', 'stop', 2))
        self.assertEqual(self.command('receipt', request_id='stop', node_id='peer'), first)
        with self.assertRaises(Conflict):
            self.control('leave', 'stop', 4)
        with self.assertRaises(Conflict):
            self.control('pause', 'stale', 2)
        with self.assertRaises(Conflict):
            RescueMembers(self.store, **dict(BINDING, authority_id='other'))
        self.now += 30000
        self.assertEqual(self.members.inspect('peer')['state'], 'active')
        self.assertFalse(self.members.inspect('peer')['capabilities'][0]['verified'])

    def test_drain_and_revocation_preserve_effects_and_original_receipts(self):
        self.join()
        self.grant()
        with self.store.transaction() as db:
            self.members.started(db, 'peer', 1, 'in-progress', 'device.query', 'disk')
        self.assertEqual(self.control('drain', 'drain', 3)['state'], 'draining')
        with self.store.transaction() as db:
            with self.assertRaises(PermissionError):
                self.members.started(db, 'peer', 1, 'second', 'device.query', 'disk')
            self.members.settled(db, 'peer', 'in-progress')
        self.assertEqual(self.members.inspect('peer')['state'], 'paused')
        self.control('resume', 'resume', 5)
        with self.store.transaction() as db:
            self.members.started(db, 'peer', 1, 'unknown', 'device.query', 'disk')
        self.control('revoke', 'revoke', 6)
        self.assertEqual(self.members.inspect('peer')['in_flight'], ['unknown'])
        with self.store.transaction() as db:
            with self.assertRaises(PermissionError):
                self.members.guard(db, 'peer', 1)
            self.members.settled(db, 'peer', 'unknown')
        self.assertEqual(self.members.inspect('peer')['state'], 'revoked')
        self.assertEqual(self.members.registration_receipt(publication())['operation_id'], 'check-1')
        with self.assertRaises(Conflict):
            self.members.registration_receipt(publication(revision=2))
        with self.assertRaises(PermissionError):
            self.members.register(publication(), decision())

    def test_original_identity_fenced_across_explicit_rejoin(self):
        self.join()
        self.grant()
        self.control('leave', 'left', 3)
        fresh = dict(INVITE, request_id='invite-2', version=4, operation_id='check-2')
        for changed in [dict(device_id='other'), dict(node_id='other', version=0), dict(operation_id='check-1')]:
            with self.assertRaises(Conflict):
                self.command('invite', **dict(fresh, **changed))
        self.command('invite', **fresh)
        with self.assertRaises(PermissionError):
            self.members.register(publication(), decision())
        self.members.register(publication(operation_id='check-2'), decision(operation_id='check-2'))
        self.assertEqual(self.members.inspect('peer')['generation'], 2)
        self.assertFalse(self.members.inspect('peer')['capabilities'][0]['allowed'])
        with self.store.transaction() as db, self.assertRaises(PermissionError):
            self.members.guard(db, 'peer', 1)

    def test_only_explicit_decision_and_original_identity(self):
        self.command('invite', **INVITE)
        for bad in [dict(node_id='other'), dict(device_id='other'), dict(purpose='other'),
                    dict(authority_id='other'), dict(request_sha256='b'*64), dict(expires_at=999)]:
            with self.assertRaises((PermissionError, ValueError)):
                self.members.register(publication(), decision(**bad))
        self.now = 1150
        with self.assertRaises(PermissionError):
            self.members.authorize(decision())
        self.assertFalse(self.members.inspect('peer')['accepts_work'])

    def test_worker_requires_live_task_and_explicit_node_scope(self):
        agent = dict(role='worker', node='helper', capabilities=['rescue.manage'], rescue_nodes=['peer'])
        self.store.heartbeat('helper', ['rescue.manage'])
        self.store.create_task('bounded operation', ['rescue.manage'])
        task = self.store.claim('helper')
        lease = dict(task_id=task['id'], epoch=task['epoch'])
        for unauthorized in [dict(role='viewer'), dict(agent, rescue_nodes=[]), dict(agent, capabilities=[])]:
            with self.assertRaises(PermissionError):
                self.members.dispatch('invite', INVITE, peer=unauthorized, **lease)
        self.members.dispatch('invite', INVITE, peer=agent, **lease)
        with self.assertRaises(PermissionError):
            self.members.dispatch('promote', dict(request_id='p', node_id='peer', version=1), peer=agent, **lease)
        with self.assertRaises(PermissionError):
            self.members.authorize(decision(selection_required=True))
        self.store.update_task(task['id'], 'helper', task['epoch'], status='completed', result='ok')
        with self.assertRaises(PermissionError):
            self.members.register(publication(), decision())

    def test_concurrent_requests_do_not_split_identity(self):
        def issue(number):
            try:
                return self.command('invite', **dict(INVITE, node_id='n'+str(number),
                    request_id='r'+str(number), operation_id='o'+str(number)))['state']
            except Conflict:
                return 'conflict'
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(issue, range(6)))
        self.assertEqual(results.count('invited'), 1)
        self.assertEqual(len(self.command('list')['members']), 1)

    def test_api_opt_in_rejects_untrusted_publications_and_cli_delivers_envelope(self):
        config = dict(database=str(self.root / 'other'), node_id='authority', peers=[])
        route = '/v1/mesh/rescue'
        payload = dict(action='invite', arguments=INVITE)
        with self.assertRaises(PermissionError):
            API(config).dispatch('POST', route, payload, OWNER)
        api = API(dict(config, rescue=dict(mesh_id='mesh', owner_binding='owner')))
        api.store.clock = lambda: self.now
        with self.assertRaises(ValueError):
            api.dispatch('POST', route, dict(action='register', arguments=publication()), OWNER)
        with self.assertRaises(PermissionError):
            api.dispatch('POST', route, payload, dict(role='agent_peer'))
        with self.assertRaises(ValueError):
            api.dispatch('POST', route, dict(payload, peer=OWNER), OWNER)
        for name, value in [('payload', payload), ('client', {})]:
            file = self.root / name
            file.write_text(json.dumps(value))
            file.chmod(0o600)
        with patch('sys.argv', ['mesh', '--config', str(self.root/'client'), 'mesh-rescue',
                  '--action', 'invite', '--payload-file', str(self.root/'payload')]), \
                patch('assistant_mesh.worker.Client') as client, patch('builtins.print'):
            client.return_value.request.side_effect = lambda path, body: api.dispatch('POST', path, body, OWNER)
            cli.main()
            client.return_value.request.assert_called_once_with(route, payload)
        self.assertEqual(api.rescue.inspect('peer')['state'], 'invited')
