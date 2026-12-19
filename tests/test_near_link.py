import hashlib
import json
from queue import Queue
import select
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from assistant_mesh import near_link
from assistant_mesh.server import serve
from assistant_mesh.worker import Worker


@unittest.skipUnless(shutil.which('openssl'), 'OpenSSL is required for disposable test certificates')
class NearLinkTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.root = Path(directory.name)
        cls._openssl(
            'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256', '-nodes',
            '-keyout', 'ca.key', '-out', 'ca.pem', '-days', '1', '-subj', '/CN=Near Link test CA',
            '-addext', 'basicConstraints=critical,CA:TRUE',
            '-addext', 'keyUsage=critical,keyCertSign',
        )
        (cls.root / 'leaf.ext').write_text(
            'basicConstraints=critical,CA:FALSE\n'
            'keyUsage=critical,digitalSignature\n'
            'extendedKeyUsage=serverAuth,clientAuth\n',
            encoding='utf-8',
        )
        cls.pins = {}
        for serial, name in enumerate(('laptop', 'phone', 'unregistered'), 1):
            cls._openssl(
                'req', '-new', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256', '-nodes',
                '-keyout', name + '.key', '-out', name + '.csr', '-subj', '/CN=' + name,
            )
            cls._openssl(
                'x509', '-req', '-in', name + '.csr', '-CA', 'ca.pem', '-CAkey', 'ca.key',
                '-set_serial', str(serial), '-days', '1', '-extfile', 'leaf.ext',
                '-out', name + '.pem',
            )
            (cls.root / (name + '.key')).chmod(0o600)
            der = cls._openssl('x509', '-in', name + '.pem', '-outform', 'DER')
            cls.pins[name] = hashlib.sha256(der).hexdigest()
        cls._config('laptop', 'laptop', {'phone': cls.pins['phone']})
        cls._config('phone', 'phone', {'laptop': cls.pins['laptop']})

    @classmethod
    def _openssl(cls, *args):
        return subprocess.run(
            ['openssl', *args], cwd=cls.root, check=True, capture_output=True, timeout=10,
        ).stdout

    @classmethod
    def _config(cls, name, certificate, peers, *, node_id=None, mesh_id='near-link-fixture',
                **settings):
        config = cls.root / (name + '.json')
        config.write_text(json.dumps({
            'mesh_id': mesh_id,
            'node_id': node_id or certificate,
            'certificate': certificate + '.pem',
            'private_key': certificate + '.key',
            'ca_certificate': 'ca.pem',
            'peers': peers,
            **settings,
        }), encoding='utf-8')
        config.chmod(0o600)
        return config

    def _command(self, name, *args):
        return [sys.executable, '-m', 'assistant_mesh.near_link',
                '--config', str(self.root / (name + '.json')), *map(str, args)]

    def _private_json(self, name, config):
        path = self.root / (name + '.json')
        path.write_text(json.dumps(config), encoding='utf-8')
        path.chmod(0o600)
        return str(path)

    def test_device_query_uses_pinned_near_and_original_control_receipt(self):
        tokens = {}
        for label in ('bridge', 'control', 'denied'):
            path = self.root / (label + '.token')
            path.write_text(uuid4().hex, encoding='ascii')
            path.chmod(0o600)
            tokens[label] = str(path)
        config = {
            'node_id': 'laptop', 'port': 0, 'database': str(self.root / 'device-query.sqlite'),
            'peers': [
                {'role': 'agent_peer', 'node': node, 'token_file': tokens[label],
                 'capabilities': ['device.query'] if label != 'denied' else []}
                for label, node in (('bridge', 'phone'), ('control', 'phone'), ('denied', 'unregistered'))
            ],
        }
        servers = Queue()
        authority = Thread(target=serve, args=(config, lambda httpd, *_: servers.put(httpd)), daemon=True)
        authority.start()
        httpd = servers.get(timeout=5)
        self.addCleanup(authority.join, 5)
        self.addCleanup(httpd.shutdown)

        url = f'http://127.0.0.1:{httpd.server_port}'
        authority_configs = {label: self._private_json('query-' + label,
            {'control_url': url, 'token_file': path}) for label, path in tokens.items()}
        target = self._config('query-laptop', 'laptop',
            {'phone': self.pins['phone'], 'unregistered': self.pins['unregistered']})
        ungranted = self._config('query-ungranted', 'unregistered', {'laptop': self.pins['laptop']})
        peers = self._private_json('query-peers', {'phone': authority_configs['bridge'],
            'unregistered': authority_configs['denied']})

        def worker(node, identity, port):
            return Worker({'node_id': node, 'control_url': url, 'token_file': tokens['control'],
                'device_query_peers': {'laptop': {
                    'near': {'config': str(identity), 'address': '127.0.0.1', 'port': port},
                    'control': authority_configs['control'],
                }}})

        def query(sender, operation_id, **kwargs):
            args = {'peer': 'laptop', 'query': 'disk', 'operation_id': operation_id, **kwargs}
            response = sender.on_tool({'tool': 'mesh', 'arguments': {
                'action': 'device_query', 'arguments': args}})
            return response['success'], json.loads(response['contentItems'][0]['text'])

        operation_id = uuid4().hex
        with self._listener('127.0.0.1', '--device-query-peers', peers, config=target.stem) as (_, port):
            caller = worker('phone', self.root / 'phone.json', port)
            success, near = query(caller, operation_id, link='near')
            self.assertTrue(success, near)
            self.assertEqual((near['link'], near['operation_id'], near['node_id']), ('near', operation_id, 'laptop'))
            self.assertGreater(near['sample']['value']['total_bytes'], 0)
            success, power = query(caller, uuid4().hex, link='near', query='battery')
            self.assertTrue(success, power)
            self.assertIsInstance(power['sample']['value']['batteries'], list)
            success, denied = query(worker('unregistered', ungranted, port), uuid4().hex, link='near')
            self.assertFalse(success)
            self.assertEqual(denied['state'], 'rejected')

        success, control = query(caller, operation_id, link='control', status_only=True)
        self.assertTrue(success, control)
        self.assertEqual((control['link'], control['sample']), ('control', near['sample']))
        self.assertEqual(query(caller, operation_id, link='control')[1]['sample'], near['sample'])
        self.assertEqual(query(caller, operation_id, link='control', query='battery')[1]['state'], 'rejected')
        unsent_id = uuid4().hex
        self.assertEqual(query(caller, unsent_id, link='near')[1]['state'], 'unknown')
        self.assertEqual(query(caller, unsent_id, link='control', status_only=True)[1]['state'], 'missing')

    @contextmanager
    def _listener(self, address, *args, config='laptop'):
        process = subprocess.Popen(
            self._command(config, 'serve', '--bind', address, '--port', 0, *args),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertTrue(select.select([process.stdout], [], [], 5)[0], 'listener startup timed out')
            line = process.stdout.readline()
            self.assertTrue(line, process.stderr.read() if process.poll() is not None else '')
            ready = json.loads(line)
            self.assertEqual(ready['status'], 'listening')
            self.assertEqual(ready['address'], address)
            yield process, ready['port']
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                _, error = process.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=2)
                self.fail('listener did not close promptly')
            self.assertEqual(process.returncode, 0, error)

    def _client(self, config, action, port, *args, address='127.0.0.1'):
        return subprocess.run(
            self._command(config, action, '--address', address, '--peer', 'laptop',
                          '--port', port, *args),
            text=True, capture_output=True, timeout=7,
        )

    def test_cli_authentication_delivery_and_shutdown(self):
        output = self.root / 'received.bin'
        source = self.root / 'payload.bin'
        payload = bytes(range(256)) * (near_link.MAX_DATA_BYTES // 256)
        source.write_bytes(payload)
        self._config('unknown-cert', 'unregistered', {'laptop': self.pins['laptop']}, node_id='phone')
        self._config('wrong-node', 'phone', {'laptop': self.pins['laptop']}, node_id='another-phone')
        self._config('wrong-mesh', 'phone', {'laptop': self.pins['laptop']}, mesh_id='other-mesh')
        self._config('wrong-target-pin', 'phone', {'laptop': self.pins['unregistered']})

        with self._listener('127.0.0.1', '--receive-once', output) as (listener, port):
            for config in ('unknown-cert', 'wrong-node', 'wrong-mesh', 'wrong-target-pin'):
                with self.subTest(config=config):
                    result = self._client(config, 'send', port, '--file', source)
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertEqual(result.stdout, '')
                    self.assertFalse(output.exists())
            ping = self._client('phone', 'ping', port)
            self.assertEqual(ping.returncode, 0, ping.stderr)
            self.assertEqual(json.loads(ping.stdout)['status'], 'pong')

            request_id = '0123456789abcdef' * 2
            sent = self._client('phone', 'send', port, '--file', source, '--request-id', request_id)
            self.assertEqual(sent.returncode, 0, sent.stderr)
            self.assertEqual(json.loads(sent.stdout), {
                'protocol': near_link.PROTOCOL, 'mesh_id': 'near-link-fixture',
                'source_node_id': 'laptop', 'target_node_id': 'phone',
                'request_id': request_id, 'status': 'handled',
            })
            self.assertEqual(output.read_bytes(), payload)
            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
            source.write_bytes(b'would overwrite')
            duplicate = self._client('phone', 'send', port, '--file', source)
            self.assertEqual(duplicate.returncode, 2, duplicate.stderr)
            self.assertEqual(json.loads(duplicate.stdout)['status'], 'unhandled')
            self.assertEqual(output.read_bytes(), payload)

            with socket.create_connection(('127.0.0.1', port), timeout=2) as stalled:
                listener.terminate()
                try:
                    self.assertEqual(stalled.recv(1), b'')
                except ConnectionResetError:
                    pass
                self.assertEqual(listener.wait(timeout=2), 0)

    def test_authorized_relay_requires_original_target_pin_and_receipt(self):
        self._config('relay', 'unregistered', {'phone': self.pins['phone'], 'laptop': self.pins['laptop']},
                     node_id='relay')
        self._config('source', 'phone', {'relay': self.pins['unregistered'], 'laptop': self.pins['laptop']})
        # Misroute the fixed target to a different authenticated TLS server.
        self._config('decoy', 'unregistered', {'phone': self.pins['phone']}, node_id='laptop')
        output = self.root / 'relay-delivery'
        payload = self.root / 'relay-input'
        payload.write_bytes(b'only the actual target')
        operation_id = uuid4().hex
        for destination in ('decoy', 'laptop'):
            with self._listener('127.0.0.1', '--receive-once', output, config=destination) as (_, target_port):
                rules = self._private_json('forward', {'phone': {
                    'laptop': {'address': '127.0.0.1', 'port': target_port}}})
                with self._listener('127.0.0.1', '--forward-peers', rules, config='relay') as (_, port):
                    result = self._client('source', 'send', port, '--via', 'relay', '--file', payload,
                                          '--request-id', operation_id)
                    if sys.version_info < (3, 11):
                        # Without StreamWriter.start_tls even the real target must be refused.
                        self.assertEqual(result.returncode, 1, result.stderr)
                        self.assertIn('relay_requires_python_311', result.stderr)
                        self.assertFalse(output.exists())
                    elif destination == 'decoy':
                        self.assertEqual(result.returncode, 1, result.stderr)
                        self.assertIn('target_certificate_mismatch', result.stderr)
                        self.assertFalse(output.exists())
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        receipt = json.loads(result.stdout)
                        self.assertEqual((receipt['status'], receipt['request_id'], receipt['source_node_id']),
                                         ('handled', operation_id, 'laptop'))
                        self.assertEqual(output.read_bytes(), payload.read_bytes())

    def test_ipv6_listener_without_consumer(self):
        if not socket.has_ipv6:
            self.skipTest('IPv6 is unavailable')
        with socket.socket(socket.AF_INET6) as socket_probe:
            try:
                socket_probe.bind(('::1', 0))
            except OSError:
                self.skipTest('IPv6 loopback is unavailable')
        source = self.root / 'ipv6.bin'
        source.write_bytes(b'nearby')
        with self._listener('::1') as (_, port):
            result = self._client('phone', 'send', port, '--file', source, address='::1')
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual(json.loads(result.stdout)['status'], 'unhandled')

    def test_no_negotiated_alpn_requires_opt_in_and_pinned_identity(self):
        self._config('compatible-laptop', 'laptop', {'phone': self.pins['phone']}, allow_no_alpn=True)
        request_id = '0123456789abcdef' * 2

        def ping_without_alpn(port, certificate, source_node_id, *, protocol=near_link.PROTOCOL):
            tls = ssl.create_default_context(cafile=str(self.root / 'ca.pem'))
            tls.check_hostname = False
            tls.minimum_version = tls.maximum_version = ssl.TLSVersion.TLSv1_3
            tls.load_cert_chain(self.root / (certificate + '.pem'), self.root / (certificate + '.key'))
            request = json.dumps({
                'protocol': protocol, 'kind': 'ping', 'mesh_id': 'near-link-fixture',
                'source_node_id': source_node_id, 'target_node_id': 'laptop',
                'request_id': request_id,
            }).encode('utf-8')
            with socket.create_connection(('127.0.0.1', port), timeout=2) as tcp:
                with tls.wrap_socket(tcp) as channel, channel.makefile('rb') as frames:
                    self.assertIsNone(channel.selected_alpn_protocol())
                    server_der = channel.getpeercert(binary_form=True)
                    self.assertEqual(hashlib.sha256(server_der).hexdigest(), self.pins['laptop'])
                    try:
                        channel.sendall(len(request).to_bytes(4, 'big') + request)
                        header = frames.read(4)
                    except (BrokenPipeError, ConnectionResetError):
                        return None
                    if not header:
                        return None
                    return json.loads(frames.read(int.from_bytes(header, 'big')))

        with self._listener('127.0.0.1') as (_, port):
            self.assertIsNone(ping_without_alpn(port, 'phone', 'phone'))
        with self._listener('127.0.0.1', config='compatible-laptop') as (_, port):
            self.assertEqual(ping_without_alpn(port, 'phone', 'phone'), {
                'protocol': near_link.PROTOCOL, 'status': 'pong', 'mesh_id': 'near-link-fixture',
                'source_node_id': 'laptop', 'target_node_id': 'phone', 'request_id': request_id,
            })
            self.assertIsNone(ping_without_alpn(port, 'unregistered', 'phone'))
            self.assertIsNone(ping_without_alpn(port, 'phone', 'unknown-node'))
            self.assertIsNone(ping_without_alpn(port, 'phone', 'phone', protocol='other/1'))
            ping = self._client('phone', 'ping', port)
            self.assertEqual(ping.returncode, 0, ping.stderr)

    def test_wildcard_and_public_addresses_are_rejected(self):
        for address in ('0.0.0.0', '::', '8.8.8.8', '2001:4860:4860::8888', 'localhost'):
            with self.subTest(address=address):
                result = subprocess.run(
                    self._command('laptop', 'serve', '--bind', address, '--port', 0),
                    text=True, capture_output=True, timeout=3,
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn('numeric_local_ip_required', result.stderr)
