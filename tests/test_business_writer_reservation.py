from copy import deepcopy
from http.client import IncompleteRead
import unittest
from unittest.mock import patch

from assistant_mesh.business_journal import digest
from assistant_mesh.business_writer_reservation import RESERVE, SETTLE, confirm_replica_mutation
from assistant_mesh.worker import Client


class ReplicaMutationQuorumTests(unittest.TestCase):
    def test_current_majority_after_lost_submission_acknowledgement(self):
        binding = dict(group='test-group', scope='business', role='replica_writer')
        checkpoint = dict(retained_effects_sha256='e' * 64)
        transfer = dict(binding, operation_id='transfer-17', format='amita-replica-writer-transfer/1',
                        checkpoint=checkpoint, checkpoint_sha256=digest(checkpoint), next_owner='laptop', next_epoch=2)
        grant = dict(owner='laptop', epoch=2, head=dict(index=10, sha256=digest(transfer)))
        current = dict(grant, **binding, operation_id='transfer-17', checkpoint=checkpoint, checkpoint_sha256=digest(checkpoint))
        receipts = {'transfer-17': dict(binding, format='amita-replica-writer-receipt/1', operation_id='transfer-17',
                                        status='applied', index=10, term=1, request_sha256=digest(transfer), grant=grant,
                                        checkpoint_sha256=digest(checkpoint), retained_effects_sha256='e' * 64)}
        reserve = dict(binding, format=RESERVE, operation_id='mutation-19', grant=grant, mutation_sha256='b' * 64)
        settle = dict(reserve, format=SETTLE, reservation_operation_id=reserve['operation_id'],
                      operation_id='settle-19', outcome='committed', evidence_sha256='a' * 64)
        voters = dict(voters=[dict(member=m, control_url='http://127.0.0.1:' + str(15000 + m),
                                   token_file='operator-' + str(m)) for m in (1, 2, 3)])
        superseded = {2}
        missing_projection = {3}
        typed_submissions = []
        barriers = []
        active = None
        index = 10

        def request(client, path, body, *, timeout):
            nonlocal active, index
            member, action = body['member'], body['action']
            self.assertEqual(path, '/raft/manage')
            self.assertEqual((body['group'], body['scope']), ('test-group', 'business'))
            self.assertEqual(client.parsed_url.port, 15000 + member)
            if action == 'propose':
                command = body['proposal']
                oid = command['operation_id']
                if command['format'] in (RESERVE, SETTLE):
                    self.assertEqual((member, client.token), (1, 'owner-1'))
                    typed_submissions.append(oid)
                    if oid not in receipts:
                        index += 1
                        reserving = command['format'] == RESERVE
                        fmt = 'amita-replica-writer-' + ('reservation' if reserving else 'settlement') + '-receipt/1'
                        receipts[oid] = dict(command, format=fmt, status='applied', index=index,
                                             term=2, request_sha256=digest(command))
                        active = oid if reserving else None
                    raise IncompleteRead(b'{"status":')  # submit committed before the response body was lost
                self.assertEqual(client.token, 'operator-' + str(member))
                if oid not in receipts:
                    index += 1
                    barriers.append(oid)
                    receipts[oid] = dict(digest=command['digest'], index=index, term=2)
                return {'status': 'submitted_not_commit_receipt'}
            self.assertEqual(client.token, 'operator-' + str(member))
            if action == 'receipt':
                return dict(receipt=deepcopy(receipts.get(body['operation_id'])))
            self.assertEqual(action, 'status')
            owner = dict(current, epoch=3, owner='successor') if member in superseded else current
            view = dict(format='amita-raft-status/1', group='test-group', scope='business', member=member,
                        owner_read_consistency='local_durable_applied', enabled=True, core_closed=False, hold=None,
                        term=2, persisted_commit=index, applied=index, receipts=deepcopy(receipts), leader_hint=1,
                        replica_writer=owner, replica_writer_reservation=active)
            if member in missing_projection:
                view.pop('replica_writer_reservation')
            return view

        def confirm(command, timeout=1):
            return confirm_replica_mutation(transfer, command, voters, command_member=1,
                                            owner_token_file='owner-1', timeout=timeout)

        with patch('assistant_mesh.worker.read_secret', side_effect=lambda path: path), patch.object(Client, 'request', request):
            # All three return the same receipt and fresh barrier. One has a successor
            # grant, and the third has no current reservation projection.
            with self.assertRaisesRegex(ValueError, 'business_writer_mutation_unconfirmed:mutation-19'):
                confirm(reserve, 0.1)
            self.assertEqual(typed_submissions, ['mutation-19'])
            missing_projection.clear()
            admitted = confirm(reserve)
            self.assertEqual((admitted['status'], admitted['members']), ('reservation_confirmed', [1, 3]))
            self.assertEqual(admitted['command_receipt'], receipts['mutation-19'])
            self.assertEqual(admitted['replica_writer_reservation'], 'mutation-19')
            self.assertGreater(admitted['barrier']['index'], admitted['command_receipt']['index'])
            self.assertEqual(len(set(barriers)), 2)
            settled = confirm(settle)
            self.assertEqual((settled['status'], settled['members']), ('settlement_confirmed', [1, 3]))
            self.assertIsNone(settled['replica_writer_reservation'])
            self.assertEqual(settled['reservation_receipt'], admitted['command_receipt'])
            self.assertEqual(settled['command_receipt'], receipts['settle-19'])
            with self.assertRaisesRegex(ValueError, 'business_writer_mutation_unconfirmed:mutation-19'):
                confirm(reserve, 0.1)
            self.assertEqual(typed_submissions, ['mutation-19', 'settle-19'])
