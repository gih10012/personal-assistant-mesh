"""Controlled time, private synthetic files and isolated loopback links only."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import time
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from assistant_mesh import rescue_files as files
from assistant_mesh.rescue_file_rpc import CHUNK, ControlSource
from assistant_mesh.rescue_file_routes import FileRoutes
from assistant_mesh.store import Conflict
from assistant_mesh.worker import Client
from tests.test_rescue_files import ReceiverFixture
from tests.test_rescue_members import INVITE, OWNER, decision, publication


class FileRoutingTests(ReceiverFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.allow()
        self.paths = self.local.rescue_calls.paths
        self.seen = []
        self.endpoint = self.private('second', dict(mesh_id='mesh', node_id='authority', target_node_id='peer',
                                                   token_file=self.token, control_url='https://other.invalid'))
        self.configure(self.control, self.endpoint)

    def configure(self, first, second):
        self.policy['routes'] = {'first': dict(kind='usb', control=first),
                                 'second': dict(kind='wifi', control=second)}
        self.private('server', self.config)

    def links(self):
        view = self.members.overview(self.paths, 'peer', peer=OWNER)
        return {path['kind']: path for path in view['connectivity']['paths']}

    @contextlib.contextmanager
    def clock(self):
        # First cold probe has lower latency despite second being more recent.
        ticks = iter([0, .001, .01, .03] + [i / 100 for i in range(4, 100)])
        with patch('assistant_mesh.rescue_file_routes.time') as clock:
            clock.monotonic.side_effect = lambda: next(ticks)
            yield

    def fetch(self):
        with self.clock(), patch.object(Client, 'request', side_effect=self.request):
            result = self.call()
        self.assertEqual(result['state'], 'finished')
        self.assertEqual(result['selection_reason'], 'measured_transfer')
        links = self.links()
        self.assertEqual(result['path_id'], links['usb']['path_id'])
        self.assertEqual(links['usb']['receipts'], {'file.read': self.op})
        self.assertEqual(links['wifi']['receipts'], {})
        self.reads.clear()
        return links['wifi']['path_id'], links['usb']['path_id']

    def release(self, old, new):
        return files.execute(self.owner, 'release', 'peer', self.op, path_id=old, replacement=new)

    def test_cold_latency_then_measured_size_stability_and_scope(self):
        paths = self.paths

        def observed(alias, latency, rate=None):
            paths.discover('peer', 1, alias, 'wifi')
            paths.observe('peer', 1, alias, authenticated_node='peer', capabilities=['file.read'],
                          latency_ms=latency, throughput_bps=rate)

        def select(remaining):
            view = paths.select('peer', 1, 'file.read', bytes_to_send=remaining, explain=True)
            return view['path_id'], view['selection_reason']

        observed('fast-ping', 1)
        observed('wide', 20)
        self.assertEqual(('fast-ping', 'measured_latency'), select(10000))
        observed('fast-ping', 1, 100000)
        observed('wide', 20, 100000000)
        self.assertEqual(('fast-ping', 'measured_transfer'), select(1))
        self.assertEqual(('wide', 'measured_transfer'), select(1000000))
        paths.failed('peer', 1, 'wide')
        observed('wide', 1, 100000)
        self.assertEqual(('fast-ping', 'measured_transfer'), select(9999))
        self.assertEqual(self.links()['wifi']['state'], 'expired')
        with patch.object(Client, 'request') as send:
            self.assertEqual(self.members.overview(self.paths, 'peer', peer=OWNER)
                             ['capabilities'][0]['verified_paths'], [])
            send.assert_not_called()

    def test_two_loopback_controls_switch_at_lost_ack_without_restarting(self):
        first, second = self.start('actual-one'), self.start('actual-two')
        self.configure(first, second)
        first_url = json.loads(Path(first).read_text())['control_url']
        send = Client.request

        def drop(client, path, request, **kwargs):
            value = send(client, path, request, **kwargs)
            if request['count']:
                route = 'first' if client.url == first_url else 'second'
                self.seen.append((route, request['operation_id'], request['offset']))
                if route == 'first' and request['offset'] == CHUNK:
                    raise ConnectionError('lost reply')
            return value

        with self.clock(), patch.object(Client, 'request', new=drop):
            result = self.call()
        self.assertEqual(self.seen, [('first', self.op, 0), ('first', self.op, CHUNK),
                                     ('second', self.op, CHUNK), ('second', self.op, 2 * CHUNK)])
        self.assertEqual(result['selection_reason'], 'path_changed')
        self.assertEqual(result['state'], 'finished')
        self.assertEqual(self.result.read_bytes(), self.body)
        links = self.links()
        self.assertEqual(links['usb']['state'], 'unreachable')
        self.assertLess(links['usb']['stability'], 1)
        self.assertEqual(links['wifi']['stability'], 1)
        self.assertGreater(links['wifi']['throughput_bps'], 0)
        self.assertEqual(links['wifi']['receipts'], {})
        with patch.object(Client, 'request') as network:
            with self.assertRaises(Conflict):
                self.release(links['usb']['path_id'], links['wifi']['path_id'])
            self.assertEqual(self.call(), result)
            network.assert_not_called()

    def test_expired_standby_must_pass_new_probe_before_next_range(self):
        now = [1000]
        self.local.store.clock = lambda: now[0]
        routes = FileRoutes(self.paths, self.policy['routes'], self.spec, self.op, lambda _: None)
        self.addCleanup(routes.close)
        first, second = routes.sources

        def read(source, offset, count):
            self.seen.append((source.path, offset, count))
            if source.path == self.control and count:
                now[0] += 31
                raise TimeoutError('lost transport')
            return self.body[offset:offset + count]

        with self.clock(), patch.object(ControlSource, 'read', new=read):
            routes.probe()
            data, path = routes.read(CHUNK, CHUNK, len(self.body) - CHUNK)
        self.assertEqual(data, self.body[CHUNK:2 * CHUNK])
        self.assertEqual(path['path_id'], second)
        self.assertEqual(routes.tried, {first})
        self.assertEqual(self.seen, [(self.control, 0, 0), (self.endpoint, 0, 0),
                                     (self.control, CHUNK, CHUNK), (self.endpoint, 0, 0),
                                     (self.endpoint, CHUNK, CHUNK)])

    def test_permission_denial_does_not_try_another_link(self):
        def denied(source, offset, count):
            if count:
                self.seen.append(source.path)
                raise PermissionError('denied')
            return b''

        with self.clock(), patch.object(ControlSource, 'read', new=denied):
            with self.assertRaises(PermissionError):
                self.call()
        self.assertEqual(self.seen, [self.control])
        self.assertFalse(self.result.exists())
        self.assertEqual(self.call('file-status')['offset'], 0)

    def test_release_requires_original_single_path_and_independent_reread(self):
        old, new = self.fetch()
        original = self.result.stat().st_ino
        def read(client, path, request, **kwargs):
            self.assertEqual(client.url, 'https://unused.invalid')
            self.assertEqual(request['operation_id'], self.op)
            return self.request(path, request, **kwargs)

        args = ['--config', self.owner, 'release', '--node-id', 'peer', '--operation-id', self.op,
                '--path-id', old, '--replacement', new]
        output = io.StringIO()
        with patch.object(Client, 'request', new=read), contextlib.redirect_stdout(output):
            self.assertEqual(files.main(args), 0)
        self.assertEqual(json.loads(output.getvalue()), {'state': 'released', 'path_id': old, 'released_to': new})
        self.assertEqual(self.reads, [(0, CHUNK), (CHUNK, CHUNK), (2 * CHUNK, len(self.body) - 2 * CHUNK)])
        self.assertEqual(self.result.stat().st_ino, original)
        self.assertEqual(self.result.read_bytes(), self.body)
        self.assertEqual(self.links()['wifi']['state'], 'released')
        self.assertEqual(self.links()['usb']['state'], 'verified')
        with patch.object(Client, 'request') as network:
            with self.assertRaises(Conflict):
                self.release(old, new)
            network.assert_not_called()

    def test_choose_one_installed_standby_for_independent_proof_even_on_resume(self):
        standby, old = self.fetch()
        second = uuid4().hex
        with patch.object(Client, 'request') as network:
            with self.assertRaises(PermissionError):
                files.execute(self.owner, 'fetch', 'peer', second, file_id='note', path_id='unknown')
            network.assert_not_called()

        def lost(client, path, request, **kwargs):
            self.assertEqual(client.url, 'https://other.invalid')
            if request['offset'] == CHUNK:
                raise TimeoutError('standby unavailable')
            return self.request(path, request)

        with patch.object(Client, 'request', new=lost):
            value = files.execute(self.owner, 'fetch', 'peer', second, file_id='note', path_id=standby)
        self.assertEqual((value['state'], value['offset']), ('partial', CHUNK))
        self.assertEqual(self.links()['usb']['state'], 'verified')
        with self.assertRaises(Conflict):
            files.execute(self.owner, 'fetch', 'peer', second, file_id='note', path_id=old)

        def read(client, path, request, **kwargs):
            self.assertEqual(client.url, 'https://other.invalid')
            self.assertEqual(request['operation_id'], second)
            return self.request(path, request)

        with patch.object(Client, 'request', new=read):
            done = files.execute(self.owner, 'resume', 'peer', second)
            self.assertEqual((done['state'], done['path_id']), ('finished', standby))
            self.assertEqual(done['selection_reason'], 'verified_path')
            retired = files.execute(self.owner, 'release', 'peer', second, path_id=old, replacement=standby)
            self.assertEqual(retired, dict(state='released', path_id=old, released_to=standby))
        self.assertTrue(self.result.exists())
        self.assertEqual((self.dest / (second+'-note')).read_bytes(), self.body)

    def test_empty_file_is_valid_but_cannot_prove_independent_data_transfer(self):
        self.spec.update(size=0, sha256=hashlib.sha256(b'').hexdigest())
        self.private('server', self.config)
        self.private('exports', dict(note=self.entry))
        self.private('document', b'')
        with self.clock(), patch.object(Client, 'request', side_effect=self.request):
            result = self.call()
        self.assertEqual(result['state'], 'finished')
        self.assertEqual(result['selection_reason'], 'measured_latency')
        self.assertEqual(self.result.read_bytes(), b'')
        links = self.links()
        self.assertEqual(links['usb']['receipts'], {})
        with patch.object(Client, 'request') as network:
            with self.assertRaisesRegex(Conflict, 'not_verified'):
                self.release(links['wifi']['path_id'], links['usb']['path_id'])
            network.assert_not_called()

    def test_corrupted_original_execution_receipt_cannot_be_used_for_release(self):
        old, new = self.fetch()
        with self.local.store.transaction() as db:
            db.execute("UPDATE mesh_executions SET result='{}' WHERE request_id=?", (self.op,))
        with patch.object(Client, 'request') as network:
            with self.assertRaisesRegex(Conflict, 'receipt_mismatch'):
                self.release(old, new)
            network.assert_not_called()

    def test_invalid_replacement_or_changed_receipt_never_retires_original(self):
        old, new = self.fetch()
        with patch.object(Client, 'request') as network:
            with self.assertRaises(ValueError):
                self.release(new, new)
            with self.assertRaises(Conflict):
                self.release(new, old)
            with self.assertRaises(Conflict):
                self.release('never-configured', new)
            network.assert_not_called()
        with patch.object(ControlSource, 'read', side_effect=lambda _, count: b'?' * count):
            with self.assertRaisesRegex(Conflict, 'replacement_changed'):
                self.release(old, new)
        self.assertEqual(self.links()['wifi']['state'], 'verified')

    def test_changed_credentials_invalidate_overview_and_block_release_without_io(self):
        old, new = self.fetch()
        self.private('credential', uuid4().hex)
        with patch.object(Client, 'request') as network:
            view = self.members.overview(self.paths, 'peer', peer=OWNER)
            self.assertEqual(view['capabilities'][0]['verified_paths'], [])
            self.assertNotEqual(view['connectivity']['mode'], 'connected')
            with self.assertRaises(Conflict):
                self.release(old, new)
            network.assert_not_called()

    def test_changed_route_during_independent_read_is_fenced(self):
        old, new = self.fetch()

        def change(path, request, **kwargs):
            value = self.request(path, request)
            if request['offset'] == CHUNK:
                self.paths.failed('peer', 1, old)
            return value

        with patch.object(Client, 'request', side_effect=change):
            with self.assertRaises(Conflict):
                self.release(old, new)
        self.assertIsNone(self.links()['wifi']['released_to'])

    def test_revoke_while_verifying_replacement_leaves_original_receipt(self):
        old, new = self.fetch()

        def retire(path, request, **kwargs):
            value = self.request(path, request)
            self.members.dispatch('leave', dict(request_id='exit', node_id='peer', version=3), peer=OWNER)
            return value

        with patch.object(Client, 'request', side_effect=retire):
            with self.assertRaises(PermissionError):
                self.release(old, new)
        self.assertEqual(self.reads, [(0, CHUNK)])
        self.assertEqual(self.call('file-status')['state'], 'finished')
        self.assertEqual(self.members.inspect('peer')['state'], 'left')

    def test_same_endpoint_via_another_alias_cannot_be_an_alternative(self):
        for name, url in [('control', 'https://unused.invalid:443'), ('loopback', 'http://localhost:8123')]:
            primary = json.loads(Path(self.control).read_text())
            if name == 'loopback':
                self.private('control', dict(primary, control_url='http://127.0.0.1:8123'))
            self.private('second', dict(primary, control_url=url))
            with self.subTest(url=url), patch.object(Client, 'request') as network:
                with self.assertRaisesRegex(Conflict, 'duplicate_file_endpoint'):
                    self.call()
                network.assert_not_called()

    def test_pause_and_rejoin_fence_interrupted_transfer_and_old_generation(self):
        self.interrupt()
        for action, version in [('pause', 3), ('leave', 4)]:
            self.members.dispatch(action, dict(request_id=action, node_id='peer', version=version), peer=OWNER)
            with patch.object(Client, 'request') as network:
                with self.assertRaises(PermissionError):
                    self.call('resume')
                network.assert_not_called()
        cap = dict(capability_id='file.read', action='note', operation_id='second-check',
                   expires_at=int(time.time()) + 600)
        self.members.dispatch('invite', dict(INVITE, **cap, version=5, request_id='rejoin'), peer=OWNER)
        self.members.register(publication(**cap), decision(**cap))
        self.members.dispatch('grant', dict(self.grant, request_id='new', version=7), peer=OWNER)
        self.assertEqual(self.members.inspect('peer')['previous_in_flight'], [self.op])
        self.assertEqual(self.paths.status('peer', 2)['paths'], [])
        with patch.object(Client, 'request') as network:
            with self.assertRaises(PermissionError):
                self.call('resume')
            self.assertEqual(self.call('file-status')['state'], 'partial')
            self.assertEqual(self.call('cancel')['state'], 'cancelled')
            network.assert_not_called()
        self.assertEqual(self.members.inspect('peer')['previous_in_flight'], [])
        self.assertFalse(self.result.exists())
