"""Public rescue entry points with isolated owner files and disposable loopback peers."""
import contextlib
import io
import json
from pathlib import Path
from queue import Queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from assistant_mesh import cli, rescue_observe
from tests import test_near_link
from assistant_mesh.enrollment import ENROLLMENT_FORMAT, document_sha256, result_envelope
from assistant_mesh.enrollment_bootstrap import BootstrapError, EnrollmentBootstrap
from assistant_mesh.server import API, serve
from assistant_mesh.store import Conflict
from tests.test_enrollment_bootstrap import owned_file
from tests.test_rescue_enrollment import observation
from tests.test_rescue_members import BINDING, INVITE, OWNER
from tests.test_rescue_operations import QUERY, SOURCE, WORKER


HINT = dict(description='我手机 USB 连着的电脑', observer_id='phone')
REGISTRY = dict(node_id='peer', operation_id='check-1')


class RescueRuntimeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.now = int(time.time())
        self.row = observation(device_id='device', capabilities=['device.query'], permissions=['device.query'],
                               observed_at=self.now, expires_at=self.now + 180)
        self.snapshot = dict(BINDING, observer_id='phone', transport='usb', observations=[self.row])
        self.invite = dict(INVITE, expires_at=self.now + 150)
        self.config = dict(database=str(self.root / 'mesh.sqlite'), node_id='authority', peers=[],
                           rescue=dict(mesh_id='mesh', owner_binding='owner'),
                           rescue_observers={'phone': {'usb': self.save('observations', self.snapshot)}},
                           rescue_enrollments={'check-1': dict(node_id='peer', device_id='device',
                                                               bootstrap=str(self.root / 'manifest'))})
        self.api = API(self.config)

    def save(self, name, value):
        raw = value if isinstance(value, str) else json.dumps(value)
        return owned_file(self.root / name, raw.encode())['path']

    def verified(self, *, authority='owner', direct=False):
        # All inputs are synthetic. The executable pin points to inert fixture
        # bytes. The actual challenge runs once in process, before enrollment.
        doc = dict(format=ENROLLMENT_FORMAT, mesh_id='mesh', owner_binding='owner', node_id='peer',
                   repo_pin=dict(repository='https://example.invalid/mesh', commit='a' * 40),
                   runtime=dict(kind='interactive', expires_at=None, state_ref='private:state'),
                   join=dict(peer_id='phone', authority_id='authority', route_ref='local',
                             trust_ref='private:trust', credential_ref='private:credential'),
                   continuation=dict(project_id='project', session_ref='private:session', state_ref='private:checkpoint'))
        via = dict(source_device='device', proxy_binding='usb-1')
        if direct:
            doc.update(node_id='laptop', mesh_id='near-link-fixture')
            doc['join']['authority_id'] = 'phone'
            via = dict(source_device=None, proxy_binding=None)
        cap = dict(id='device.query', actions=['disk'], **via)
        pin = owned_file(self.root / 'inert', b'no adapter installed')
        self.manifest = dict(schema=1, enabled=True, authority_kind=authority, enrollment=doc,
                             state_dir=str(self.root / 'state'), verifier_id='independent',
                             adapter=dict(argv=[pin['path']], pins=[pin], timeout_seconds=1),
                             authorization=dict(enrollment_sha256=document_sha256(doc),
                                                valid_until=self.now + 200, capabilities=[cap]),
                             challenge=dict(operation_id='check-1', capability_id='device.query',
                                            action='disk', revision=1, ttl_seconds=120,
                                            input=owned_file(self.root / 'input', b'original input'),
                                            oracle=owned_file(self.root / 'oracle', b'original output'),
                                            proxy=None if direct else dict(via, revision=1, ttl_seconds=120)),
                             inventory=dict(commands=[], network_metadata=False, candidates=[],
                                            harness=dict(name='test', version='1', command=None)))

        def verify(request):
            return dict(via, revision=1, checked_at=int(time.time()), expires_at=self.now + 80,
                        method='actual_connection_challenge', evidence_sha256='a'*64)
        tool = EnrollmentBootstrap(self.save('manifest', self.manifest), connection_observer=verify)
        tool.bootstrap()
        tool.challenge('check-1')
        tool._journal().execute('check-1', lambda request: result_envelope(request, b'original output'))
        tool.verify('check-1')
        return tool

    def call(self, action, arguments, peer=OWNER, **lease):
        return self.api.dispatch('POST', '/v1/mesh/rescue', dict(action=action, arguments=arguments, **lease), peer)

    def choose(self):
        found = self.call('discover', HINT)
        return dict(HINT, **REGISTRY, candidate_id=found['candidates'][0]['candidate_id'])

    def listen(self, config):
        ready = Queue()
        thread = threading.Thread(target=serve, args=(dict(config, port=0),
                                  lambda server, api, _: ready.put((server, api))), daemon=True)
        thread.start()
        server, api = ready.get(timeout=4)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        return 'http://127.0.0.1:' + str(server.server_port), api

    @unittest.skipUnless(shutil.which('openssl'), 'Disposable NearLink certificates require openssl')
    def test_guided_cli_from_pinned_observation_through_query_and_leave(self):
        """Two HTTP servers, a real mTLS listener, and a synthetic disk sample."""
        fixture = test_near_link.NearLinkTest
        fixture.setUpClass()
        self.addCleanup(fixture.doClassCleanups)
        link = fixture()
        target_token = self.save('device-token', uuid4().hex)
        target, _ = self.listen(dict(database=str(self.root / 'device'), node_id='laptop',
                                     peers=[dict(SOURCE, node='phone', token_file=target_token)]))
        bridge = self.save('bridge', {'phone': self.save('control', dict(
            control_url=target, token_file=target_token))})
        self.verified(direct=True)
        with link._listener('127.0.0.1', '--device-query-peers', bridge) as (_, port):
            near = dict(config=str(link.root / 'phone.json'), address='127.0.0.1', port=port)
            observer = self.save('observer', dict(schema=1, mesh_id='near-link-fixture', owner_binding='owner',
                observer_id='phone', authority_id='phone', transport='lan', ttl_seconds=100,
                targets=[dict(label='工作电脑', path_id='local', device_type='computer',
                              near=dict(near, peer_id='laptop'))]))
            observed = subprocess.run([sys.executable, '-m', 'assistant_mesh.rescue_observe', '--config', observer],
                                      timeout=15, capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(observed.stdout)['authenticated'], 1)
            owner = self.save('owner-token', uuid4().hex)
            enrollment = dict(node_id='laptop', device_id='laptop', bootstrap=str(self.root / 'manifest'))
            config = dict(database=str(self.root / 'phone-db'), node_id='phone',
                          peers=[dict(OWNER, token_file=owner)],
                          rescue=dict(mesh_id='near-link-fixture', owner_binding='owner'),
                          rescue_enrollments={'check-1': enrollment},
                          rescue_observers={'phone': {'lan': str(rescue_observe.snapshot_path(observer))}},
                          rescue_routes={'laptop': dict(generation=1, paths={'local': dict(kind='lan', near=near)})})
            url, service = self.listen(config)
            client = self.save('client', dict(control_url=url, token_file=owner))

            def command(action, arguments):
                # Exercise raw files for prepare/join and an envelope for the grant's nested action.
                body = dict(action=action, arguments=arguments) if 'action' in arguments else arguments
                path = self.save('params', body)
                proc = subprocess.run([sys.executable, '-m', 'assistant_mesh', '--config', client,
                                       'mesh-rescue', '--action', action, '--payload-file', path],
                                      timeout=15, text=True, capture_output=True, check=True)
                for private in (str(link.root), str(self.root), link.pins['laptop'], 'original output'):
                    self.assertNotIn(private, proc.stdout)
                return json.loads(proc.stdout)

            device = dict(node_id='laptop')
            member = dict(device, generation=1)
            hint = dict(description='局域网的工作电脑')
            proposal = command('prepare', hint)
            self.assertEqual(proposal['state'], 'ready', proposal.get('needs'))
            self.assertEqual(command('overview', device)['state'], 'absent')
            join = dict(proposal['join_arguments'], request_id='join-1', purpose='recover')
            accepted = command('join', join)
            self.assertEqual(accepted['state'], 'registered')
            self.assertEqual(command('join', join), accepted)
            overview = command('prepare', hint)['overview']
            self.assertEqual(overview['needs'], ['owner_grant', 'verified_path'])
            query = dict(member, query='disk', operation_id=uuid4().hex)
            with patch('assistant_mesh.device_query.disk_usage', return_value={'available_bytes': 7}) as disk:
                self.assertEqual(command('probe', member)['mode'], 'connected')
                self.assertEqual(command('overview', device)['needs'], ['owner_grant'])
                with self.assertRaises(PermissionError):
                    service.rescue_calls.dispatch('query', query, peer=OWNER)
                disk.assert_not_called()
                grant = command('grant', dict(device, version=overview['version'], request_id='grant-1',
                                capability_id='device.query', action='disk', expires_at=self.now + 60))
                self.assertEqual(command('overview', device)['needs'], [])
                receipt = command('query', query)
                self.assertEqual(receipt['result']['sample']['value'], {'available_bytes': 7})
                self.assertEqual(command('query', query), receipt)
                command('leave', dict(device, version=grant['version'], request_id='leave-1'))
                self.assertEqual(command('overview', device)['needs'], ['owner_rejoin'])
                with self.assertRaises(PermissionError):
                    service.rescue_calls.dispatch('probe', member, peer=OWNER)
                with self.assertRaises(PermissionError):
                    service.rescue_calls.dispatch('query', dict(query, operation_id=uuid4().hex), peer=OWNER)
                self.assertEqual(command('operation', dict(device, operation_id=query['operation_id'])), receipt)
                self.assertEqual(command('join', join), accepted)
                self.assertEqual(command('prepare', hint)['overview']['state'], 'left')
                disk.assert_called_once()

    def test_cli_from_description_to_original_receipt_and_retirement(self):
        self.verified()
        token = self.save('target-token', uuid4().hex)
        endpoint, target = self.listen(dict(database=str(self.root/'device'), node_id='peer',
                                            peers=[dict(SOURCE, token_file=token)]))
        binding = self.save('link', dict(control_url=endpoint, token_file=token))
        routes = {'peer': dict(generation=1, paths={'usb-1': dict(kind='usb', control=binding)})}
        owner = self.save('owner-token', uuid4().hex)
        local, api = self.listen(dict(self.config, rescue_routes=routes, peers=[dict(OWNER, token_file=owner)]))
        client = self.save('client', dict(control_url=local, token_file=owner))

        def command(action, args):
            payload = self.save('args', dict(action=action, arguments=args))
            argv = ['mesh', '--config', client, 'mesh-rescue', '--action', action, '--payload-file', payload]
            output = io.StringIO()
            with patch('sys.argv', argv), contextlib.redirect_stdout(output):
                cli.main()
            self.assertNotIn('private:credential', output.getvalue())
            self.assertNotIn('original output', output.getvalue())
            return json.loads(output.getvalue())

        with patch('assistant_mesh.enrollment_bootstrap.StdioAdapter.__call__') as run:
            view = command('discover', HINT)
            self.assertEqual(view['state'], 'candidate')
            chosen = view['candidates'][0]
            self.assertEqual(chosen['computer_use'], 'not_applicable')
            command('invite', self.invite)
            self.assertEqual(api.rescue.identities(), {})
            enrolled = command('enroll', dict(HINT, **REGISTRY, candidate_id=chosen['candidate_id']))
            self.assertEqual(enrolled['state'], 'registered')
            self.assertFalse(enrolled['managed_use_authorized'])
            self.assertEqual(command('registration', REGISTRY), enrolled)
            self.assertEqual(command('discover', HINT)['node_id'], 'peer')
            run.assert_not_called()

        route = dict(node_id='peer', generation=1)
        self.assertEqual(command('probe', route)['mode'], 'connected')
        with self.assertRaises(PermissionError):
            self.call('query', QUERY)
        command('grant', dict(node_id='peer', version=2, request_id='grant', expires_at=self.now+65,
                              capability_id='device.query', action='disk'))
        with patch('assistant_mesh.device_query.disk_usage', return_value={'available_bytes': 14}) as disk:
            result = command('query', QUERY)
            self.assertEqual(result['result']['sample']['value']['available_bytes'], 14)
            self.assertEqual(command('query', QUERY), result)
            disk.assert_called_once()
        command('promote', dict(node_id='peer', version=3, request_id='formal'))
        self.assertEqual(command('inspect', {'node_id': 'peer'})['kind'], 'formal')
        command('leave', dict(node_id='peer', version=4, request_id='exit'))
        with self.assertRaises(PermissionError):
            api.rescue_calls.probe('peer', 1)
        self.assertEqual(command('operation', dict(node_id='peer', operation_id=QUERY['operation_id'])), result)
        self.assertEqual(command('discover', HINT)['node_id'], 'peer')
        with target.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM mesh_executions').fetchone()[0], 1)

    def test_snapshot_must_be_owner_scoped_current_and_bound(self):
        self.verified()
        candidate = self.choose()
        self.call('invite', self.invite)
        for bad in (dict(self.snapshot, mesh_id='other'), dict(self.snapshot, observer_id='other'),
                    dict(self.snapshot, transport='ble')):
            self.save('observations', bad)
            result = self.call('discover', HINT)
            self.assertEqual(result['unavailable'], ['usb'])
            self.assertEqual(result['candidates'], [])
        for row in (dict(self.row, authenticated=False), dict(self.row, observed_at=10, expires_at=20),
                    dict(self.row, path_id='usb-2'), dict(self.row, device_id='other')):
            self.save('observations', dict(self.snapshot, observations=[row]))
            with self.assertRaises(ValueError):
                self.call('enroll', candidate)
        self.save('observations', self.snapshot)
        (self.root / 'observations').chmod(0o644)
        self.assertEqual(self.call('discover', HINT)['state'], 'not_found')
        self.assertEqual(self.call('registration', REGISTRY)['state'], 'not_registered')

    def test_caller_cannot_install_observations_or_rebind_registration(self):
        self.verified()
        candidate = self.choose()
        with self.assertRaises(PermissionError):
            self.call('enroll', candidate)
        self.call('invite', self.invite)
        for extra in ({'actor': 'operator'}, {'bootstrap': 'any'}, {'observation': self.row}, {'authorized': True}):
            with self.assertRaises(ValueError):
                self.call('enroll', dict(candidate, **extra))
        with self.assertRaises(PermissionError):
            self.call('registration', dict(REGISTRY, node_id='other'))
        self.save('manifest', dict(self.manifest, enabled=False))
        with self.assertRaises(BootstrapError):
            self.call('enroll', candidate)
        self.assertEqual(self.call('registration', REGISTRY)['state'], 'not_registered')

    def test_expired_invitation_and_changed_selection_do_not_consume_challenge(self):
        self.verified()
        candidate = self.choose()
        self.call('invite', dict(self.invite, expires_at=self.now + 30))
        self.api.store.clock = lambda: self.now + 31
        with self.assertRaises(PermissionError):
            self.call('enroll', candidate)
        self.assertEqual(self.call('registration', REGISTRY)['state'], 'not_registered')
        self.snapshot['observations'].insert(0, dict(self.row, path_id='another', device_id='other'))
        self.save('observations', self.snapshot)
        view = self.call('discover', HINT)
        self.assertEqual(view['state'], 'select')
        other = next(c for c in view['candidates'] if c['device_id'] == 'other')
        with self.assertRaises(Conflict):
            self.call('invite', dict(self.invite, version=1, request_id='replace'))
        self.assertEqual(self.api.rescue.identities(), {})
        self.assertNotEqual(other['candidate_id'], candidate['candidate_id'])

    def test_operator_selects_exact_target_of_original_invitation(self):
        self.verified()
        self.snapshot['observations'].append(dict(self.row, path_id='second', device_id='other'))
        self.save('observations', self.snapshot)
        view = self.call('discover', HINT)
        choices = {c['device_id']: c['candidate_id'] for c in view['candidates']}
        self.call('invite', self.invite)
        with self.assertRaises(Conflict):
            self.call('enroll', dict(HINT, **REGISTRY, candidate_id=choices['other']))
        ok = self.call('enroll', dict(HINT, **REGISTRY, candidate_id=choices['device']))
        self.assertEqual(ok['state'], 'registered')

    def test_synthetic_manifest_cannot_register(self):
        self.verified(authority='synthetic')
        self.call('invite', self.invite)
        with self.assertRaises(PermissionError):
            self.call('enroll', self.choose())

    def test_worker_sees_bound_device_only_and_cannot_borrow_a_lease(self):
        self.verified()
        self.snapshot['observations'].append(dict(self.row, device_id='other', path_id='other', label='other'))
        self.save('observations', self.snapshot)
        self.assertEqual(self.call('discover', HINT)['state'], 'select')
        worker = dict(WORKER, capabilities=['rescue.manage'], rescue_observers=['phone'])
        store = self.api.store
        store.heartbeat('helper', ['rescue.manage'])
        store.create_task('recover', ['rescue.manage'])
        task = store.claim('helper')
        lease = dict(task_id=task['id'], epoch=task['epoch'])
        hints = dict(HINT, node_id='peer')
        for peer in (dict(worker, rescue_observers=[]), dict(worker, rescue_nodes=[]), SOURCE):
            with self.assertRaises(PermissionError):
                self.call('discover', hints, peer, **lease)
        result = self.call('discover', hints, worker, **lease)
        self.assertEqual([r['device_id'] for r in result['candidates']], ['device'])
        chosen = dict(hints, operation_id='check-1', candidate_id=result['candidates'][0]['candidate_id'])
        self.call('invite', self.invite, worker, **lease)
        with self.assertRaises(PermissionError):
            self.call('enroll', chosen, worker, task_id=task['id'], epoch=task['epoch']+1)
        self.assertEqual(self.call('enroll', chosen, worker, **lease)['state'], 'registered')
        store.update_task(task['id'], 'helper', task['epoch'], status='completed', result='done')
        with self.assertRaises(PermissionError):
            self.call('registration', REGISTRY, worker, **lease)

    def test_lost_registration_ack_observes_original_after_restart_without_replay(self):
        self.verified()
        self.call('invite', self.invite)
        candidate = self.choose()
        save = self.api.rescue.register

        def lose(*args):
            save(*args)
            raise TimeoutError
        with patch.object(self.api.rescue, 'register', side_effect=lose) as attempt:
            self.assertEqual(self.call('enroll', candidate)['state'], 'unknown')
            self.assertEqual(self.call('enroll', candidate)['state'], 'unknown')
            attempt.assert_called_once()
        self.api = API(self.config)
        (self.root/'observations').unlink()
        self.assertEqual(self.call('registration', REGISTRY)['state'], 'registered')
        self.assertEqual(self.api.rescue.inspect('peer')['version'], 2)
        self.assertEqual(self.api.rescue.inspect('peer')['capabilities'][0]['granted_until'], 0)

    def test_guided_join_reuses_verified_operation_and_overview_never_contacts_target(self):
        self.verified()
        with patch('assistant_mesh.rescue_operations.transmit_query') as transmit:
            ready = self.call('prepare', {'description': HINT['description']})
            self.assertEqual(ready['state'], 'ready')
            self.assertNotIn(str(self.root), json.dumps(ready))
            self.assertNotIn('original output', json.dumps(ready))
            self.assertEqual(self.call('list', {}), {'members': []})
            self.assertEqual(self.call('registration', REGISTRY)['state'], 'not_registered')
            args = dict(ready['join_arguments'], purpose='recover', request_id='guided')
            joined = self.call('join', args)
            self.assertEqual(joined['state'], 'registered')
            self.assertFalse(joined['managed_use_authorized'])
            self.assertEqual(self.call('join', args), joined)
            with self.assertRaises(Conflict):
                self.call('join', dict(args, purpose='changed'))
            member = self.call('prepare', HINT)
            self.assertEqual(member['state'], 'member')
            view = self.call('overview', {'node_id': 'peer'})
            self.assertEqual(member['overview'], view)
            self.assertNotIn('invitation', view)
            self.assertEqual(view['version'], 2)
            self.assertEqual(view['needs'], ['owner_grant', 'verified_path'])
            self.assertTrue(view['capabilities'][0]['verified'])
            self.assertFalse(view['capabilities'][0]['allowed'])
            self.call('leave', dict(node_id='peer', version=2, request_id='exit'))
            self.assertEqual(self.call('join', args), joined)
            view = self.call('prepare', HINT)['overview']
            self.assertEqual(view['needs'], ['owner_rejoin'])
            self.assertIsNone(view['connectivity'])
            self.assertEqual(view['state'], 'left')
            transmit.assert_not_called()

    def test_prepare_reuses_exact_member_before_requesting_an_observer(self):
        self.verified()
        self.call('join', dict(self.call('prepare', HINT)['join_arguments'], purpose='recover', request_id='join'))
        for bindings in ({}, dict(self.config['rescue_observers'], pad={'usb': str(self.root / 'unavailable')})):
            self.api = API(dict(self.config, rescue_observers=bindings))
            with patch('assistant_mesh.rescue_runtime._private_json') as read:
                for name in ('peer', 'device'):
                    result = self.call('prepare', dict(description=name))
                    self.assertEqual((result['state'], result['node_id']), ('member', 'peer'))
                    self.assertEqual(result['overview']['state'], 'active')
                    self.assertNotIn('join_arguments', result)
                read.assert_not_called()
            with self.assertRaises(Conflict):
                self.call('prepare', dict(description='device', node_id='other'))
            # An explicit transport requirement still needs that physical scope.
            scoped = self.call('prepare', dict(description='device', transports=['usb']))
            self.assertNotEqual(scoped['state'], 'member')
        self.call('leave', dict(node_id='peer', version=2, request_id='exit'))
        retired = self.call('prepare', dict(description='peer'))
        self.assertEqual(retired['overview']['needs'], ['owner_rejoin'])
        self.assertNotIn('join_arguments', retired)

    def test_prepare_handles_multiple_observers_stale_and_unauthenticated_hints(self):
        self.api = API(dict(self.config, rescue_observers=dict(
            self.config['rescue_observers'], tablet={'usb': str(self.root / 'unavailable')})))
        pick = self.call('prepare', {'description': HINT['description']})
        self.assertEqual(pick['observers'], ['phone', 'tablet'])
        self.assertEqual(self.call('prepare', HINT)['needs'], ['owner_challenge'])
        self.verified()
        for row, reason in ((dict(self.row, authenticated=False), 'device_authentication'),
                            (dict(self.row, observed_at=1000, expires_at=1002), 'fresh_observation'),
                            (dict(self.row, path_id='other'), 'current_verified_challenge')):
            self.save('observations', dict(self.snapshot, observations=[row]))
            result = self.call('prepare', HINT)
            self.assertEqual(result['needs'], [reason])
            self.assertNotIn('join_arguments', result)
        self.assertEqual(self.call('list', {})['members'], [])

    def test_changed_candidates_or_caller_supplied_proof_never_issue_an_invitation(self):
        self.verified()
        ready = self.call('prepare', HINT)
        args = dict(ready['join_arguments'], purpose='recover', request_id='guided')
        for extra in ({'expires_at': 100000}, {'authorization': True}, {'join_digest': 'mine'}):
            with self.assertRaises(ValueError):
                self.call('join', dict(args, **extra))
        self.snapshot['observations'].append(dict(self.row, path_id='second', device_id='other'))
        self.save('observations', self.snapshot)
        self.assertEqual(self.call('prepare', HINT)['needs'], ['owner_selection'])
        with self.assertRaises(Conflict):
            self.call('join', args)
        self.assertEqual(self.call('list', {})['members'], [])
        selected = self.call('prepare', dict(HINT, candidate_id=args['candidate_id']))
        self.assertEqual(self.call('join', dict(args, offer_id=selected['join_arguments']['offer_id']))['state'],
                         'registered')

    def test_scoped_agent_join_is_fenced_by_task_and_observer(self):
        self.verified()
        worker = dict(WORKER, capabilities=['rescue.manage'], rescue_observers=['phone'])
        store = self.api.store
        store.heartbeat('helper', ['rescue.manage'])
        store.create_task('recover', ['rescue.manage'])
        task = store.claim('helper')
        lease = dict(task_id=task['id'], epoch=task['epoch'])
        hints = dict(description=HINT['description'], node_id='peer')
        ready = self.call('prepare', hints, worker, **lease)
        args = dict(ready['join_arguments'], purpose='recover', request_id='accept')
        with self.assertRaises(Conflict):
            self.call('join', args)
        with self.assertRaises(PermissionError):
            self.call('join', args, dict(worker, rescue_observers=[]), **lease)
        self.assertEqual(self.call('join', args, worker, **lease)['state'], 'registered')
        self.assertEqual(self.call('overview', {'node_id': 'peer'}, worker, **lease)['state'], 'active')
        store.update_task(task['id'], 'helper', task['epoch'], status='completed', result='done')
        with self.assertRaises(PermissionError):
            self.call('join', args, worker, **lease)
        with self.assertRaises(PermissionError):
            self.call('overview', {'node_id': 'peer'}, worker, **lease)

    def test_guided_lost_reply_never_repeats_a_registration(self):
        self.verified()
        args = dict(self.call('prepare', HINT)['join_arguments'], purpose='recover', request_id='once')
        original = self.api.rescue.register

        def drop(*args):
            original(*args)
            raise TimeoutError
        with patch.object(self.api.rescue, 'register', side_effect=drop) as register:
            self.assertEqual(self.call('join', args)['state'], 'unknown')
            (self.root / 'observations').unlink()
            self.assertEqual(self.call('join', args)['state'], 'registered')
            register.assert_called_once()

    def test_interrupted_guided_invite_cannot_be_completed_with_a_different_observer_path(self):
        self.verified()
        ready = self.call('prepare', HINT)
        args = dict(ready['join_arguments'], purpose='recover', request_id='interrupted')
        dispatch = self.api.rescue.dispatch

        def interrupt(*a, **kw):
            dispatch(*a, **kw)
            raise TimeoutError
        with patch.object(self.api.rescue, 'dispatch', side_effect=interrupt):
            with self.assertRaises(TimeoutError):
                self.call('join', args)
        self.assertEqual(self.call('join', args)['state'], 'not_registered')
        self.assertEqual(self.api.rescue.inspect('peer')['version'], 1)
        self.api.rescue_runtime.sources[('phone', 'lan')] = self.save(
            'lan', dict(self.snapshot, transport='lan'))
        other = dict(observer_id='phone', description='局域网电脑')
        alternate = self.call('discover', other)['candidates'][0]['candidate_id']
        with self.assertRaises(PermissionError):
            self.call('enroll', dict(other, **REGISTRY, candidate_id=alternate))
        self.assertEqual(self.call('registration', REGISTRY)['state'], 'not_registered')
        original = dict(HINT, **REGISTRY, candidate_id=args['candidate_id'])
        self.assertEqual(self.call('enroll', original)['state'], 'registered')
