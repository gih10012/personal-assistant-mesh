import assert from 'node:assert/strict';
import test from 'node:test';
import { createHash } from 'node:crypto';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { decode64, entry, message, OAUTH_TRANSFER, OWNER_TRANSFER, REPLICA_RESERVE, REPLICA_SETTLE } from './codec.mjs';
import { VoterDriver, flusher } from './driver.mjs';
import { authenticatedForward, handle } from './http.mjs';
import { loadNodeVoter, loadSnapshotCandidate, pins } from './loader-node.mjs';
import { validAck } from './protocol.mjs';
import { FileStore, sqliteStore } from './storage-node.mjs';

// Independent producer for the public canonical JSON checkpoint contract.
function checkpointDigest(value) {
  const keys = new Set();
  JSON.stringify(value, (key, child) => { keys.add(key); return child; });
  return createHash('sha256').update(JSON.stringify(value, [...keys].sort())).digest('hex');
}
const group = 'owner-smoke', scope = 'business-fixture';
const digit = n => n.toString(16).repeat(64);
function transfer(operation_id, previous, source, next_owner) {
  const checkpoint = { authority: 'business', incarnation: 'original-database', generation: 2,
    manifest_sha256: digit(1), sealed_journal_head: 510, typed_rows_sha256: digit(2),
    external_dependencies_manifest_sha256: digit(3), worker_claim_protocol: 'amita-worker-claim/1',
    source_holder: source, source_seal_sha256: digit(4),
    holder_receipts: [source, next_owner].sort().map((holder, i) => ({ holder, sha256: digit(5 + i) })),
    retained_effects_sha256: digit(7) };
  return { format: OWNER_TRANSFER, operation_id, group, scope, role: 'replica_writer', previous,
    next_owner, next_epoch: previous.epoch + 1, checkpoint, checkpoint_sha256: checkpointDigest(checkpoint) };
}

function oauthTransfer(operation_id, previous, source, target) {
  const checkpoint = { binding_sha256: digit(1), bundle_sha256: digit(2), tree_sha256: digit(3),
    source_retirement_sha256: digit(4), target_state_sha256: digit(7), source_holder: source,
    holder_receipts: [source, target].sort().map((holder, i) => ({ holder, sha256: digit(5 + i) })) };
  return { format: OAUTH_TRANSFER, operation_id, group, scope, role: 'oauth_writer', previous,
    next_owner: target, next_epoch: previous.epoch + 1, checkpoint, checkpoint_sha256: checkpointDigest(checkpoint) };
}

