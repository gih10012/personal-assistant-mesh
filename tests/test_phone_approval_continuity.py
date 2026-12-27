"""Independent owner sessions see one approval through the existing phone authority."""
import hashlib
import unittest

from assistant_mesh.entrance import entrance_store_class
from assistant_mesh.store import Store, Conflict
from tests import test_phone_authority as fixture
from tests.test_enrollment_relay import owned
from tests.test_entrance import POLICY


class PhoneApprovalContinuityTest(unittest.TestCase):
    def setUp(self):
        original = self.original = fixture.PhoneAuthorityTests()
        original.setUp()
        self.addCleanup(original.tearDown)
        self.clock = 1700000002
        self.service = original.service
        self.store = self.service.store = entrance_store_class(Store, POLICY)(
            original.config_path.parent / 'conversation.sqlite', clock=lambda: self.clock)
        self.store.heartbeat('entry', [self.store.entrance_policy['capability']])
        self.phone = original.config['nodes'][0]
        self.phone['scope'].append('phone:chat')
        self.phone['chat_owner_ref'] = POLICY['owner_ref']
        self.tablet_token = 'synthetic-tablet-' + 't' * 48
        self.tablet = dict(self.phone, node_id='tablet', subject='another-owner-device',
                           session_id='tablet-session',
                           token_sha256=hashlib.sha256(self.tablet_token.encode()).hexdigest())
        original.config['nodes'].append(self.tablet)
        owned(original.config_path, original.config)
        self.service.installed = self.service._config()
        self.call(self.phone, 'send', event_id='original', created_at_ms=1700000000000, text='original task')
        task = self.store.claim('entry')
        self.ids = dict(task_id=task['id'], interaction_id='one-approval')
        self.store.interaction(task['id'], 'entry', task['epoch'], 'one-approval', 'approval',
                               {'reason': 'synthetic operation'})

    def call(self, device, action, **args):
        token = self.tablet_token if device is self.tablet else fixture.NODE_TOKEN
        return self.service.node(token, {'action': 'mesh_chat_' + action,
            'arguments': {'session_id': device['session_id'], **args}})

    def test_independent_sessions_read_one_original_decision_even_after_lease_ends(self):
        with self.store.transaction() as db:
            # Creating the approval already queued a notice for the original entrance.
            initial = {r['id'] for r in db.execute('SELECT id FROM tasks')}
            self.assertIn(self.ids['task_id'], initial)
        for node in (self.phone, self.tablet):
            page = self.call(node, 'events', after=0)
            self.assertEqual([dict(self.ids, prompt='synthetic operation')], page['approvals'])
            self.assertEqual(dict(self.ids, status='pending'), self.call(node, 'approval_status', **self.ids))
        self.call(self.tablet, 'approve', decision='decline', **self.ids)
        with self.assertRaisesRegex(Conflict, 'already_answered'):
            self.call(self.phone, 'approve', decision='accept', **self.ids)
        self.clock += 86400
        for node in (self.phone, self.tablet):
            self.assertEqual([], self.call(node, 'events', after=0)['approvals'])
            self.assertEqual(dict(self.ids, status='resolved', decision='decline'),
                             self.call(node, 'approval_status', **self.ids))
        with self.store.transaction() as db:
            self.assertEqual(initial, {r['id'] for r in db.execute('SELECT id FROM tasks')})
            self.assertEqual(1, db.execute('SELECT COUNT(*) FROM interactions WHERE answer IS NOT NULL').fetchone()[0])

    def test_stale_or_unrelated_approvals_never_grant_access(self):
        with self.assertRaises(ValueError):
            self.call(self.phone, 'approval_status', decision='accept', **self.ids)
        with self.assertRaises(PermissionError):
            self.call(self.phone, 'approval_status', session_id=self.tablet['session_id'], **self.ids)
        with self.assertRaises(PermissionError):
            self.call(self.tablet, 'approval_status', **dict(self.ids, task_id='other'))
        with self.assertRaises(PermissionError):
            self.call(self.tablet, 'approve', decision='accept', **dict(self.ids, task_id='other'))
        self.clock += 86400
        self.assertEqual(dict(self.ids, status='expired'), self.call(self.phone, 'approval_status', **self.ids))
        with self.assertRaisesRegex(Conflict, 'not_live'):
            self.call(self.tablet, 'approve', decision='accept', **self.ids)
        with self.store.transaction() as db:
            db.execute("UPDATE entrance_events SET source_ref=task_id,task_id='another-task'")
        with self.assertRaises(PermissionError):
            self.call(self.phone, 'approval_status', **self.ids)
        with self.assertRaises(PermissionError):
            self.call(self.tablet, 'approve', decision='accept', **self.ids)

    def test_revocation_blocks_receipt_and_old_client_keeps_original_semantics(self):
        self.call(self.phone, 'approve', decision='accept', interaction_id=self.ids['interaction_id'])
        self.tablet['enabled'] = False
        owned(self.original.config_path, self.original.config)
        with self.assertRaises(PermissionError):
            self.call(self.tablet, 'approval_status', **self.ids)
        self.assertEqual('accept', self.call(self.phone, 'approval_status', **self.ids)['decision'])
