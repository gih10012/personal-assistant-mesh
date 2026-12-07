import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtemp, readdir, readFile, rm } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import test from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { decode64, message, OAUTH_TRANSFER, OWNER_TRANSFER, REPLICA_RESERVE } from './codec.mjs';
import { VoterDriver, flusher } from './driver.mjs';
import { contentHash } from './owner-fsm.mjs';
import { exchangeRequest } from './protocol.mjs';

const group = 'workerd-snapshot-fixture', scope = 'control';
const origin = 'https://snapshot-voter.invalid';
const hex = digit => digit.repeat(64);
const operator = hex('a');
const pair = (one, other) => [one, other].sort().join('').repeat(32);
const genesis = { owner: null, epoch: 0, head: { index: 0, sha256: hex('0') } };

async function fixtureTransfer(format, role, previous, source, target, operation_id) {
  const checkpoint = { source_holder: source,
    holder_receipts: [source, target].sort().map((holder, index) => ({ holder, sha256: hex(index ? '7' : '1') })) };
  if (role === 'replica_writer') {
    Object.assign(checkpoint, { authority: 'fixture', incarnation: 'isolated', generation: 1,
      manifest_sha256: hex('2'), sealed_journal_head: 1, typed_rows_sha256: hex('3'),
      external_dependencies_manifest_sha256: hex('4'), worker_claim_protocol: 'amita-worker-claim/1',
      source_seal_sha256: hex('5'), retained_effects_sha256: hex('6') });
  } else {
    Object.assign(checkpoint, { binding_sha256: hex('2'), bundle_sha256: hex('3'), tree_sha256: hex('4'),
      source_retirement_sha256: hex('5'), target_state_sha256: hex('6') });
  }
  return { format, operation_id, group, scope, role, previous, next_owner: target,
    next_epoch: previous.epoch + 1, checkpoint, checkpoint_sha256: await contentHash(checkpoint) };
}

function ownerState(status) {
  const { applied, replica_writer, oauth_writer, replica_writer_reservation, receipts } = status;
  return { applied, replica_writer, oauth_writer, replica_writer_reservation, receipts };
}

