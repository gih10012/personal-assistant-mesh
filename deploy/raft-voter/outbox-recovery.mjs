import { openSync, closeSync, fsyncSync, readFileSync, lstatSync, writeFileSync } from 'node:fs';
import { dirname, isAbsolute } from 'node:path';
import { pathToFileURL } from 'node:url';
import { decode64, exact, need } from './codec.mjs';
import { verifyHeldOutbox } from './driver.mjs';
import { transport } from './http.mjs';
import { contentHash } from './owner-fsm.mjs';
import { acknowledgement, envelope, exchangeRequest, peerMode, validAck, validateConfig, verify } from './protocol.mjs';
import { FileStore, sqliteStore } from './storage-node.mjs';

const FORMAT = 'amita-raft-outbox-recovery/1';
const MAX_RECOVERY_ACKS = 48; // Below the peer's 64-packet original replay window.

function readPrivate(file) {
  need(isAbsolute(file), 'private_recovery_path_required');
  const info = lstatSync(file);
  need(info.isFile() && info.uid === process.getuid() && (info.mode & 0o077) === 0 &&
    info.size <= 65536, 'private_recovery_file_required');
  return JSON.parse(readFileSync(file, 'utf8'));
}

function savePlan(file, value) {
  need(isAbsolute(file), 'private_recovery_path_required');
  const fd = openSync(file, 'wx', 0o600);
  try { writeFileSync(fd, JSON.stringify(value)); fsyncSync(fd); }
  finally { closeSync(fd); }
  const directory = openSync(dirname(file), 'r');
  try { fsyncSync(directory); }
  finally { closeSync(directory); }
}

async function loadPlan(file) {
  try { return readPrivate(file); }
  catch (error) { if (error.code !== 'ENOENT') throw error; return null; }
}

async function originalPackets(state, config, peer, target) {
  const count = state.outbox.length - target;
  const packets = state.outbox.filter(packet => packet.to === peer).slice(0, count);
  need(count <= MAX_RECOVERY_ACKS && packets.length === count, 'recovery_peer_does_not_cover_hold');
  for (let i = 0; i < packets.length; i++) {
    const packet = packets[i];
    const original = await envelope(config, packet.sequence, decode64(packet.wire));
    need(await contentHash(original) === await contentHash(packet) &&
      (i === 0 || packet.sequence === packets[i - 1].sequence + 1), 'recovery_original_outbox_packet_required');
  }
  return packets;
}

async function collect(state, config, peer, packets, send, clock) {
  const last = state.received[peer].at(-1);
  const prior = last ? await acknowledgement(config, { from: peer, sequence: last.sequence }) : null;
  const acks = [];
  for (const packet of packets) {
    const request = await exchangeRequest(config, peer, packet, prior, clock());
    const result = await send(request);
    need(exact(result, ['format', 'packet', 'ack']) && result.format === 'amita-raft-exchange-result/1' &&
      await validAck(config, packet, result.ack), 'recovery_authenticated_original_ack_required');
    if (result.packet !== null) {
      need(result.packet.from === peer && result.packet.sequence === (prior?.sequence ?? 0) + 1,
        'recovery_original_inbound_binding');
      await verify(config, result.packet);
    }
    // Only the preceding durable receive cursor is advertised. The peer keeps
    // any new inbound packet until the original voter can apply and ACK it.
    acks.push(result.ack);
  }
  return acks;
}

export async function recoverOutbox({ store, config: source, peer, receiptPath, clock = Date.now, send }) {
  const config = validateConfig(source);
  need(Number.isInteger(peer) && Object.hasOwn(config.peers, peer) && peerMode(config, peer) === 'poll',
    'recovery_original_poll_peer_required');
  const state = await store.read();
  const digest = await contentHash(state);
  const saved = await loadPlan(receiptPath);
  if (saved) {
    need(saved.format === FORMAT && saved.peer === peer && saved.member === config.member &&
      saved.group === config.group && saved.scope === config.scope && /^\d{4}-\d{2}-\d{2}$/.test(saved.quota_day),
    'recovery_plan_binding');
    if (digest === saved.after) return saved.summary;
    need(digest === saved.before, 'recovery_original_state_changed');
  }
  const target = await verifyHeldOutbox(state, config);
  const outgoing = await originalPackets(state, config, peer, target);
  const acks = saved?.acks ?? await collect(state, config, peer, outgoing, send ?? transport(config), clock);
  need(Array.isArray(acks) && acks.length === outgoing.length, 'recovery_original_ack_count');
  for (let i = 0; i < outgoing.length; i++) {
    need(await validAck(config, outgoing[i], acks[i]), 'recovery_authenticated_original_ack_required');
  }
  const next = structuredClone(state);
  const removed = new Set(outgoing.map(packet => packet.sequence));
  next.outbox = next.outbox.filter(packet => packet.to !== peer || !removed.has(packet.sequence));
  next.enabled = false;
  next.hold = null;
  const day = saved?.quota_day ?? new Date(clock()).toISOString().slice(0, 10);
  if (next.quota.day !== day) next.quota = { day, rows: 0, events: 0 };
  need(next.quota.rows < 89992, 'daily_free_budget_hold');
  next.quota.rows++;
  const after = await contentHash(next);
  const summary = { recovered: true, member: config.member, peer, acknowledged: acks.length,
    remaining: next.outbox.length, original_pending_retained: Boolean(next.pending), enabled: false };
  if (saved) need(saved.after === after, 'recovery_plan_outcome_changed');
  else savePlan(receiptPath, { format: FORMAT, group: config.group, scope: config.scope,
    member: config.member, peer, before: digest, after, quota_day: day, acks, summary });
  need(await contentHash(await store.read()) === digest, 'recovery_original_state_changed');
  await store.save(next);
  return summary;
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  process.umask(0o077);
  const [configPath, peerId, receiptPath, ...extra] = process.argv.slice(2);
  need(configPath && receiptPath && extra.length === 0, 'recovery_config_peer_and_receipt_required');
  const { voter, storage, state_directory: directory } = readPrivate(configPath);
  need(['file', 'sqlite'].includes(storage), 'storage_selection');
  // Both stores exclusively lock the original directory. A running voter
  // keeps that lock, so the owner must stop the exact candidate before recovery.
  const store = storage === 'sqlite' ? await sqliteStore(directory) : new FileStore(directory);
  try { console.log(JSON.stringify(await recoverOutbox({ store, config: voter, peer: Number(peerId), receiptPath }))); }
  finally { await store.close(); }
}
