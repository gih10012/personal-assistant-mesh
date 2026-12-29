"""Private synthetic exports and ephemeral loopback only."""
import base64
import hashlib
import json
from pathlib import Path
from queue import Queue
import tempfile
import threading
import time
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from uuid import uuid4

from assistant_mesh import rescue_file_rpc as rpc
from assistant_mesh.networking import digest
from assistant_mesh.server import API, serve


class ExportFixture:
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.body = b'private-test-bytes' * 8305
        self.spec = dict(mesh_id='mesh', authority_id='authority', node_id='peer', device_id='device',
                         generation=1, verification_id='check-1', file_id='note',
                         size=len(self.body), sha256=hashlib.sha256(self.body).hexdigest())
        self.source = self.private('document', self.body)
        self.entry = dict(manifest=self.spec, path=self.source, expires_at=time.time() + 600)
        self.exports = self.private('exports', {'note': self.entry})
        self.token = self.private('credential', uuid4().hex)
        self.peer = dict(role='agent_peer', node='authority', capabilities=['file.read'],
                         rescue_file_exports=self.exports, token_file=self.token)
        self.target = dict(node_id='peer', database=str(self.root / 'remote'), port=0, peers=[self.peer])
        self.op = uuid4().hex

    def private(self, name, value):
        path = self.root / name
        if isinstance(value, bytes):
            path.write_bytes(value)
        else:
            path.write_text(value if isinstance(value, str) else json.dumps(value))
        path.chmod(0o600)
        return str(path)

    def start(self, name='endpoint'):
        ready = Queue()
        thread = threading.Thread(target=serve, args=(self.target, lambda srv, *_: ready.put(srv)), daemon=True)
        thread.start()
        server = ready.get(timeout=4)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        return self.private(name, dict(node_id='authority', target_node_id='peer', mesh_id='mesh',
                                       token_file=self.token, control_url='http://127.0.0.1:' + str(server.server_port)))


class ExportTests(ExportFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.api = API(self.target)
        self.body_request = dict(format=rpc.FORMAT, manifest=self.spec, operation_id=self.op,
                                 nonce=uuid4().hex, offset=0, count=5)

    def rpc(self, request=None, peer=None, path=rpc.PATH):
        return self.api.dispatch('POST', path, request or self.body_request, peer or self.peer)

    def test_receiver_over_live_control_then_owner_revokes_export(self):
        checks = []
        source = rpc.ControlSource(self.start(), self.spec, self.op, lambda: checks.append(True))
        self.assertEqual(source.read(0, 0), b'')
        self.assertEqual(source.read(23, rpc.CHUNK), self.body[23:23+rpc.CHUNK])
        self.assertEqual(source.read(len(self.body)-1, 1), self.body[-1:])
        self.assertEqual(len(checks), 6)
        self.private('exports', {})
        with self.assertRaises(HTTPError) as error:
            source.read(0, 1)
        self.assertEqual(error.exception.code, 403)
        self.assertNotIn(self.body[:64], Path(self.target['database']).read_bytes())

    def test_metadata_response_contains_no_paths_or_bytes(self):
        request = dict(self.body_request, count=0)
        self.assertEqual(self.rpc(request), dict(format=rpc.FORMAT, request_sha256=digest(request), data=''))
        self.assertEqual(base64.b64decode(self.rpc()['data']), self.body[:5])

    def test_requires_dedicated_peer_export_and_manifest(self):
        for override in [dict(role='operator'), dict(role='worker'), dict(node='other'),
                         dict(capabilities=['device.query']), dict(rescue_file_exports=None)]:
            with self.assertRaises(PermissionError):
                self.rpc(peer=dict(self.peer, **override))
        for key in self.spec:
            value = self.spec[key]
            alt = (value + 1 if type(value) is int else '0' * 64 if key == 'sha256' else 'else')
            with self.assertRaises(PermissionError):
                self.rpc(dict(self.body_request, manifest=dict(self.spec, **{key: alt})))
        with self.assertRaises(PermissionError):
            self.rpc(path=rpc.PATH + '?path=other')
        with self.assertRaisesRegex(ValueError, 'ambiguous_rescue_credential'):
            API(dict(self.target, peers=[dict(role='operator', token_file=self.token), self.peer]))

    def test_rejects_altered_ranges_paths_aliases_and_bool_integers(self):
        for bad in [dict(count=True), dict(count=-1), dict(offset=False), dict(count=rpc.CHUNK+1),
                    dict(offset=len(self.body)), dict(count=0, offset=1), dict(path=self.source),
                    dict(nonce=None), dict(operation_id='op')]:
            with self.assertRaises(ValueError):
                self.rpc(dict(self.body_request, **bad))
        for bad in [dict(size=True), dict(generation=True), dict(file_id='../file'), dict(size=rpc.LIMIT+1)]:
            with self.assertRaises(ValueError):
                self.rpc(dict(self.body_request, manifest=dict(self.spec, **bad)))

    def test_source_changed_or_expired_even_after_cache_hit(self):
        self.rpc()
        self.private('document', b'x' * len(self.body))
        with self.assertRaises(PermissionError):
            self.rpc()
        self.private('document', self.body)
        self.private('exports', dict(note=dict(self.entry, expires_at=time.time()-1)))
        with self.assertRaises(PermissionError):
            self.rpc()
        self.private('exports', dict(note=self.entry))
        path = Path(self.source)
        path.rename(self.root / 'renamed')
        path.symlink_to('renamed')
        with self.assertRaises(PermissionError):
            self.rpc()

    def test_recheck_revocation_during_source_read(self):
        original = rpc._verified_hash

        def verify(*args):
            self.private('exports', {})
            return original(*args)
        with patch.object(rpc, '_verified_hash', side_effect=verify):
            with self.assertRaises(PermissionError):
                self.rpc()

    def test_spoofed_or_short_read_and_rotated_token_before_send(self):
        path = self.private('test', dict(mesh_id='mesh', node_id='authority', target_node_id='peer',
                                        token_file=self.token, control_url='https://unused.invalid'))
        source = rpc.ControlSource(path, self.spec, self.op, lambda: None)
        with patch('assistant_mesh.worker.Client') as client:
            client.return_value.request.return_value = self.rpc()
            with self.assertRaises(ValueError):
                source.read(0, 5)
            client.return_value.request.side_effect = lambda _, body, **opts: dict(
                format=rpc.FORMAT, data='YQ==', request_sha256=digest(body))
            with self.assertRaises(ValueError):
                source.read(0, 2)
            client.reset_mock()
            self.private('credential', uuid4().hex)
            with self.assertRaises(PermissionError):
                source.read(0, 5)
            client.assert_not_called()
