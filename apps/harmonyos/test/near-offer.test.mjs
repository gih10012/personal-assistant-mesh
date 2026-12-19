import assert from 'node:assert/strict';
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
