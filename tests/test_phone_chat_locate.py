"""Continuation searches only the receiving member's own authorized conversation."""
import json
import unittest
from unittest.mock import patch

from tests import test_phone_approval_continuity as fixture
from tests.test_enrollment_relay import owned
from tests.test_phone_chat_feed import encoded_size


class PhoneChatLocateTests(unittest.TestCase):
    def setUp(self):
        owner = self.owner = fixture.PhoneApprovalContinuityTest()
        self.addCleanup(owner.doCleanups)
        owner.setUp()
        self.call, self.store = owner.call, owner.store
        self.phone, self.pad = owner.phone, owner.tablet
        self.task = owner.ids['task_id']

    def history(self, count):
        with self.store.transaction() as db:
            db.executemany("""INSERT INTO entrance_events(event_id,conversation_id,direction,kind,
                source_ref,fingerprint,metadata,text,attachments,received_at)
                VALUES(?,?,'internal','history','original','x',?,?,?,?)""", (
                (f'old-{i}', self.store.entrance_policy['conversation_id'],
                 json.dumps(dict(history_only=True, original_role='assistant', created_at_ms=2000-i)),
                 f'history {i}', '[{"attachment_id":"private-file","name":"private-name"}]', 2000-i)
                for i in range(count)))

    def test_exact_old_task_and_event_on_both_nodes_leave_feed_and_approval_unchanged(self):
        self.history(1200)
        live = self.call(self.pad, 'events', after=0)
        with self.store.transaction() as db:
            before = [tuple(row) for row in db.execute('SELECT * FROM phone_chat_feed')]
        for node in (self.phone, self.pad):
            task = self.call(node, 'locate', task_id=self.task)
            self.assertEqual(task, self.call(node, 'locate', event_id='original'))
            self.assertEqual({'status', 'anchor_event_id', 'events'}, set(task))
            self.assertEqual(('found', 'original', 9), (task['status'], task['anchor_event_id'], len(task['events'])))
            anchor = task['events'][0]
            self.assertEqual(('original', self.task, 'running', 'original task'),
                             (anchor['event_id'], anchor['task_id'], anchor['state'], anchor['text']))
            self.assertNotRegex(json.dumps(task), r'private|approval|synthetic|session|token|notice-')
            # Feed sequence wins over original timestamps, even with a late import.
            page = self.call(node, 'locate', event_id='old-30')
            self.assertEqual([f'old-{i}' for i in range(22, 39)], [e['event_id'] for e in page['events']])
            self.assertEqual(('assistant', 1), (page['events'][8]['role'], page['events'][8]['attachment_count']))
            self.assertEqual('pending', self.call(node, 'approval_status', **self.owner.ids)['status'])
        self.assertEqual(live, self.call(self.pad, 'events', after=0))
        with self.store.transaction() as db:
            self.assertEqual(before, [tuple(row) for row in db.execute('SELECT * FROM phone_chat_feed')])

    def test_foreign_ambiguous_internal_and_derived_anchors_are_not_locations(self):
        with self.store.transaction() as db:
            notice = db.execute("SELECT event_id FROM entrance_events WHERE kind='notification'").fetchone()[0]
            db.execute("""INSERT INTO entrance_events(event_id,conversation_id,direction,kind,
                source_ref,fingerprint,metadata,text,attachments,received_at,task_id)
                VALUES('hidden','other','inbound','message','original','x','{}','secret','[]',1,'foreign')""")
            db.execute("""INSERT INTO phone_chat_feed(kind,ref,parent,body,observed_ms)
                VALUES('receipt','foreign','original','private state',1)""")
        self.history(1)
        for key in (dict(event_id='hidden'), dict(task_id='foreign'), dict(event_id=notice),
                    dict(event_id='feed-2'), dict(task_id='original'), dict(event_id='missing')):
            self.assertEqual({'status': 'unavailable'}, self.call(self.pad, 'locate', **key))
        page = self.call(self.pad, 'locate', task_id=self.task)
        self.assertEqual(['original', 'old-0'], [e['event_id'] for e in page['events']])
        self.assertEqual('running', page['events'][0]['state'])
        with self.store.transaction() as db:
            db.execute("UPDATE entrance_events SET kind='message',direction='inbound',task_id=? WHERE event_id='old-0'",
                       (self.task,))
        self.assertEqual({'status': 'unavailable'}, self.call(self.pad, 'locate', task_id=self.task))

    def test_only_one_exact_identifier_in_the_receivers_session(self):
        for args in ({}, {'task_id': self.task, 'event_id': 'original'}, {'event_id': 'original', 'after': 5},
                     {'event_id': 'original', 'interaction_id': 'focus'}, {'event_id': 'original', 'action': 'send'},
                     {'task_id': 'bad id'}, {'event_id': 7}, {'event_id': None}, {'task_id': 'a' * 257}):
            with self.assertRaises(ValueError):
                self.owner.service.node(self.owner.tablet_token, {'action': 'mesh_chat_locate',
                    'arguments': dict(args, session_id=self.pad['session_id'])})
        with self.assertRaises(PermissionError):
            self.call(self.pad, 'locate', session_id=self.phone['session_id'], event_id='original')
        self.pad['scope'] = ['phone:node']
        owned(self.owner.original.config_path, self.owner.original.config)
        self.owner.service.installed = self.owner.service._config()
        with self.assertRaisesRegex(PermissionError, 'phone_chat_owner_binding_required'):
            self.call(self.pad, 'locate', event_id='original')

    def test_revoked_during_lookup_must_not_receive_history(self):
        locate = self.owner.service.chat._locate

        def revoke(db, args):
            result = locate(db, args)
            self.pad['enabled'] = False
            owned(self.owner.original.config_path, self.owner.original.config)
            return result

        with patch.object(self.owner.service.chat, '_locate', revoke):
            with self.assertRaises(PermissionError):
                self.call(self.pad, 'locate', event_id='original')
        with self.assertRaises(PermissionError):
            self.call(self.pad, 'locate', event_id='original')
        self.assertEqual('found', self.call(self.phone, 'locate', event_id='original')['status'])

    def test_escaped_json_budget_allows_short_windows_or_a_safe_oversized_reply(self):
        self.history(6)
        with self.store.transaction() as db:
            db.execute("UPDATE entrance_events SET text=? WHERE event_id='old-1'", ('中' * 175000,))
            db.execute("UPDATE entrance_events SET text=? WHERE event_id IN ('old-2','old-3')", ('😀' * 50000,))
        page = self.call(self.pad, 'locate', event_id='old-2')
        self.assertLessEqual(encoded_size(page), 1048576)
        self.assertEqual(['old-2'], [e['event_id'] for e in page['events']])
        self.assertEqual({'status': 'oversized'}, self.call(self.pad, 'locate', event_id='old-1'))
        other = self.call(self.pad, 'locate', event_id='old-3')
        self.assertEqual(['old-3', 'old-4', 'old-5'], [e['event_id'] for e in other['events']])
