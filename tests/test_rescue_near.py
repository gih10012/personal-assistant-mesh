"""Real loopback rescue routes with disposable mTLS and a synthetic device."""
import json
from queue import Queue
import shutil
import socket
from threading import Thread
import unittest
from unittest.mock import patch
from uuid import uuid4

from assistant_mesh.device_query import transmit_query
from assistant_mesh.server import API, serve
from assistant_mesh.store import Conflict
from tests import test_near_link
from tests.test_rescue_members import INVITE, OWNER, decision, publication


MEMBER = dict(node_id='laptop', generation=1)
RETURN = dict(role='agent_peer', node='laptop', capabilities=['rescue.return'],
              rescue_generation=1, rescue_path='local')


@unittest.skipUnless(shutil.which('openssl'), 'Disposable NearLink certificates require openssl')
class RescueNearTests(unittest.TestCase):
    def setUp(self):
        fixture = test_near_link.NearLinkTest
        fixture.setUpClass()
        self.addCleanup(fixture.doClassCleanups)
        self.link = fixture()
        root = self.link.root
        token = root / 'test-token'
        token.write_text(uuid4().hex)
        token.chmod(0o600)
        target = dict(node_id='laptop', port=0, database=str(root / 'target.sqlite'),
                      peers=[dict(role='agent_peer', node='phone', capabilities=['device.query'],
                                  token_file=str(token))])
        ready = Queue()
        thread = Thread(target=serve, args=(target, lambda srv, *_: ready.put(srv)), daemon=True)
        thread.start()
        server = ready.get(timeout=5)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        endpoint = self.link._private_json('control', dict(token_file=str(token),
                                           control_url='http://127.0.0.1:' + str(server.server_port)))
        self.bridge = self.link._private_json('sources', {'phone': endpoint})
        self.near = dict(config=str(root / 'phone.json'), address='127.0.0.1')
        routes = {'laptop': dict(generation=1, paths={
            'local': dict(kind='wifi', near=self.near),
            'tunnel': dict(kind='usb', control=endpoint)})}
        self.config = dict(node_id='phone', peers=[], database=str(root / 'local.sqlite'),
                           rescue=dict(mesh_id='near-link-fixture', owner_binding='owner'),
                           rescue_routes=routes)
        self.now = 1000
        self.restart()
        self.command('invite', dict(INVITE, node_id='laptop'))
        binding = dict(mesh_id='near-link-fixture', authority_id='phone', node_id='laptop')
        self.api.rescue.register(publication(**binding), decision(**binding))
        self.command('grant', dict(node_id='laptop', version=2, request_id='grant',
                                   capability_id='device.query', action='disk', expires_at=1090))
        sampler = patch('assistant_mesh.device_query.disk_usage', return_value={'available_bytes': 42})
        self.disk = sampler.start()
        self.addCleanup(sampler.stop)

    def restart(self):
        self.api = API(self.config)
        self.api.store.clock = lambda: self.now

    def command(self, action, args, peer=OWNER):
        return self.api.dispatch('POST', '/v1/mesh/rescue', dict(action=action, arguments=args), peer)

    def listener(self, address='127.0.0.1'):
        return self.link._listener(address, '--device-query-peers', self.bridge)

    def probe_both(self, port):
        self.near['port'] = port
        self.command('probe', MEMBER)
        status = self.command('probe', MEMBER)
        self.assertEqual([p['state'] for p in status['paths']], ['verified', 'verified'])
        for private in ('127.0.0.1', str(self.link.root), 'binding', self.link.pins['laptop']):
            self.assertNotIn(private, json.dumps(status))
        self.disk.assert_not_called()

    def test_address_change_requires_new_probe_and_independent_operation_before_release(self):
        # Some non-Linux hosts have only a single loopback IP. The ephemeral
        # port still changes on those hosts because both listeners stay live.
        address = '127.0.0.2'
        with socket.socket() as candidate:
            try:
                candidate.bind((address, 0))
            except OSError:
                address = '127.0.0.1'
        with self.listener() as (_, old), self.listener(address) as (_, new):
            self.probe_both(old)
            query = dict(MEMBER, query='disk', path_id='local', operation_id=uuid4().hex)
            sent = self.command('query', query)
            self.assertEqual(sent['result']['sample']['value'], {'available_bytes': 42})
            release = dict(MEMBER, path_id='tunnel', replacement='local', operation_id=query['operation_id'])
            self.near.update(address=address, port=new)
            self.restart()
            local, tunnel = self.command('paths', MEMBER)['paths']
            self.assertFalse(local['authenticated'])
            self.assertFalse(local['receipts'])
            self.assertTrue(tunnel['authenticated'])
            with self.assertRaises(PermissionError):
                self.command('query', dict(query, operation_id=uuid4().hex))
            self.assertEqual(self.api.rescue.inspect('laptop')['in_flight'], [])
            self.assertEqual(self.command('probe', MEMBER)['paths'][0]['state'], 'verified')
            with self.assertRaisesRegex(Conflict, 'replacement_not_verified'):
                self.command('release', release)
            self.assertEqual(self.command('query', query), sent)
            self.disk.assert_called_once()
            again = self.command('query', dict(query, operation_id=uuid4().hex))
            released = self.command('release', dict(release, operation_id=again['operation_id']))
            self.assertEqual((released['state'], released['released_to']), ('released', 'local'))
            self.assertEqual(self.disk.call_count, 2)
            # Same address and alias but a different expected peer must not
            # borrow the previous mTLS result or the retired tunnel.
            self.link._config('phone', 'phone', {'laptop': self.link.pins['unregistered']})
            self.assertEqual(self.command('query', dict(MEMBER, query='disk',
                             operation_id=uuid4().hex))['state'], 'not_submitted')
            local, tunnel = self.command('probe', MEMBER)['paths']
            self.assertEqual((local['state'], tunnel['state']), ('unreachable', 'released'))
            self.assertEqual(self.disk.call_count, 2)

    def test_lost_response_recovers_over_pinned_near_without_resubmission(self):
        with self.listener() as (_, port):
            self.probe_both(port)
            query = dict(MEMBER, query='disk', operation_id=uuid4().hex)

            def drop(request, link, *args, **kwargs):
                self.assertEqual(link, 'control')
                self.assertEqual(transmit_query(request, link, *args, **kwargs)['state'], 'finished')
                raise TimeoutError()

            with patch('assistant_mesh.rescue_operations.transmit_query', side_effect=drop):
                self.assertEqual(self.command('query', dict(query, path_id='tunnel'))['state'], 'unknown')
            self.restart()
            with patch('assistant_mesh.rescue_operations.transmit_query', wraps=transmit_query) as send:
                self.assertEqual(self.command('query', query)['state'], 'unknown')
                send.assert_not_called()
                receipt = self.command('query', dict(query, status_only=True))
                send.assert_called_once()
                self.assertEqual(send.call_args.args[1], 'near')
                self.assertTrue(send.call_args.args[0]['status_only'])
            self.assertEqual((receipt['path_id'], receipt['state']), ('tunnel', 'finished'))
            self.assertFalse(self.command('paths', MEMBER)['paths'][0]['receipts'])
            self.disk.assert_called_once()
            self.command('revoke', dict(node_id='laptop', request_id='end', version=3))
            self.assertEqual(self.command('operation', dict(node_id='laptop',
                             operation_id=query['operation_id'])), receipt)
            with patch('assistant_mesh.rescue_operations.transmit_query') as send:
                with self.assertRaises(PermissionError):
                    self.command('reconnect', {}, RETURN)
                with self.assertRaises(PermissionError):
                    self.command('query', dict(query, status_only=True))
                send.assert_not_called()

    def test_passive_after_two_hours_requires_pinned_return_and_never_restores_expired_grant(self):
        with self.listener() as (_, port):
            self.probe_both(port)
            self.now = 1000 + 30 + 7200
            self.restart()
            self.near['config'] = str(self.link._config('foreign', 'phone',
                                      {'laptop': self.link.pins['laptop']}, mesh_id='other'))
            with patch('assistant_mesh.near_link.exchange') as exchange:
                self.assertEqual(self.command('probe', MEMBER)['mode'], 'passive')
                self.assertEqual(self.command('reconnect', {}, RETURN)['state'], 'unconfirmed')
                self.assertEqual(self.command('paths', MEMBER)['probe_until'], self.now)
                exchange.assert_not_called()
            self.near['config'] = str(self.link.root / 'phone.json')
            self.assertEqual(self.command('probe', MEMBER)['mode'], 'passive')
            self.assertEqual(self.command('reconnect', {}, RETURN)['state'], 'verified')
            self.assertEqual(self.command('paths', MEMBER)['mode'], 'connected')
            with self.assertRaisesRegex(PermissionError, 'not_granted'):
                self.command('query', dict(MEMBER, query='disk', operation_id=uuid4().hex))
            self.disk.assert_not_called()
            self.command('leave', dict(node_id='laptop', request_id='exit', version=3))
            with self.assertRaises(PermissionError):
                self.command('reconnect', {}, RETURN)
