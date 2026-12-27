"""Owner-visible stream, phone JSON budget and replay on a local SQLite authority."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from assistant_mesh.entrance import entrance_store_class
from assistant_mesh.phone_chat import PhoneChat
from assistant_mesh.phone_http import handler
from assistant_mesh.store import Conflict, Store
from tests.test_entrance import POLICY


def encoded_size(page):
    # phone_http.handler uses cloud_http.make_http_handler, including ASCII escapes.
    return len(json.dumps(page, ensure_ascii=True, allow_nan=False, separators=(',', ':')).encode())


class PhoneChatFeedTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = entrance_store_class(Store, POLICY)(
            Path(directory.name) / 'owner.sqlite', clock=lambda: 1700000002)
        self.store.heartbeat('entry', [self.store.entrance_policy['capability']])
        self.chat = PhoneChat(self.store)
        self.phone = dict(node_id='phone', session_id='phone-session')
        self.pad = dict(node_id='pad', session_id='pad-session')

    def call(self, action, node=None, **args):
        node = node or self.phone
        return self.chat.request(node, 'mesh_chat_' + action, dict(args, session_id=node['session_id']))

    def message(self, name='original', node=None):
        return self.call('send', node=node, event_id=name, text='shared', created_at_ms=1700000000000)

    def page(self, after=0, limit=32, node=None):
        page = self.call('events', node=node, after=after, limit=limit)
        self.assertLessEqual(encoded_size(page), 1048576)
        return page

    def test_foreign_missing_and_unknown_rows_advance_without_exposing_content(self):
        with self.store.transaction() as db:
            db.execute("""INSERT INTO entrance_events(event_id,conversation_id,direction,kind,
                source_ref,fingerprint,metadata,text,attachments,received_at)
                VALUES('hidden','other','inbound','message','x','x','{}','secret','[]',1)""")
            for parent in ('hidden', 'missing', None):
                for kind in ('delta', 'receipt', 'delivery'):
                    db.execute("INSERT INTO phone_chat_feed(kind,ref,parent,body,observed_ms) VALUES(?,?,?,?,1)",
                               (kind, 'private-ref', parent, 'secret'))
        self.message()
        with self.store.transaction() as db:
            db.execute("""INSERT INTO phone_chat_feed(kind,ref,parent,body,observed_ms)
                VALUES('other','private-ref','original','secret',1)""")
        hidden = self.page(limit=10)
        self.assertEqual(([], 10), (hidden['events'], hidden['next_cursor']))
        visible = self.page(after=10)
        self.assertEqual(['original'], [e['event_id'] for e in visible['events']])
        self.assertEqual(12, visible['next_cursor'])
        self.assertNotIn('secret', json.dumps(visible))

    def test_message_id_collision_grants_neither_task_receipt_nor_approval(self):
        # A client-selected event ID is also a source_ref. Only an actual
        # entrance task binding gives the conversation access to a live task.
        self.store.create_task('unrelated', [self.store.entrance_policy['capability']], task_id='unrelated')
        task = self.store.claim('entry')
        self.assertEqual('unrelated', task['id'])
        self.message('unrelated')
        with self.store.transaction() as db:
            db.execute("INSERT INTO interactions VALUES(?,?,?,?,?,NULL,?)",
                       ('private', task['id'], task['epoch'], 'approval',
                        json.dumps({'reason': 'foreign approval'}), 1))
            # Existing ledgers may already have recorded these legacy rows.
            for kind in ('receipt', 'delivery'):
                db.execute("""INSERT INTO phone_chat_feed(kind,ref,parent,body,observed_ms)
                    VALUES(?,'unrelated','unrelated','private state',1)""", (kind,))
        for node in (self.phone, self.pad):
            page = self.page(node=node)
            self.assertEqual(['message'], [e['kind'] for e in page['events']])
            self.assertEqual([], page['approvals'])
            self.assertEqual(3, page['next_cursor'])
            with self.assertRaisesRegex(PermissionError, 'interaction_not_visible'):
                self.call('approve', node=node, interaction_id='private', decision='accept')
        with self.store.transaction() as db:
            self.assertIsNone(db.execute("SELECT answer FROM interactions WHERE id='private'").fetchone()[0])

    def test_shared_approval_disappears_on_other_device_and_prior_epoch_is_hidden(self):
        self.message()
        task = self.store.claim('entry')
        with self.store.transaction() as db:
            for identity, epoch in (('prior', task['epoch'] - 1), ('current', task['epoch'])):
                db.execute("INSERT INTO interactions VALUES(?,?,?,?,?,NULL,?)",
                           (identity, task['id'], epoch, 'approval', json.dumps({'command': 'status'}), 1))
        current = self.page()
        self.assertEqual(current, self.page(node=self.pad))
        self.assertEqual(['current'], [a['interaction_id'] for a in current['approvals']])
        with self.assertRaisesRegex(Conflict, 'interaction_not_live'):
            self.call('approve', node=self.pad, interaction_id='prior', decision='accept')
        self.call('approve', node=self.pad, interaction_id='current', decision='decline')
        self.assertEqual([], self.page(after=current['next_cursor'])['approvals'])
        with self.assertRaisesRegex(Conflict, 'already_answered'):
            self.call('approve', interaction_id='current', decision='accept')

    def test_attachment_visible_only_after_publish_in_same_conversation(self):
        self.call('upload', attachment_id='asset', name='note.txt', mime='text/plain',
                  offset=0, total=3, base64='YWJj')
        with self.assertRaises(PermissionError):
            self.call('attachment', node=self.pad, attachment_id='asset', offset=0)
        self.call('send', event_id='source', text='shared', attachment_ids=['asset'],
                  created_at_ms=1700000000000)
        self.assertEqual('YWJj', self.call('attachment', node=self.pad, attachment_id='asset', offset=0)['base64'])
        with self.store.transaction() as db:
            db.execute("UPDATE entrance_events SET conversation_id='other' WHERE event_id='source'")
            db.execute("""INSERT INTO entrance_events(event_id,conversation_id,direction,kind,
                source_ref,fingerprint,metadata,text,attachments,received_at)
                VALUES('visible',?,'inbound','message','source','x','{}','visible','[]',1)""",
                       (POLICY['conversation_id'],))
        self.assertNotIn('asset', json.dumps(self.page(node=self.pad)))
        with self.assertRaises(PermissionError):
            self.call('attachment', node=self.pad, attachment_id='asset', offset=0)

    def test_legacy_message_using_feed_id_does_not_hide_a_derived_row(self):
        with self.store.transaction() as db:
            # A legacy ledger already holds a message under the generated ID.
            self.store._entrance_record(db, 'feed-2', 'message', 'feed-2', 'original', {})
            self.chat._preview(db, {'event_id': 'feed-2'}, {'item_id': 'draft', 'text': 'preview'})
        page = self.page()
        self.assertEqual(['feed-2', 'feed@2'], [e['event_id'] for e in page['events']])
        self.assertEqual('feed-2', page['events'][1]['reply_to'])
        self.assertEqual(page, self.page(node=self.pad))
        with self.assertRaisesRegex(Conflict, 'reserved_event_id'):
            self.message('feed-3')

    def test_ordinary_and_derived_events_remain_in_original_order_on_both_devices(self):
        task = self.message()['task_id']
        with self.store.transaction() as db:
            self.chat._preview(db, {'event_id': 'original'}, {'item_id': 'draft', 'text': 'draft message'})
            db.execute("UPDATE tasks SET status='running' WHERE id=?", (task,))
            db.execute("""INSERT INTO entrance_events(event_id,conversation_id,direction,kind,
                    source_ref,fingerprint,metadata,text,attachments,received_at,reply_to,outbound_request_id)
                VALUES('out',?,'outbound','reply','outbound','x','{}','answer','[]',2,'original','ack')""",
                       (POLICY['conversation_id'],))
            db.execute("""INSERT INTO outbox(id,fingerprint,body,status,client_id,detail,created)
                VALUES('ack','x','answer','pending','original','{}',2)""")
            db.execute("UPDATE outbox SET status='sent' WHERE id='ack'")
        first = self.page()
        self.assertEqual(first, self.page(node=self.pad))
        events = first['events']
        self.assertEqual(['message', 'delta', 'receipt', 'reply', 'receipt'], [e['kind'] for e in events])
        self.assertEqual(('draft', 'original', task),
                         (events[1]['item_id'], events[2]['reply_to'], events[2]['task_id']))
        self.assertEqual(('out', 'ack', 'sent'),
                         (events[4]['reply_to'], events[4]['request_id'], events[4]['state']))
        with self.assertRaises(PermissionError):
            self.chat.request(self.pad, 'mesh_chat_events', dict(after=0, session_id=self.phone['session_id']))

    def test_full_size_escaped_previews_and_cursor_retries_do_not_drop_or_repeat(self):
        self.message()
        after = self.page()['next_cursor']
        texts = [c * (32768 // len(c.encode())) for c in ('汉', '"', '🚲', '\x01') * 8]
        with self.store.transaction() as db:
            for i, text in enumerate(texts):
                self.chat._preview(db, {'event_id': 'original'}, {'item_id': 'part-' + str(i), 'text': text})
        received = []
        while True:
            page = self.page(after)
            self.assertEqual(page, self.page(after, node=self.pad))
            if page['next_cursor'] == after:
                self.assertEqual([], page['events'])
                break
            self.assertGreater(page['next_cursor'], after)
            after = page['next_cursor']
            received.extend(page['events'])
        self.assertEqual(list(range(2, 34)), [e['sequence'] for e in received])
        self.assertEqual(texts, [e['text'] for e in received])
        self.assertEqual(32, len({e['event_id'] for e in received}))

    def test_single_large_event_preserves_identity_and_original_record(self):
        text = '原' * 180000
        with self.store.transaction() as db:
            self.store._entrance_record(db, 'large', 'history', 'legacy', text,
                                        {'history_only': True, 'original_role': 'assistant'}, direction='internal')
        self.message('following')
        notice = self.page(limit=1)
        item, = notice['events']
        self.assertEqual(('large', 1, 'oversized', 'system'),
                         (item['event_id'], item['sequence'], item['kind'], item['role']))
        self.assertIn('未载入', item['text'])
        self.assertNotIn('state', item)
        self.assertEqual('following', self.page(notice['next_cursor'])['events'][0]['event_id'])
        with self.store.transaction() as db:
            self.assertEqual(text, db.execute("SELECT text FROM entrance_events WHERE event_id='large'").fetchone()[0])

    def test_complete_approvals_only_and_no_starvation_of_ordinary_events(self):
        self.message()
        task = self.store.claim('entry')
        with self.store.transaction() as db:
            for idx, reason in enumerate(('多' * 180000, '全' * 144000, 'short')):
                db.execute("INSERT INTO interactions VALUES(?,?,?,?,?,NULL,?)",
                           ('confirm-' + str(idx), task['id'], task['epoch'], 'approval',
                            json.dumps({'reason': reason}), idx))
            for i in range(5):
                self.chat._preview(db, {'event_id': 'original'}, {'item_id': 'i', 'text': '\x01' * 32768})
        page = self.page()
        self.assertTrue(page['approvals_incomplete'])
        self.assertEqual(['confirm-1', 'confirm-2'], [a['interaction_id'] for a in page['approvals']])
        self.assertEqual('全' * 144000, page['approvals'][0]['prompt'])
        self.assertEqual(['original', 'feed-2'], [e['event_id'] for e in page['events'][:2]])
        after = page['next_cursor']
        while after < 7:
            more = self.page(after)
            self.assertGreater(more['next_cursor'], after)
            after = more['next_cursor']
        with self.store.transaction() as db:
            self.assertEqual(3, db.execute("SELECT COUNT(*) FROM interactions WHERE answer IS NULL").fetchone()[0])

    def test_transport_budget_includes_cursor_growth_and_hidden_rows(self):
        with self.store.transaction() as db:
            # Known message at sequence 9. The hidden row at 10 adds one byte to next_cursor.
            db.execute("""INSERT INTO phone_chat_feed(sequence,kind,ref,parent,body)
                VALUES(8,'delta','orphan','absent','unavailable')""")
            self.store._entrance_record(db, 'border', 'history', 'legacy', '',
                                        {'history_only': True, 'original_role': 'assistant'}, direction='internal')
            db.execute("""INSERT INTO phone_chat_feed(kind,ref,parent,body)
                VALUES('delta','orphan','absent','unavailable')""")
        size = encoded_size(self.page(8, limit=1))
        with self.store.transaction() as db:
            db.execute("UPDATE entrance_events SET text=? WHERE event_id='border'", ('a' * (1048576-size),))
        self.message('tail')
        full = self.page(8)
        self.assertEqual(9, full['next_cursor'])
        self.assertEqual('history', full['events'][0]['kind'])
        # Exercise the phone handler's real encoding without a network listener.
        response = Mock(wfile=io.BytesIO())
        handler(Mock(), 'https://mesh.example.test')._reply(response, 200, full)
        self.assertEqual(1048576, len(response.wfile.getvalue()))
        resumed = self.page(9)
        self.assertEqual(11, resumed['next_cursor'])
        self.assertEqual(['tail'], [e['event_id'] for e in resumed['events']])

    def test_complete_approval_exactly_at_the_limit_needs_no_omission_flag(self):
        self.message()
        task = self.store.claim('entry')
        with self.store.transaction() as db:
            db.execute("INSERT INTO interactions VALUES(?,?,?,?,?,NULL,?)",
                       ('pending', task['id'], task['epoch'], 'approval', json.dumps({'command': 'x'}), 1))
        length = 1048576 - encoded_size(self.page(2)) + 1
        with self.store.transaction() as db:
            db.execute("UPDATE interactions SET params=? WHERE id='pending'",
                       (json.dumps({'command': 'x' * length}),))
        page = self.page(2)
        self.assertNotIn('approvals_incomplete', page)
        self.assertEqual(length, len(page['approvals'][0]['prompt']))
        self.assertEqual(1048576, encoded_size(page))

    def test_pending_approval_can_reappear_intact_on_a_smaller_poll(self):
        self.message()
        task = self.store.claim('entry')
        with self.store.transaction() as db:
            self.chat._preview(db, {'event_id': 'original'}, {'item_id': 'i', 'text': '\x01' * 32768})
            db.execute("INSERT INTO interactions VALUES(?,?,?,?,?,NULL,?)",
                       ('pending', task['id'], task['epoch'], 'approval', json.dumps({'command': 'x'*900000}), 1))
        page = self.page(2)
        self.assertEqual(3, page['next_cursor'])
        self.assertEqual([], page['approvals'])
        self.assertTrue(page['approvals_incomplete'])
        later = self.page(page['next_cursor'], node=self.pad)
        self.assertNotIn('approvals_incomplete', later)
        self.assertEqual([dict(interaction_id='pending', task_id=task['id'], prompt='x' * 900000)],
                         later['approvals'])

    def test_concurrent_lost_ack_recovery_creates_one_task_and_keeps_sender(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.message(), range(4)))
        self.assertTrue(all(r == results[0] for r in results))
        with self.assertRaises(Conflict):
            self.message(node=self.pad)
        self.assertEqual(self.page(), self.page(node=self.pad))
        with self.store.transaction() as db:
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM phone_chat_feed").fetchone()[0])
