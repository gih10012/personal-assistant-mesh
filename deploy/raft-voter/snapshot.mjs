import { decode64, encode64, entry, exact, MAX_SNAPSHOT_DATA, need, OWNER_ROLES, snapshot } from './codec.mjs';
import { applyProposal, canonical } from './owner-fsm.mjs';

const format = 'amita-raft-fsm-snapshot/1';
const grantKeys = [...OWNER_ROLES, 'replica_writer_reservation'];

// Store the first original committed proposal for every ID, including rejections.
// Replaying those entries reproduces the actual FSM, its grants and original receipt
// positions without storing no-ops or repeated requests. The group has a fixed
// voter set. A portable FSM image contains no per-member transport state.
export function readCheckpoint(wire, binding) {
  const { data, index, term } = snapshot(wire);
  const text = new TextDecoder('utf-8', { fatal: true }).decode(data);
  const value = JSON.parse(text);
  need(exact(value, ['format', 'group', 'scope', 'index', 'term', 'operations']) &&
    value.format === format && value.group === binding.group && value.scope === binding.scope &&
    value.index === index && value.term === term && Array.isArray(value.operations) &&
    JSON.stringify(value) === text, 'original_checkpoint_binding');
  const ids = new Set();
  let previousIndex = 0, previousTerm = 0;
  for (const encoded of value.operations) {
    const record = entry(decode64(encoded));
    need(record.proposal && !ids.has(record.proposal.operation_id) &&
      record.index > previousIndex && record.index <= index &&
      record.term > 0 && record.term >= previousTerm && record.term <= term &&
      (record.index !== index || record.term === term), 'original_checkpoint_operations');
    ids.add(record.proposal.operation_id);
    previousIndex = record.index; previousTerm = record.term;
  }
  return value;
}

function originalOperations(state, through) {
  const operations = [], ids = new Set();
  function visit(wire, encoded) {
    const record = entry(wire);
    if (record.index > through) return false;
    if (record.proposal && !ids.has(record.proposal.operation_id)) {
      ids.add(record.proposal.operation_id);
      operations.push(encoded ?? encode64(wire));
    }
    return true;
  }
  if (state.stable.snapshot.length) {
    const checkpoint = readCheckpoint(state.stable.snapshot, state.binding);
    for (const encoded of checkpoint.operations) if (!visit(decode64(encoded), encoded)) break;
  }
  for (const wire of state.stable.entries) if (!visit(wire)) break;
  return operations;
}

export function checkpointData(state) {
  const index = state.stable.applied;
  const wire = state.stable.entries.find(wire => entry(wire).index === index);
  need(wire, 'newer_applied_checkpoint_required');
  const { term } = entry(wire), { group, scope } = state.binding;
  const operations = originalOperations(state, index);
  const data = new TextEncoder().encode(JSON.stringify({ format, group, scope, index, term, operations }));
  need(data.length <= MAX_SNAPSHOT_DATA, 'complete_checkpoint_exceeds_snapshot_budget');
  return data;
}

export function verifyCheckpointPrefix(state, checkpoint) {
  const through = Math.min(checkpoint.index, state.stable.applied);
  const incoming = checkpoint.operations.filter(encoded => entry(decode64(encoded)).index <= through);
  need(canonical(incoming) === canonical(originalOperations(state, through)), 'conflicting_checkpoint_history');
}

export async function restoreCheckpoint(binding, checkpoint) {
  const replay = { binding, receipts: {} };
  if (checkpoint) {
    for (const encoded of checkpoint.operations) {
      const reason = await applyProposal(replay, entry(decode64(encoded)));
      need(!reason, reason);
    }
  }
  return replay;
}

export async function verifyAppliedState(state) {
  const checkpoint = state.stable.snapshot.length ? readCheckpoint(state.stable.snapshot, state.binding) : null;
  const replay = await restoreCheckpoint(state.binding, checkpoint);
  for (const wire of state.stable.entries) {
    const record = entry(wire);
    if (record.index > state.stable.applied) break;
    const reason = await applyProposal(replay, record);
    need(!reason, reason);
  }
  need(grantKeys.every(key => canonical(replay[key] ?? null) === canonical(state[key] ?? null)) &&
    canonical(replay.receipts) === canonical(state.receipts), 'original_applied_owner_state_required');
}

export function installAppliedState(state, replay) {
  state.receipts = replay.receipts;
  for (const key of grantKeys) {
    if (Object.hasOwn(replay, key)) state[key] = replay[key];
    else delete state[key];
  }
}
