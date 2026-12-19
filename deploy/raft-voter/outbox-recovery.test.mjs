import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { fields, proposeWire } from './codec.mjs';
import { acknowledgement, envelope } from './protocol.mjs';
import { recoverOutbox } from './outbox-recovery.mjs';

test('outbox recovery persists proof before releasing the original hold', async t => {
  const dir = mkdtempSync(join(tmpdir(), 'amita-outbox-recovery-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const receiptPath = join(dir, 'ack-receipt.json');
  const config = { group: 'candidate', scope: 'owner', member: 1, operator_key: null,
    tick_ms: 5000, start_enabled: false, links: { 2: 'a'.repeat(64), 3: 'b'.repeat(64) },
    peers: { 2: 'https://holder.invalid/raft/exchange', 3: 'https://edge.invalid/raft/exchange' } };
  const peer = { ...config, member: 2, links: { 1: config.links[2] } };
  const heartbeat = [8, 8, 16, 2, 24, 1, 32, 5];
  const outgoing = await Promise.all(Array.from({ length: 257 }, (_, index) =>
    envelope(config, index + 101, heartbeat)));
  const proposal = { format: 'amita-quorum-digest/1', operation_id: 'original', digest: 'c'.repeat(64) };
  const entry = fields(proposeWire(1, proposal)).find(field => field.number === 7).value;
  const original = { format: 'amita-raft-host-state/1', binding: {
      group: config.group, scope: config.scope, member: 1, voters: [1, 2, 3] },
    stable: { hard_state: [8, 5, 24, 1], entries: [[16, 5, 24, 1, ...entry]], snapshot: [], applied: 1 },
    receipts: { original: { index: 1, term: 5, digest: proposal.digest } },
    outbox: outgoing, next: { 1: 0, 2: 357, 3: 0 },
    received: { 1: [], 2: [{ sequence: 1, hash: 'd'.repeat(64) }], 3: [] },
    pending: { kind: 'tick' }, hold: 'durable_outbox_budget', enabled: true,
    quota: { day: '2026-12-05', rows: 70, events: 60 } };
  const incoming = await envelope(peer, 2, [8, 9, 16, 1, 24, 2, 32, 5]);
  let current = structuredClone(original);
  let failSaving = true;
  let sent = 0;
  let now = Date.parse('2026-12-05T23:59:00Z');
  const store = { read: async () => structuredClone(current), async save(state) {
    if (failSaving) throw new Error('interrupted before the durable save');
    current = structuredClone(state);
  } };
  const args = { store, config, peer: 2, receiptPath, clock: () => now };
  await assert.rejects(recoverOutbox({ ...args, send: async () => ({
    format: 'amita-raft-exchange-result/1', ack: null, packet: null }) }), /authenticated_original_ack_required/);
  assert.deepEqual(current, original);
  assert.equal(existsSync(receiptPath), false);

  const send = async request => {
    assert.deepEqual(request.packet, outgoing[sent++]);
    assert.equal(request.ack.sequence, 1);
    return { format: 'amita-raft-exchange-result/1', ack: await acknowledgement(peer, request.packet), packet: incoming };
  };
  await assert.rejects(recoverOutbox({ ...args, send }), /interrupted before the durable save/);
  assert.deepEqual(current, original);
  assert.equal(sent, 33);
  assert.equal(existsSync(receiptPath), true);
  failSaving = false;
  now += 120000;
  const offline = { ...args, send: () => assert.fail('original authenticated acknowledgements were already saved') };
  const recovered = await recoverOutbox(offline);
  assert.deepEqual(recovered, { recovered: true, member: 1, peer: 2, acknowledged: 33,
    remaining: 224, original_pending_retained: true, enabled: false });
  assert.deepEqual(current, { ...original, enabled: false, hold: null, outbox: outgoing.slice(33),
    quota: { day: '2026-12-05', rows: 71, events: 60 } });
  assert.deepEqual(await recoverOutbox(offline), recovered);
});
