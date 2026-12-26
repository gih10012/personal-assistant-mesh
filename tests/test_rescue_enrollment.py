"""Scoped observations and real, isolated enrollment journals. No host/VPS probes."""
import json
import tempfile
import unittest
from pathlib import Path

from assistant_mesh.enrollment import (ENROLLMENT_FORMAT, EnrollmentError,
                                       EnrollmentJournal, document_sha256, result_envelope)
from assistant_mesh.rescue_enrollment import RescueEnrollment


def observation(**overrides):
    row = dict(device_id='pc', path_id='usb-1', label='工作电脑', device_type='computer',
               system='Linux', has_desktop=False, observed_at=1000, expires_at=1060,
               connected=True, authenticated=True, permissions=['shell'],
               capabilities=['shell', 'files'])
    return dict(row, **overrides)


def verified_journal(root, clock, *, operation_id='join-1', device_id='pc', path_id='usb-1',
                     observer_id='phone', proxy=False, verify=True, node_id=None,
                     capability_id='shell', action='read.probe'):
    """Fixture for an existing service on an owner-verified path, without Worker."""
    document = dict(format=ENROLLMENT_FORMAT, mesh_id='mesh', owner_binding='owner',
                    node_id=node_id or ('proxy-node' if proxy else device_id),
                    repo_pin=dict(repository='https://example.invalid/mesh', commit='a' * 40),
                    runtime=dict(kind='interactive', expires_at=None, state_ref='private:state'),
                    join=dict(peer_id=observer_id, authority_id='authority', route_ref=path_id,
                              trust_ref='private:trust', credential_ref='private:credential'),
                    continuation=dict(project_id='project', session_ref='private:session',
                                      state_ref='private:checkpoint'))
    cap = dict(id=capability_id, actions=[action], source_device=device_id if proxy else None,
               proxy_binding=path_id if proxy else None)
    journal = EnrollmentJournal(root, document, dict(enrollment_sha256=document_sha256(document),
                                valid_until=int(clock()) + 200, capabilities=[cap]), 'independent', clock=clock)
    via = (dict(source_device=device_id, proxy_binding=path_id, revision=1, ttl_seconds=50)
           if proxy else None)
    oracle = b'synthetic independent output'
    journal.intent(operation_id, capability_id, action, b'synthetic input', oracle, proxy=via)
    journal.execute(operation_id, lambda request: result_envelope(request, oracle))
    if verify:
        def observe(request):
            return dict(source_device=device_id, proxy_binding=path_id, revision=1,
                        checked_at=int(clock()), expires_at=int(clock()) + 20,
                        method='actual_connection_challenge', evidence_sha256='b' * 64)
        journal.verify(operation_id, oracle, connection_observer=observe)
    return journal


class RescueEnrollmentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'private-journal'
        self.now = 1000
        self.directory = {}
        self.calls, self.approvals, self.writes = [], [], []
        self.rows = [observation()]
        self.approved = False
        self.adapter = self.service()

    def clock(self):
        return self.now

    def observe(self):
        self.calls.append('usb')
        return self.rows

    def authorize(self, decision):
        self.approvals.append(decision)
        return self.approved

    def register(self, publication, decision):
        self.writes.append((publication, decision))
        self.directory[decision['device_id']] = decision['node_id']
        return 'synthetic:member'

    def service(self, **hooks):
        config = dict(members=lambda: self.directory, observers={('phone', 'usb'): self.observe},
                      authorize=self.authorize, registrar=self.register, clock=self.clock)
        return RescueEnrollment(**dict(config, **hooks))

    def choose(self, service=None):
        result = (service or self.adapter).discover('我手机 USB 连着的电脑', 'phone')
        return result['candidates'][0]['candidate_id']

    def test_scope_directory_first_and_no_observer_fallback(self):
        def directory():
            self.calls.append('directory')
            return {'pc': 'member-1'}

        def forbidden():
            self.calls.append('outside-scope')
            return []

        service = self.service(members=directory, observers={
            ('phone', 'usb'): self.observe, ('tablet', 'usb'): forbidden, ('phone', 'ble'): forbidden})
        direct = service.discover('member-1', 'phone')
        self.assertEqual(('member', 'member-1'), (direct['state'], direct['node_id']))
        self.assertEqual(['directory'], self.calls)
        result = service.discover('我手机 USB 连着的电脑', 'phone')
        self.assertEqual(['directory', 'directory', 'usb'], self.calls)
        self.assertEqual('member', result['state'])
        self.assertEqual('member-1', result['candidates'][0]['node_id'])
        self.assertEqual([], service.discover('USB', 'phone', ['ble'])['candidates'])
        self.assertEqual(['ssh'], service.discover('SSH', 'phone')['unavailable'])
        with self.assertRaisesRegex(PermissionError, 'observer_out_of_scope'):
            service.discover('member-1', 'not-authorized')
        self.assertNotIn('outside-scope', self.calls)
        self.assertFalse(self.approvals or self.writes or self.root.exists())

    def test_multiple_identities_need_selection_and_existing_member_is_first(self):
        self.rows += [observation(device_id='pc-b', path_id='usb-2', label='书房电脑'),
                      observation(device_id='tablet', path_id='usb-3', label='平板', device_type='tablet')]
        self.directory['pc-b'] = 'known'
        result = self.adapter.discover('我手机 USB 连着的电脑', 'phone')
        self.assertEqual('select', result['state'])
        self.assertEqual(['pc-b', 'pc'], [c['device_id'] for c in result['candidates']])
        self.assertIsNone(result['node_id'])
        journal = verified_journal(self.root, self.clock)
        with self.assertRaises(PermissionError):
            self.adapter.enroll(result['candidates'][1]['candidate_id'], 'join-1', 'repair', journal)
        self.assertTrue(self.approvals[0]['selection_required'])
        self.assertEqual('member', self.adapter.discover('书房电脑', 'phone')['state'])

    def test_multiple_paths_one_identity_with_displayed_evidence_only(self):
        service = self.service(observers={('phone', 'lan'): lambda: [observation(path_id='lan-1')],
                                          ('phone', 'ssh'): lambda: [observation(path_id='ssh-2')]})
        result = service.discover('computer', 'phone', ['lan', 'ssh'])
        self.assertEqual('candidate', result['state'])
        self.assertEqual(2, len({c['candidate_id'] for c in result['candidates']}))
        for row in result['candidates']:
            self.assertEqual('phone', row['observer_id'])
            self.assertEqual('Linux', row['system'])
            self.assertEqual('not_applicable', row['computer_use'])
            self.assertTrue(row['fresh'] and row['authenticated'])
            self.assertEqual(['shell'], row['permissions'])
            self.assertEqual('declared', row['capability_evidence'])
            self.assertFalse(row['managed_use_authorized'])
        self.assertFalse(self.writes)

    def test_generic_type_hint_does_not_pick_a_device_named_pc_or_widen_wifi_scope(self):
        def out_of_scope():
            self.calls.append('lan')
            return []

        self.rows.append(observation(device_id='other', path_id='other-2', label='客厅电脑'))
        service = self.service(observers={('phone', 'wifi'): lambda: self.rows,
                                          ('phone', 'lan'): out_of_scope})
        result = service.discover('无线局域网里的 PC', 'phone')
        self.assertEqual('select', result['state'])
        self.assertEqual(2, len(result['candidates']))
        self.assertFalse(self.calls)

    def test_retained_binding_resolves_different_device_and_node_names(self):
        journal = verified_journal(self.root, self.clock, node_id='original-node')
        service = self.service(can_refresh=self.authorize)
        self.approved = True
        candidate = self.choose(service)
        with self.assertRaisesRegex(EnrollmentError, 'device_path_mismatch'):
            service.enroll(candidate, 'join-1', 'repair', journal)
        self.directory['pc'] = 'original-node'
        status = service.enroll(candidate, 'join-1', 'repair', journal)
        self.assertEqual('registered', status['registration_state'])
        self.assertEqual('original-node', status['node_id'])
        self.assertEqual(1, len(self.writes))

    def test_hardware_only_stale_or_future_cannot_authorize(self):
        self.directory['pc'] = 'existing'
        for delta in (dict(connected=False, authenticated=False, system='not_installed'),
                      dict(authenticated=False, system='unknown'), dict(observed_at=1001),
                      dict(observed_at=900, expires_at=1000)):
            with self.subTest(delta=delta):
                self.rows = [observation(**delta)]
                row = self.adapter.discover('USB', 'phone')['candidates'][0]
                if not row['authenticated']:
                    self.assertIsNone(row['node_id'])
                self.assertFalse(row['fresh'] and row['authenticated'])
                with self.assertRaisesRegex(EnrollmentError, 'current_selection'):
                    self.adapter.enroll(row['candidate_id'], 'join-1', 'repair',
                                        verified_journal(self.root, self.clock))
        self.assertFalse(self.approvals or self.writes)

    def test_faulty_and_self_authorizing_sources_are_quarantined(self):
        def broken():
            raise RuntimeError('hidden-adapter-details')
        service = self.service(observers={
            ('phone', 'usb'): self.observe, ('phone', 'ssh'): broken,
            ('phone', 'ble'): lambda: [observation(approved=True, token='private:token')],
            ('phone', 'lan'): lambda: [observation(), observation(device_id='other')]})
        result = service.discover('电脑', 'phone')
        self.assertEqual(['ble', 'lan', 'ssh'], result['unavailable'])
        self.assertEqual(1, len(result['candidates']))
        self.assertNotIn('hidden-adapter-details', json.dumps(result))
        self.assertNotIn('private:token', json.dumps(result))
        with self.assertRaises(EnrollmentError):
            service.discover('电脑', 'phone', 'usb')
        with self.assertRaises(EnrollmentError):
            service.enroll('untrusted', 'join-1', 'repair', {'verified': True})
        self.assertFalse(self.approvals or self.writes)

    def test_observer_rechecked_and_returned_data_cannot_override_identity(self):
        journal = verified_journal(self.root, self.clock)
        self.approved = True
        for change in (dict(authenticated=False), dict(device_id='other'), dict(path_id='other'),
                       dict(observed_at=800, expires_at=900)):
            with self.subTest(change=change):
                self.rows = [observation()]
                row = self.adapter.discover('USB', 'phone')['candidates'][0]
                row.update(device_id='other', path_id='other', authenticated=True)
                self.rows[0].update(change)
                with self.assertRaisesRegex(EnrollmentError, 'live_identity'):
                    self.adapter.enroll(row['candidate_id'], 'join-1', 'repair', journal)
        self.assertFalse(self.approvals or self.writes)

    def test_original_verifier_and_matching_observer_device_path_required(self):
        for index, options in enumerate((dict(verify=False), dict(observer_id='other'),
                                         dict(device_id='other'), dict(path_id='other'),
                                         dict(proxy=True, path_id='other'),
                                         dict(proxy=True, device_id='other'))):
            with self.subTest(options=options):
                journal = verified_journal(self.root.with_name(str(index)), self.clock, **options)
                with self.assertRaises(EnrollmentError):
                    self.adapter.enroll(self.choose(), 'join-1', 'repair', journal)
                self.assertEqual('not_registered', journal.inspect('join-1')['registration_state'])
        self.assertFalse(self.approvals or self.writes)

    def test_expired_independent_proxy_observation_never_registers(self):
        journal = verified_journal(self.root, self.clock, proxy=True)
        self.now += 20
        self.approved = True
        with self.assertRaisesRegex(EnrollmentError, 'evidence_expired'):
            self.adapter.enroll(self.choose(), 'join-1', 'repair', journal)
        self.assertFalse(self.approvals or self.writes)

    def test_only_explicit_exact_decision_and_single_verified_capability(self):
        journal = verified_journal(self.root, self.clock)
        candidate = self.choose()
        for denied in (False, None, 1, 'yes', {'approved': True}):
            self.approved = denied
            with self.assertRaises(PermissionError):
                self.adapter.enroll(candidate, 'join-1', 'repair', journal)
        self.assertEqual('not_registered', journal.inspect('join-1')['registration_state'])
        self.assertFalse(self.writes)
        self.approved = True
        status = self.adapter.enroll(candidate, 'join-1', 'repair', journal)
        self.assertEqual('registered', status['registration_state'])
        self.assertFalse(status['managed_use_authorized'] or status['native_execution_attested'])
        self.assertNotIn('synthetic:member', json.dumps(status))
        publication, decision = self.writes[0]
        self.assertEqual(self.approvals[-1], decision)
        self.assertEqual(('pc', 'usb-1', 'phone', 'repair', 'shell', 'read.probe'),
                         tuple(decision[k] for k in ('device_id', 'path_id', 'observer_id',
                                                     'purpose', 'capability_id', 'action')))
        self.assertEqual(publication['request_sha256'], decision['request_sha256'])
        self.assertNotIn('files', json.dumps(decision))
        self.assertEqual(status, self.adapter.enroll(candidate, 'join-1', 'repair', journal))
        self.assertEqual(1, len(self.writes))
        self.assertEqual('member', self.adapter.discover('USB', 'phone')['state'])

    def test_existing_identity_or_node_cannot_be_rebound_even_with_refresh_hook(self):
        journal = verified_journal(self.root, self.clock)
        self.approved = True
        service = self.service(can_refresh=lambda decision: True)
        candidate = self.choose(service)
        for directory in ({'pc': 'older'}, {'different-device': 'pc'}, {'pc': 'pc', 'other': 'pc'}):
            self.directory = directory
            with self.assertRaisesRegex(EnrollmentError, 'existing_member'):
                service.enroll(candidate, 'join-1', 'repair', journal)
        self.assertFalse(self.approvals or self.writes)

    def test_current_invitation_revalidates_same_identity_but_never_grants(self):
        journal = verified_journal(self.root, self.clock, proxy=True)
        self.directory['pc'] = 'proxy-node'
        self.approved = True
        with self.assertRaisesRegex(EnrollmentError, 'existing_member_requires_reuse'):
            self.adapter.enroll(self.choose(), 'join-1', 'repair', journal)

        def fresh_invitation(decision):
            if decision['purpose'] != 'repair':
                raise PermissionError('internal authority details')
            return (decision['node_id'], decision['device_id'], decision['operation_id']) == (
                'proxy-node', 'pc', 'join-1')

        service = self.service(can_refresh=fresh_invitation)
        candidate = self.choose(service)
        with self.assertRaisesRegex(PermissionError, '^rescue_explicit_decision_required$'):
            service.enroll(candidate, 'join-1', 'different purpose', journal)
        self.assertFalse(self.writes)
        status = service.enroll(candidate, 'join-1', 'repair', journal)
        self.assertTrue(self.writes[0][1]['existing_identity'])
        self.assertEqual('registered', status['registration_state'])
        self.assertFalse(status['managed_use_authorized'])
        self.assertEqual({'pc': 'proxy-node'}, self.directory)

    def test_decision_cannot_change_original_or_outlive_evidence(self):
        journal = verified_journal(self.root, self.clock)

        def late(decision):
            self.now = decision['expires_at']
            decision.update(node_id='other', expires_at=self.now + 600)
            return True
        service = self.service(authorize=late)
        with self.assertRaisesRegex(EnrollmentError, 'evidence_expired'):
            service.enroll(self.choose(service), 'join-1', 'repair', journal)
        self.assertEqual('not_registered', journal.inspect('join-1')['registration_state'])
        self.assertFalse(self.writes)

    def test_proxy_lost_registration_reply_is_never_replayed(self):
        def lost(publication, decision):
            self.register(publication, decision)
            raise RuntimeError('private transport error')

        self.approved = True
        service = self.service(registrar=lost)
        journal = verified_journal(self.root, self.clock, proxy=True)
        candidate = self.choose(service)
        first = service.enroll(candidate, 'join-1', 'repair', journal)
        self.assertEqual('unknown', first['registration_state'])
        self.assertTrue(first['source_connection_verified'])
        self.assertEqual(1020, self.writes[0][1]['expires_at'])
        self.assertEqual(first, service.enroll(candidate, 'join-1', 'repair', journal))
        self.assertEqual(1, len(self.writes))
        self.assertEqual({'pc': 'proxy-node'}, self.directory)


if __name__ == '__main__':
    unittest.main()
