import tempfile
import unittest
from pathlib import Path

from assistant_mesh.claw_delivery import MAX_AUTO_RETRY_AGE, MAX_RENEWAL_AGE, latest_renewal, select_send
from assistant_mesh.store import Store


class DirectClawDelivery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.time = 2000
        self.store = Store(Path(tmp.name) / 'authority.sqlite', clock=lambda: self.time)
        self.store.set('owner_context', {'version': 'original', 'token': 'fixture-only'})

    def reject(self, identity):
        self.store.enqueue(identity, 'fixture notification')
        self.assertEqual(identity, self.store.next_send()['id'])
        self.store.finish_send(identity, 'rejected', {'code': 'business_-2'})

    def test_original_context_renewal_is_recoverable_only_by_its_worker(self):
        self.reject('original-notice')
        first = self.store.claim_renewal('laptop')
        self.assertIsNotNone(first)
        self.assertEqual(first, self.store.claim_renewal('laptop'))
        self.assertIsNone(self.store.claim_renewal('different'))
        self.time += MAX_RENEWAL_AGE + 1
        self.assertIsNone(self.store.claim_renewal('laptop'))

    def test_old_direct_rejection_does_not_flush_on_new_context(self):
        self.reject('older')
        self.time += MAX_AUTO_RETRY_AGE + 1
        self.reject('current')
        self.store.set('owner_context', {'version': 'fresh', 'token': 'fixture-only'})
        with self.store.transaction() as db:
            row = select_send(db, {'version': 'fresh'}, self.time)
            self.assertEqual('current', row['id'])
        row = self.store.next_send()
        self.assertEqual('current', row['id'])
        self.store.finish_send('current', 'accepted')
        self.assertIsNone(self.store.next_send())
        self.assertEqual('rejected', self.store.send_status('older')['status'])

    def test_expired_unknown_renewal_rearms_only_for_new_rejected_request(self):
        self.reject('old-notice')
        old = self.store.claim_renewal('laptop')
        with self.store.transaction() as db:
            original = dict(db.execute('SELECT * FROM renewals WHERE id=?', (old['id'],)).fetchone())
        self.time += MAX_RENEWAL_AGE
        self.reject('before-expiry')
        self.time += 1
        self.assertIsNone(self.store.claim_renewal('laptop'))
        self.store.enqueue('unknown-notice', 'outcome must remain unknown')
        self.store.next_send()
        self.store.finish_send('unknown-notice', 'unknown')
        self.assertIsNone(self.store.claim_renewal('laptop'))
        self.reject('new-notice')
        new = self.store.claim_renewal('replacement-worker')
        self.assertNotEqual(old['id'], new['id'])
        self.assertNotEqual(old['request_id'], new['request_id'])
        self.assertNotEqual(old['marker'], new['marker'])
        self.assertEqual(new, self.store.claim_renewal('replacement-worker'))
        self.assertIsNone(self.store.claim_renewal('laptop'))
        with self.store.transaction() as db:
            self.assertEqual(original, dict(db.execute('SELECT * FROM renewals WHERE id=?', (old['id'],)).fetchone()))
            self.assertEqual(new['id'], latest_renewal(db, 'original')['id'])
        self.time += MAX_RENEWAL_AGE + 1
        self.assertIsNone(self.store.claim_renewal('replacement-worker'))
        self.reject('next-new-notice')
        newest = self.store.claim_renewal('replacement-worker')
        self.assertNotEqual(new['request_id'], newest['request_id'])
        self.assertEqual('unknown', self.store.send_status('unknown-notice')['status'])
        self.assertEqual('rejected', self.store.send_status('old-notice')['status'])

    def test_old_legacy_claim_does_not_block_todays_new_rejection(self):
        self.reject('old-notice')
        old = self.store.claim_renewal('laptop')
        self.time += 11 * 24 * 60 * 60
        self.reject('today-notice')
        new = self.store.claim_renewal('laptop')
        self.assertNotEqual(old['request_id'], new['request_id'])
        self.assertEqual(new, self.store.claim_renewal('laptop'))
        with self.store.transaction() as db:
            self.assertEqual(2, db.execute('SELECT COUNT(*) FROM renewals').fetchone()[0])