test('Workerd SQLite restores a leader snapshot and its original owner state after restart', async t => {
  const artifact = process.env.AMITA_RAFT_SNAPSHOT_ARTIFACT;
  assert.ok(artifact, 'AMITA_RAFT_SNAPSHOT_ARTIFACT must identify the original snapshot build');
  const require = createRequire(import.meta.url);
  const { Miniflare } = require(process.env.AMITA_RAFT_MINIFLARE_MODULE ?? 'miniflare');
  const directory = await mkdtemp(join(tmpdir(), 'amita-workerd-snapshot-'));
  const candidate = join(directory, 'candidate'), persistence = join(directory, 'persistence');
  let worker;
  const holders = new Map();
  t.after(async () => {
    await worker?.dispose();
    for (const holder of holders.values()) await holder.close();
    await rm(directory, { recursive: true, force: true });
  });
  execFileSync(process.execPath, [
    fileURLToPath(new URL('./build-snapshot-cloudflare-candidate.mjs', import.meta.url)),
    '--artifact-root', artifact, '--destination', candidate,
  ]);
  const config = JSON.parse(await readFile(join(candidate, 'wrangler.snapshot-candidate.json'), 'utf8'));
  const manifest = JSON.parse(await readFile(join(candidate, 'CANDIDATE-MANIFEST.json'), 'utf8'));
  const modules = Object.fromEntries(await Promise.all(manifest.files.filter(({ path }) => /\.(m?js|wasm)$/.test(path))
    .map(async ({ path }) => [path, { type: path.endsWith('.wasm') ? 'wasm' : 'esm',
      contents: await readFile(join(candidate, path)) }])));
  const bindings = await import(pathToFileURL(join(candidate, 'artifact/wasm/amita_raft_portability.js')).href);
  bindings.initSync({ module: new WebAssembly.Module(modules[manifest.wasm_loaded_from].contents) });

  const edgeConfig = { group, scope, member: 3, operator_key: operator, tick_ms: 5000, start_enabled: false,
    links: { 1: pair(1, 3), 2: pair(2, 3) }, peers: { 1: 'accept_exchange', 2: 'accept_exchange' } };
  function startWorker(allowCompaction = false) {
    const [{ name, class_name }] = config.durable_objects.bindings;
    assert.ok(config.migrations.some(row => row.new_sqlite_classes.includes(class_name)));
    const variables = { ...config.vars, VOTER_CONFIG_JSON: JSON.stringify(edgeConfig) };
    if (allowCompaction) variables.VOTER_ALLOW_COMPACTION = '1';
    const env = Object.fromEntries(Object.entries(variables).map(([name, value]) => [name, { type: 'text', value }]));
    env[name] = { type: 'durable-object', worker: config.name, exportName: class_name };
    return new Miniflare({
      resourcePersistencePath: persistence, host: '127.0.0.1', port: 0, cf: false, enableDevRegistry: false,
      telemetry: { enabled: false },
      workers: [{
        config: { name: config.name, compatibilityDate: config.compatibility_date, env,
          manifest: { mainModule: config.main, modulesRoot: candidate, modules },
          exports: { [class_name]: { type: 'durable-object', storage: 'sqlite' } } },
        dev: { unsafeRegisterWorker: false, outboundService: { type: 'fetcher',
          handler: () => assert.fail('snapshot fixture unexpectedly attempted outbound network access') } },
      }],
    });
  }
  async function post(route, value, token) {
    const headers = { 'content-type': 'application/json' };
    if (token) headers.authorization = 'Bearer ' + token;
    const response = await worker.dispatchFetch(origin + route, {
      method: 'POST', headers, body: JSON.stringify(value),
    });
    const text = await response.text();
    assert.equal(response.status, 200, text);
    return JSON.parse(text);
  }
  const manage = (action, fields = {}) => post('/raft/manage', { group, scope, member: 3, action, ...fields }, operator);
  worker = startWorker();
  assert.equal((await manage('enable')).campaign_enabled, false);

  let now = Date.now();
  for (const member of [1, 2]) {
    const peer = 3 - member;
    const config = { group, scope, member, operator_key: operator, tick_ms: 5000, start_enabled: false,
      links: { [peer]: pair(member, peer), 3: pair(member, 3) },
      peers: { [peer]: `https://holder-${peer}.invalid/raft/peer`, 3: origin + '/raft/exchange' } };
    let image = null;
    const store = { read: async () => image, save: async value => { image = value; } };
    const holder = new VoterDriver({ Voter: bindings.Voter, store, config, clock: () => now, allowCompaction: true });
    holders.set(member, holder);
    await holder.start();
    await holder.enable(true);
  }
  const leader = holders.get(1);
  const idleBefore = (await manage('status')).quota;
  const idleExchanges = 32;
  for (let i = 0; i < idleExchanges; i++) {
    const holder = holders.get(1 + i % 2);
    const request = await exchangeRequest(holder.config, 3, null, null, Date.now());
    assert.deepEqual(await post('/raft/exchange', request), { format: 'amita-raft-exchange-result/1', ack: null, packet: null });
  }
  const idleAfter = await manage('status');
  assert.deepEqual(idleAfter.quota, idleBefore, 'signed empty exchanges must write zero SQLite rows or durable events');
  assert.equal(idleAfter.read_only_exchanges_since_start.events, idleExchanges);

  const flushers = [...holders.values()].map(holder => flusher(holder, row => holders.get(row.to).receive(row)));
  async function betweenHolders() {
    for (let round = 0; round < 32; round++) {
      const delivered = (await flushers[0]()) + (await flushers[1]());
      if (delivered === 0) return;
    }
    assert.fail('holder messages did not quiesce');
  }
  async function tick() {
    now += 5000;
    await leader.tick();
    await betweenHolders();
  }
  let transmittedSnapshot, exchangeWrites;
  async function exchange() {
    for (let round = 0; round < 64; round++) {
      // The holders advance a simulation clock for elections. Workerd verifies real request expiry.
      const { packet, ack } = await leader.prepareExchange(3);
      const request = await exchangeRequest(leader.config, 3, packet, ack, Date.now());
      const result = await post('/raft/exchange', request);
      await leader.finishExchange(request, result);
      if (packet && result.packet && !exchangeWrites) {
        const beforeReplay = await manage('status');
        assert.deepEqual(await post('/raft/exchange', request), result);
        const afterReplay = await manage('status');
        assert.deepEqual(afterReplay.quota, beforeReplay.quota, 'durable packet replay must write zero rows');

        const { ack: receivedAck } = await leader.prepareExchange(3);
        assert.equal(receivedAck.sequence, result.packet.sequence);
        const dequeue = await exchangeRequest(leader.config, 3, null, receivedAck, Date.now());
        const dequeued = await post('/raft/exchange', dequeue);
        const afterDequeue = await manage('status');
        assert.equal(afterDequeue.quota.rows - afterReplay.quota.rows, 1, 'live head must be durably retired');
        assert.equal(afterDequeue.queued_messages, afterReplay.queued_messages - 1);
        assert.deepEqual(await post('/raft/exchange', dequeue), dequeued);
        const afterRetiredAck = await manage('status');
        assert.deepEqual(afterRetiredAck.quota, afterDequeue.quota, 'retired ACK replay must write zero rows');
        assert.deepEqual(await post('/raft/exchange', request), { ...result, packet: null },
          'replaying the original signed cursor cannot return a later packet');
        exchangeWrites = { idle_exchanges: idleExchanges, idle_rows_written: idleAfter.quota.rows - idleBefore.rows,
          replayed_packet_rows_written: afterReplay.quota.rows - beforeReplay.quota.rows,
          live_dequeue_rows_written: afterDequeue.quota.rows - afterReplay.quota.rows,
          retired_ack_rows_written: afterRetiredAck.quota.rows - afterDequeue.quota.rows };
      }
      if (packet) {
        const checkpoint = message(decode64(packet.wire)).snapshot;
        if (checkpoint) transmittedSnapshot = Buffer.from(checkpoint);
      }
      if (!result.packet && !result.ack) return;
    }
    assert.fail('edge messages did not quiesce');
  }
  async function commit(proposal) {
    await leader.propose(proposal);
    await betweenHolders();
    const receipt = leader.status().receipts[proposal.operation_id];
    assert.ok(receipt, `holder did not commit ${proposal.operation_id}`);
    return receipt;
  }
  const digest = operation_id => ({ format: 'amita-quorum-digest/1', operation_id, digest: hex('9') });
  for (let i = 0; i < 32 && leader.status().leader_hint !== 1; i++) await tick();
  assert.equal(leader.status().leader_hint, 1);
  await commit(digest('original-opaque'));
  const primary = await commit(await fixtureTransfer(OWNER_TRANSFER, 'replica_writer', genesis, 'old', 'holder', 'replica'));
  assert.equal(primary.status, 'applied');
  const reservation = await commit({ format: REPLICA_RESERVE, operation_id: 'original-reserve', group, scope,
    role: 'replica_writer', grant: primary.grant, mutation_sha256: hex('8') });
  assert.equal(reservation.status, 'applied');
  const oauth = await commit(await fixtureTransfer(OAUTH_TRANSFER, 'oauth_writer', genesis, 'old', 'gateway', 'oauth'));
  assert.equal(oauth.status, 'applied');
  const rejected = await commit(await fixtureTransfer(OWNER_TRANSFER, 'replica_writer', primary.grant,
    'holder', 'next', 'rejected-transfer'));
  assert.equal(rejected.reason, 'writer_reservation_open');
  const original = ownerState(leader.status());
  await leader.compact();
  for (let i = 0; i < 16 && !transmittedSnapshot; i++) {
    await tick();
    await exchange();
  }
  assert.ok(transmittedSnapshot, 'leader did not send its checkpoint to the lagging Durable Object');
  assert.ok(exchangeWrites, 'no original packet and ACK were replayed');
  assert.ok(transmittedSnapshot.equals(Buffer.from((await leader.store.read()).stable.snapshot)),
    'leader sent bytes different from its stored checkpoint');

  await worker.dispose();
  worker = null;
  const sqliteFiles = (await readdir(persistence, { recursive: true }))
    .filter(name => name.endsWith('.sqlite') && !name.endsWith('metadata.sqlite'));
  assert.equal(sqliteFiles.length, 1, JSON.stringify(sqliteFiles));
  const database = new DatabaseSync(join(persistence, sqliteFiles[0]), { readOnly: true });
  try {
    const row = database.prepare('SELECT payload FROM raft_state WHERE id=1').get();
    const persisted = JSON.parse(row.payload);
    assert.ok(transmittedSnapshot.equals(Buffer.from(persisted.stable.snapshot)), 'SQLite checkpoint differs from the leader snapshot');
    assert.equal(persisted.stable.entries.length, 0);
    assert.equal(persisted.stable.applied, original.applied);
    assert.equal(persisted.pending, null);
  } finally {
    database.close();
  }

  worker = startWorker(true);
  assert.deepEqual(ownerState(await manage('status')), original);
  const suffix = await commit(digest('after-restart'));
  await exchange();
  const restoredSuffix = await manage('receipt', { operation_id: 'after-restart' });
  assert.deepEqual(restoredSuffix.receipt, suffix);
  const localCheckpoint = await manage('compact');
  assert.equal(localCheckpoint.applied, restoredSuffix.applied);
  assert.equal(localCheckpoint.retained_entries, 0);
  assert.ok(localCheckpoint.snapshot_bytes > transmittedSnapshot.length);
  console.log(JSON.stringify(exchangeWrites));
});