test('controlled owner transfer survives interruption at durable apply', async t => {
  process.umask(0o077);
  const artifact = process.env.AMITA_RAFT_ARTIFACT ?? join(dirname(fileURLToPath(import.meta.url)), 'artifact');
  const snapshotArtifact = process.env.AMITA_RAFT_SNAPSHOT_ARTIFACT;
  const Voter = snapshotArtifact ? await loadSnapshotCandidate(snapshotArtifact) : await loadNodeVoter(artifact);
  const directory = mkdtempSync(join(tmpdir(), 'amita-owner-'));
  const members = [1, 2], drivers = new Map(), flushers = new Map();
  const operatorKey = digit(10), ownerKey = digit(11);
  let now = 1800000000000, interrupt = null, interrupted = null;
  let failSnapshotSave = null, captureSnapshot = false, snapshotPacket;
  async function open(id) {
    const peers = [1, 2, 3].filter(other => other !== id);
    const config = { group, scope, member: id, operator_key: operatorKey, owner_command_key: ownerKey,
      links: Object.fromEntries(peers.map(peer => [peer, [id, peer].sort().join('').padEnd(64, '0')])),
      peers: Object.fromEntries(peers.map(peer => [peer, `https://peer-${peer}.invalid/raft/peer`])),
      tick_ms: 5000, start_enabled: true };
    const path = join(directory, String(id));
    const store = id === 1 ? new FileStore(path) : await sqliteStore(path);
    const save = store.save.bind(store);
    store.save = async image => {
      if (id === 2 && interrupt && image.receipts[interrupt]) {
        interrupted = interrupt; interrupt = null;
        throw new Error('interrupted-before-durable-apply');
      }
      if (id === 3 && image.stable.snapshot.length && failSnapshotSave ===
        (image.pending ? 'install' : 'finish')) {
        failSnapshotSave = null;
        throw new Error('snapshot-fsync-interruption');
      }
      await save(image);
    };
    const driver = new VoterDriver({ Voter, config, store, clock: () => now,
      allowCompaction: Boolean(snapshotArtifact) && id !== 3 });
    drivers.set(id, driver);
    await driver.start();
    flushers.set(id, flusher(driver, row => {
      const remote = drivers.get(row.to);
      if (!remote || remote.dead) throw new Error('peer offline');
      if (captureSnapshot && row.to === 3 && message(decode64(row.wire)).snapshot) {
        snapshotPacket ??= row;
        throw new Error('pause before snapshot delivery');
      }
      return remote.receive(row);
    }));
  }
  t.after(async () => {
    for (const driver of drivers.values()) await driver.close();
    rmSync(directory, { recursive: true, force: true });
  });
  async function pump() {
    for (let i = 0; i < 100; i++) {
      let count = 0;
      for (const id of members) if (!drivers.get(id).dead) count += await flushers.get(id)();
      if (!count) return;
    }
    assert.fail('peer delivery did not quiesce');
  }
  async function manage(member, action, fields = {}, key = ownerKey) {
    const driver = drivers.get(member);
    const request = new Request('https://fixture.invalid/raft/manage', { method: 'POST',
      headers: { authorization: 'Bearer ' + key, 'content-type': 'application/json' },
      body: JSON.stringify({ group, scope, member, action, ...fields }) });
    return handle(driver, await authenticatedForward(driver.config, request, () => now));
  }
  for (const id of members) await open(id);
  for (let i = 0; i < 50 && drivers.get(1).status().leader_hint !== 1; i++) {
    now += 5000; await drivers.get(1).tick(); await pump();
  }
  assert.equal(drivers.get(1).status().leader_hint, 1);
  if (snapshotArtifact) { await open(3); members.push(3); await pump(); }
  const legacy = { format: 'amita-quorum-digest/1', operation_id: 'opaque', digest: digit(8) };
  await manage(1, 'propose', { proposal: legacy }, operatorKey); await pump();
  assert.equal((await manage(2, 'receipt', { operation_id: 'opaque' })).receipt.digest, legacy.digest);
  assert.equal((await manage(2, 'owner')).current, null);
  if (snapshotArtifact) {
    assert.equal((await manage(3, 'receipt', { operation_id: legacy.operation_id })).receipt.digest, legacy.digest);
    const compatible = await manage(3, 'status');
    assert.equal(compatible.snapshot_capable, true);
    assert.equal(compatible.compaction_enabled, false);
    await assert.rejects(manage(3, 'compact', {}, operatorKey), /snapshot_compaction_not_enabled/);
    await drivers.get(3).close(); members.pop();
  }

  const genesis = { owner: null, epoch: 0, head: { index: 0, sha256: digit(0) } };
  const seed = transfer('first-controlled-transfer', genesis, 'vps', 'laptop');
  await assert.rejects(manage(1, 'propose', { proposal: seed }, operatorKey), /owner_command_key_required/);
  await assert.rejects(manage(1, 'propose', { proposal: { ...seed, scope: 'foreign' } }), /owner_group_scope_binding/);
  await assert.rejects(manage(1, 'propose', { proposal: { ...seed, checkpoint_sha256: digit(9) } }), /sealed_checkpoint_digest/);
  await manage(1, 'propose', { proposal: seed }); await pump();
  const seedReceipt = (await manage(2, 'receipt', { operation_id: seed.operation_id })).receipt;
  assert.equal(seedReceipt.status, 'applied');
  const reserve = { format: REPLICA_RESERVE, operation_id: 'mutation-original', group, scope,
    role: 'replica_writer', grant: seedReceipt.grant, mutation_sha256: digit(8) };
  const settle = { ...reserve, format: REPLICA_SETTLE, operation_id: 'mutation-original-settlement',
    reservation_operation_id: reserve.operation_id, outcome: 'committed', evidence_sha256: digit(9) };
  async function commit(proposal) {
    await manage(1, 'propose', { proposal });
    await pump();
    const primary = await manage(1, 'receipt', { operation_id: proposal.operation_id });
    const replica = await manage(2, 'receipt', { operation_id: proposal.operation_id });
    assert.equal(primary.status, 'recorded');
    assert.deepEqual(replica.receipt, primary.receipt);
    return primary.receipt;
  }
  await assert.rejects(manage(1, 'propose', { proposal: reserve }, operatorKey), /owner_command_key_required/);
  await assert.rejects(manage(1, 'propose', { proposal: settle }, operatorKey), /owner_command_key_required/);
  await assert.rejects(manage(1, 'propose', { proposal: { ...reserve, grant: genesis } }), /writer_mutation_fields/);
  await assert.rejects(manage(1, 'propose', { proposal: { ...reserve, role: 'oauth_writer' } }), /writer_mutation_fields/);
  await assert.rejects(manage(1, 'propose', { proposal: { ...reserve, scope: 'other' } }), /owner_group_scope_binding/);
  await assert.rejects(manage(1, 'propose', { proposal: { ...reserve, operation_id: legacy.operation_id } }),
    /original_operation_digest_conflict/);
  const reservation = await commit(reserve);
  assert.equal(reservation.status, 'applied');
  assert.deepEqual(await manage(1, 'propose', { proposal: reserve }), reservation);
  await assert.rejects(manage(2, 'propose', { proposal: { ...reserve, mutation_sha256: digit(9) } }),
    /original_operation_digest_conflict/);
  const staleGrant = { ...reserve.grant, head: { ...reserve.grant.head, sha256: digit(3) } };
  assert.equal((await commit({ ...reserve, operation_id: 'wrong-head', grant: staleGrant })).reason, 'owner_predecessor_conflict');
  assert.equal((await commit({ ...reserve, operation_id: 'different-operation' })).reason, 'writer_reservation_open');
  assert.equal((await commit(transfer('transfer-while-open', seedReceipt.grant, 'laptop', 'vps'))).reason,
    'writer_reservation_open');
  const oauth = oauthTransfer('first-oauth-handoff', genesis, 'vps', 'gateway');
  await assert.rejects(manage(1, 'propose', { proposal: oauth }, operatorKey), /owner_command_key_required/);
  await assert.rejects(manage(1, 'propose', { proposal: { ...oauth, role: 'replica_writer' } }), /owner_transfer_fields/);
  await manage(1, 'propose', { proposal: oauth }); await pump();
  const oauthReceipt = (await manage(2, 'receipt', { operation_id: oauth.operation_id })).receipt;
  assert.equal(oauthReceipt.format, 'amita-oauth-writer-receipt/1');
  assert.equal(oauthReceipt.grant.epoch, 1);
  assert.equal((await manage(2, 'owner', { role: 'oauth_writer' })).current.owner, 'gateway');
  assert.deepEqual((await manage(2, 'owner')).current.head, seedReceipt.grant.head);
  await assert.rejects(manage(1, 'propose', { proposal: { ...seed, operation_id: oauth.operation_id } }),
    /original_operation_digest_conflict/);
  const wrongRoleHead = oauthTransfer('other-role-predecessor', seedReceipt.grant, seed.next_owner, 'other');
  await manage(1, 'propose', { proposal: wrongRoleHead }); await pump();
  assert.equal((await manage(2, 'receipt', { operation_id: wrongRoleHead.operation_id })).receipt.reason,
    'owner_predecessor_conflict');

  if (snapshotArtifact) {
    // Check the old digest and both independent grants while the reservation is open.
    const source = drivers.get(2), original = source.status();
    await assert.rejects(manage(2, 'compact', {}, ownerKey), /existing_operator_binding_required/);
    const compacted = await manage(2, 'compact', {}, operatorKey);
    assert.equal(compacted.applied, original.applied);
    const image = await source.store.read();
    assert.ok(image.stable.entries.every(wire => entry(wire).index > original.applied));
    assert.deepEqual(source.status().receipts, original.receipts);
    const damaged = structuredClone(image);
    delete damaged.receipts[legacy.operation_id];
    const broken = new VoterDriver({ Voter, config: source.config, store: { read: async () => damaged } });
    await assert.rejects(broken.start(), /original_applied_owner_state_required/);

    // An actual lagging voter resumes its ordered queue. Pause the exact MsgSnapshot
    // produced by the leader so both interrupted saves can use its original packet.
    await manage(1, 'compact', {}, operatorKey);
    captureSnapshot = true;
    await open(3); members.push(3);
    for (let i = 0; i < 16 && !snapshotPacket; i++) {
      now += 5000; await drivers.get(1).tick(); await pump();
    }
    assert.ok(snapshotPacket, 'leader must send the stored checkpoint to the lagging voter');
    const packet = snapshotPacket, leader = drivers.get(packet.from);
    const snap = [...message(decode64(packet.wire)).snapshot];
    assert.deepEqual(snap, image.stable.snapshot);
    const prior = await drivers.get(3).store.read();
    for (const boundary of ['install', 'finish']) {
      failSnapshotSave = boundary;
      await assert.rejects(drivers.get(3).receive(packet), /snapshot-fsync-interruption/);
      const stopped = await drivers.get(3).store.read();
      if (boundary === 'install') assert.deepEqual(stopped, prior);
      else {
        assert.deepEqual(stopped.stable.snapshot, snap);
        assert.equal(stopped.pending.sequence, packet.sequence);
        assert.deepEqual(stopped.receipts, original.receipts);
        assert.deepEqual(stopped.received[packet.from], prior.received[packet.from]);
      }
      await drivers.get(3).close();
      await open(3);
    }
    const target = drivers.get(3), restored = target.status();
    assert.deepEqual(restored.receipts, original.receipts);
    assert.deepEqual(restored.replica_writer, original.replica_writer);
    assert.deepEqual(restored.oauth_writer, original.oauth_writer);
    assert.equal(restored.replica_writer_reservation, reserve.operation_id);
    assert.equal(restored.applied, original.applied);
    assert.ok(await validAck(leader.config, packet, await target.receive(packet)));
    assert.equal((await target.store.read()).received[packet.from].at(-1).sequence, packet.sequence);
    assert.ok((await target.outbound()).some(row => message(decode64(row.wire)).type === 4));
    captureSnapshot = false; await pump();
    assert.ok(!(await leader.outbound()).some(row => row.to === 3 && row.sequence === packet.sequence));
    await target.close(); drivers.delete(3); members.pop();
  }

  // Restart and a period without a settlement response leave the same open
  // reservation on disk, while the independent OAuth transfer has applied.
  await drivers.get(2).close();
  now += 600000;
  await open(2);
  assert.equal((await manage(2, 'status')).replica_writer_reservation, reserve.operation_id);
  const missingOpen = await drivers.get(2).store.read();
  delete missingOpen.replica_writer_reservation;
  const incompleteDriver = new VoterDriver({ Voter, config: drivers.get(2).config, store: { read: async () => missingOpen } });
  await assert.rejects(incompleteDriver.start(), /original_applied_owner_state_required/);
  assert.equal((await manage(2, 'receipt', { operation_id: settle.operation_id })).status, 'unknown_here');
  await assert.rejects(manage(1, 'propose', { proposal: { ...settle, outcome: 'unknown' } }), /writer_settlement_evidence/);
  await assert.rejects(manage(1, 'propose', { proposal: { ...settle, evidence_sha256: null } }), /writer_settlement_evidence/);
  assert.equal((await commit({ ...settle, operation_id: 'wrong-operation', reservation_operation_id: 'other' })).reason,
    'writer_reservation_mismatch');
  assert.equal((await commit({ ...settle, operation_id: 'wrong-digest', mutation_sha256: digit(4) })).reason,
    'writer_reservation_mismatch');
  assert.equal((await commit({ ...settle, operation_id: 'wrong-grant', grant: staleGrant })).reason,
    'owner_predecessor_conflict');
  assert.equal((await manage(1, 'status')).replica_writer_reservation, reserve.operation_id);
  interrupt = settle.operation_id;
  await manage(1, 'propose', { proposal: settle });
  await pump();
  assert.equal(interrupted, settle.operation_id);
  assert.equal((await manage(2, 'status')).replica_writer_reservation, reserve.operation_id);
  assert.equal((await manage(2, 'receipt', { operation_id: settle.operation_id })).status, 'unknown_here');
  await drivers.get(2).close();
  await open(2);
  await pump();
  const settled = (await manage(2, 'receipt', { operation_id: settle.operation_id })).receipt;
  assert.deepEqual(settled, (await manage(1, 'receipt', { operation_id: settle.operation_id })).receipt);
  assert.equal(settled.status, 'applied');
  assert.equal(settled.evidence_sha256, settle.evidence_sha256);
  assert.deepEqual(await manage(2, 'propose', { proposal: settle }), settled);
  assert.deepEqual(await manage(1, 'propose', { proposal: reserve }), reservation);
  assert.equal((await manage(1, 'status')).replica_writer_reservation, null);
  const later = { ...reserve, operation_id: 'later-mutation' };
  await commit(later);
  assert.deepEqual(await manage(1, 'propose', { proposal: settle }), settled);
  assert.equal((await manage(1, 'status')).replica_writer_reservation, later.operation_id);
  const notExecuted = await commit({ ...settle, operation_id: 'later-settlement', reservation_operation_id: later.operation_id,
    outcome: 'not_executed', evidence_sha256: digit(3) });
  assert.equal(notExecuted.status, 'applied');
  assert.equal(notExecuted.outcome, 'not_executed');
  const winner = transfer('transfer-winner', seedReceipt.grant, 'laptop', 'vps');
  const conflict = transfer('transfer-conflict', seedReceipt.grant, 'laptop', 'alternate');
  interrupt = winner.operation_id;
  for (const proposal of [winner, conflict, winner]) {
    assert.equal((await manage(1, 'propose', { proposal })).status, 'submitted_not_commit_receipt');
  }
  await pump();
  assert.equal(interrupted, winner.operation_id);
  assert.equal(drivers.get(2).status().core_closed, true);
  assert.deepEqual((await manage(2, 'owner')).current.head, seedReceipt.grant.head);
  assert.equal((await manage(2, 'receipt', { operation_id: winner.operation_id })).status, 'unknown_here');
  await drivers.get(2).close();
  await open(2);
  await pump();
  const committed = (await manage(1, 'receipt', { operation_id: winner.operation_id })).receipt;
  assert.equal(committed.status, 'applied');
  assert.equal(committed.grant.epoch, 2);
  for (const id of members) {
    const status = await manage(id, 'status');
    assert.equal(status.business_fencing, false);
    assert.equal(status.ha_qualified, false);
    assert.equal(status.owner_read_consistency, 'local_durable_applied');
    assert.equal(status.replica_writer.owner, winner.next_owner);
    assert.deepEqual(status.replica_writer.checkpoint, winner.checkpoint);
    assert.deepEqual(status.replica_writer.head, committed.grant.head);
    assert.deepEqual(status.oauth_writer.head, oauthReceipt.grant.head);
    assert.deepEqual(status.receipts[seed.operation_id], seedReceipt);
    assert.deepEqual(status.receipts[winner.operation_id], committed);
    const rejected = status.receipts[conflict.operation_id];
    assert.equal(rejected.status, 'rejected');
    assert.equal(rejected.reason, 'owner_predecessor_conflict');
    assert.deepEqual(await manage(id, 'propose', { proposal: conflict }), rejected);
    assert.deepEqual(await manage(id, 'propose', { proposal: winner }), committed);
    await assert.rejects(manage(id, 'propose', { proposal: { ...conflict, operation_id: winner.operation_id } }),
      /original_operation_digest_conflict/);
  }
  await drivers.get(2).close();
  await open(2);
  assert.deepEqual((await manage(2, 'receipt', { operation_id: winner.operation_id })).receipt, committed);
  assert.deepEqual((await manage(2, 'receipt', { operation_id: oauth.operation_id })).receipt, oauthReceipt);
  const local = drivers.get(2);
  const incomplete = await local.store.read();
  delete incomplete.oauth_writer;
  await local.store.save(incomplete);
  await local.close();
  await assert.rejects(open(2), /original_applied_owner_state_required/);
  if (snapshotArtifact) t.diagnostic('Pinned f6587b3 snapshot WASM: leader-emitted catch-up, both interrupted syncs, original-packet ACK and suffix restart passed');
  else t.diagnostic('WASM sha256 ' + pins.files['wasm/amita_raft_portability_bg.wasm']);
});
