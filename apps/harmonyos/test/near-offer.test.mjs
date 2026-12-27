import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import test from 'node:test';
import { decodeNearbyAddress } from '../entry/src/main/ets/near/NearOffer.ts';

const prefix = Buffer.from('182175dde1771812b9bcab4c0f65df4a992f', 'hex');
const offer = data => Buffer.concat([prefix, Buffer.from(data, 'hex')]);

test('decodes the AMITA Bluetooth endpoint hint and rejects invalid or conflicting offers', () => {
  const address = offer('01c0a8012a20fb');
  assert.deepEqual(decodeNearbyAddress(Buffer.concat([Buffer.from([2, 1, 6]), address, Buffer.from([0])])),
    { host: '192.168.1.42', port: 8443 });
  assert.equal(decodeNearbyAddress(Buffer.concat([address, address])), null);
  assert.equal(decodeNearbyAddress(address.subarray(0, -1)), null);
  assert.equal(decodeNearbyAddress(offer('02c0a8012a20fb')), null);
  assert.equal(decodeNearbyAddress(offer('010808080820fb')), null);
  assert.equal(decodeNearbyAddress(offer('01c0a8012a0000')), null);
  assert.equal(decodeNearbyAddress(Buffer.concat([address, offer('01c0a8012b20fb')])), null);
});

const source = name => readFileSync(new URL('../entry/src/main/ets/near/' + name + '.ets', import.meta.url), 'utf8');

test('a pinned peer must echo the original ping and the UI drops evidence on address, identity or foreground change', async () => {
  const requests = [];
  let response = {};
  let pin = 'a'.repeat(64);
  const socket = { Protocol: { TLSv13: 13 }, constructTLSSocketInstance() {
    const handlers = {};
    return { on(key, handler) { handlers[key] = handler; },
      async bind() {}, async close() {},
      async connect(options) {
        assert.equal(options.skipRemoteValidation, false);
        assert.equal(options.secureOptions.isBidirectionalAuthentication, true);
      },
      async getProtocol() { return 13; },
      async getRemoteCertificate() { return { encodingFormat: 0, data: Uint8Array.of(1) }; },
      async send(data) {
        const request = JSON.parse(Buffer.from(data).subarray(4));
        requests.push(request);
        const reply = Buffer.from(JSON.stringify({ protocol: request.protocol, mesh_id: request.mesh_id,
          source_node_id: request.target_node_id, target_node_id: request.source_node_id,
          request_id: request.request_id, status: 'pong', ...response }));
        const size = Buffer.alloc(4);
        size.writeUInt32BE(reply.length);
        for (const block of [size, reply]) { handlers.message({ message: Uint8Array.from(block).buffer }); }
      }
    };
  } };
  const transport = source('NearPeer').replace(/^import .*;$/gm, '').replace(/^export /gm, '');
  const util = { generateRandomUUID: () => 'synthetic-lookup',
    TextDecoder: class { decodeToString(bytes) { return new TextDecoder().decode(bytes); } },
    TextEncoder: class { encodeInto(text) { return Buffer.from(text); } } };
  const api = new Function('socket', 'util', 'digest', stripTypeScriptTypes(transport) +
    '\nreturn { NearPeerProbe, validateNearIdentity, parseNearEndpoint };')(socket, util, async () => pin);
  const file = source('NearbyPanel');
  const methods = file.slice(file.indexOf('  visibilityChanged('), file.indexOf('  private async checkDevices(')) +
    file.slice(file.indexOf('  private async ping('), file.indexOf('  private async discover('));
  const Panel = new Function(...Object.keys(api),
    stripTypeScriptTypes('class Panel {\n' + methods + '\n}') + '\nreturn Panel;')(...Object.values(api));
  const pem = kind => '-----BEGIN ' + kind + '-----\nsynthetic\n-----END ' + kind + '-----';
  const identity = { mesh_id: 'mesh', node_id: 'phone', peer_id: 'tablet', peer_pin: pin,
    certificate: pem('CERTIFICATE'), ca_certificate: pem('CERTIFICATE'), private_key: pem('PRIVATE KEY') };
  const panel = Object.assign(new Panel(), { foreground: true, nodeId: 'phone', meshId: 'mesh', peer: 'tablet',
    endpoint: '192.168.1.42:8443', generation: 1, identity, probe: new api.NearPeerProbe() });
  await panel.ping();
  assert.match(panel.status, /仅确认本次近缘可达/);
  assert.deepEqual(requests, [{ protocol: 'amita-near/1', mesh_id: 'mesh', source_node_id: 'phone',
    target_node_id: 'tablet', request_id: 'syntheticlookup', kind: 'ping' }]);
  panel.selectEndpoint('192.168.1.43:8443');
  assert.equal(panel.status, '');
  response = { request_id: 'other' };
  await panel.ping();
  assert.equal(panel.status, '近缘连接未确认');
  pin = 'b'.repeat(64);
  await panel.ping();
  assert.equal(requests.length, 2);
  panel.bindingChanged();
  assert.equal(panel.identity, null);
  assert.equal(panel.endpoint, '');
  panel.identity = identity;
  panel.endpoint = '192.168.1.42:8443';
  const late = panel.ping();
  panel.foreground = false;
  panel.visibilityChanged();
  await late;
  assert.equal(panel.status, '');
  assert.equal(panel.identity, null);
  assert.equal(requests.length, 2);
});
