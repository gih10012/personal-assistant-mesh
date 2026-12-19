import assert from 'node:assert/strict';
import { test } from 'node:test';
import { pollExchanges } from './driver.mjs';
import { validateConfig } from './protocol.mjs';

const config = {
  group: 'test', scope: 'test', member: 1, operator_key: null, start_enabled: false, tick_ms: 5000,
  links: { 2: 'a'.repeat(64), 3: 'b'.repeat(64) },
  peers: { 2: 'https://tokyo.invalid/raft/exchange', 3: 'https://edge.invalid/raft/exchange' },
  exchange_poll_batch: { 2: 4 },
};

test('validates the private batch map against the polling routes', () => {
  for (const count of [2, 8]) {
    const batch = { 2: count };
    assert.deepEqual(validateConfig({ ...config, exchange_poll_batch: batch }).exchange_poll_batch, batch);
  }
  for (const batch of [null, [], 4, { 1: 4 }, { 4: 4 }, { 2: 1 }, { 2: 9 }, { 2: 2.5 }, { 2: '4' }]) {
    assert.throws(() => validateConfig({ ...config, exchange_poll_batch: batch }), /bounded_exchange_poll_batch/);
  }
  for (const route of ['https://tokyo.invalid/raft/peer', 'accept_exchange']) {
    assert.throws(() => validateConfig({ ...config, peers: { ...config.peers, 2: route } }), /bounded_exchange_poll_batch/);
  }
});

test('exchanges a bounded FIFO batch, stops on idle, and polls the other link once', async () => {
  const received = { 2: 0, 3: 0 };
  const requests = { 2: [], 3: [] };
  const driver = {
    config: validateConfig(config),
    prepareExchange: async to => ({ to, ack: received[to] }),
    async finishExchange({ to, ack }, { packet }) {
      assert.equal(ack, received[to]);
      if (to === 2 && ack === 1) assert.equal(requests[3].length, 1, 'independent peer starts during the batch');
      if (packet !== null) received[to] = packet.sequence;
    },
  };
  const send = async ({ to, ack }) => {
    requests[to].push(ack);
    const available = to === 2 ? 5 : 3;
    return { packet: ack < available ? { sequence: ack + 1 } : null, ack: null };
  };
  await pollExchanges(driver, send);
  assert.deepEqual(received, { 2: 4, 3: 1 });
  assert.deepEqual(requests, { 2: [0, 1, 2, 3], 3: [0] });
  await pollExchanges(driver, send);
  assert.deepEqual(received, { 2: 5, 3: 2 });
  assert.deepEqual(requests, { 2: [0, 1, 2, 3, 4, 5], 3: [0, 1] });

  const lost = [];
  for (let tick = 0; tick < 2; tick++) {
    await pollExchanges(driver, async request => {
      if (request.to === 3) return send(request);
      lost.push(request);
      throw new Error('lost response');
    });
  }
  assert.deepEqual(lost, [{ to: 2, ack: 5 }, { to: 2, ack: 5 }]);
  assert.deepEqual(requests[3], [0, 1, 2, 3]);
});
