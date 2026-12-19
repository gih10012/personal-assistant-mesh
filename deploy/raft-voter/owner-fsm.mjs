import { isOwnerCommand, isOwnerTransfer, REPLICA_RESERVE, REPLICA_SETTLE } from './codec.mjs';
import { sha256 } from './protocol.mjs';

// All accepted strings are ASCII identifiers or hashes, and numbers are
// nonnegative safe integers. Arrays retain their order (including holder IDs).
export function canonical(value) {
  if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']';
  if (value !== null && typeof value === 'object') {
    return '{' + Object.keys(value).sort().map(k => JSON.stringify(k) + ':' + canonical(value[k])).join(',') + '}';
  }
  return JSON.stringify(value);
}
export const contentHash = value => sha256(new TextEncoder().encode(canonical(value)));
const genesis = { owner: null, epoch: 0, head: { index: 0, sha256: '0'.repeat(64) } };

export function originalReceipt(receipts, id) {
  return Object.hasOwn(receipts, id) ? receipts[id] : null;
}

export function receiptMatches(receipt, proposal, requestHash) {
  return isOwnerCommand(proposal)
    ? receipt.format === receiptFormat(proposal) && receipt.request_sha256 === requestHash
    : receipt.format === undefined && receipt.digest === proposal.digest;
}

function receiptFormat(command) {
  if (command.format === REPLICA_RESERVE) return 'amita-replica-writer-reservation-receipt/1';
  if (command.format === REPLICA_SETTLE) return 'amita-replica-writer-settlement-receipt/1';
  return command.role === 'oauth_writer' ? 'amita-oauth-writer-receipt/1' : 'amita-replica-writer-receipt/1';
}

export function recordReceipt(receipts, id, receipt) {
  // Operation IDs are arbitrary strings, including names on Object.prototype.
  Object.defineProperty(receipts, id, { value: receipt, enumerable: true, writable: true, configurable: true });
}

export async function ownerRequestError(command, binding) {
  if (command.group !== binding.group || command.scope !== binding.scope) return 'owner_group_scope_binding';
  if (isOwnerTransfer(command) && await contentHash(command.checkpoint) !== command.checkpoint_sha256) return 'sealed_checkpoint_digest';
  return null;
}

function sameGrant(current, grant) {
  return current.owner === grant.owner && current.epoch === grant.epoch &&
    current.head.index === grant.head.index && current.head.sha256 === grant.head.sha256;
}

function applyMutation(state, command, receipt, reason) {
  const open = state.replica_writer_reservation;
  Object.assign(receipt, { grant: command.grant, mutation_sha256: command.mutation_sha256 });
  if (command.format === REPLICA_RESERVE) {
    if (open != null) reason ??= 'writer_reservation_open';
    if (!reason) state.replica_writer_reservation = command.operation_id;
  } else {
    Object.assign(receipt, { reservation_operation_id: command.reservation_operation_id,
      outcome: command.outcome, evidence_sha256: command.evidence_sha256 });
    // The immutable reserve ID binds its grant, role/scope and mutation. Only
    // that open operation can consume the attested terminal evidence.
    if (open !== command.reservation_operation_id ||
      originalReceipt(state.receipts, open)?.mutation_sha256 !== command.mutation_sha256) {
      reason ??= 'writer_reservation_mismatch';
    }
    if (!reason) delete state.replica_writer_reservation;
  }
  return reason;
}

// The driver calls this for committed entries only, in log order, before the
// same durable save as its applied index. The FSM opens no business database.
export async function applyOwner(state, command, record) {
  if (originalReceipt(state.receipts, command.operation_id)) return;
  const requestHash = await contentHash(command);
  const current = state[command.role] ?? genesis;
  let reason = await ownerRequestError(command, state.binding);
  const transfer = isOwnerTransfer(command);
  if (!sameGrant(current, transfer ? command.previous : command.grant)) reason ??= 'owner_predecessor_conflict';
  const receipt = { format: receiptFormat(command), operation_id: command.operation_id,
    group: command.group, role: command.role, scope: command.scope, request_sha256: requestHash,
    index: record.index, term: record.term };
  if (transfer) {
    receipt.checkpoint_sha256 = command.checkpoint_sha256;
    if (command.role === 'replica_writer') {
      receipt.retained_effects_sha256 = command.checkpoint.retained_effects_sha256;
      if (state.replica_writer_reservation != null) reason ??= 'writer_reservation_open';
    }
    if (!reason) {
      const head = { index: record.index, sha256: requestHash };
      receipt.grant = { owner: command.next_owner, epoch: command.next_epoch, head };
      state[command.role] = { ...receipt.grant, group: command.group, role: command.role, scope: command.scope,
        operation_id: command.operation_id, checkpoint_sha256: command.checkpoint_sha256, checkpoint: command.checkpoint };
    }
  } else {
    reason = applyMutation(state, command, receipt, reason);
  }
  receipt.status = reason === null ? 'applied' : 'rejected';
  if (reason) receipt.reason = reason;
  recordReceipt(state.receipts, command.operation_id, receipt);
}

export async function applyProposal(state, record) {
  const proposal = record.proposal;
  if (!proposal) return;
  if (isOwnerCommand(proposal)) return applyOwner(state, proposal, record);
  const previous = originalReceipt(state.receipts, proposal.operation_id);
  if (previous) {
    // The original typed request already owns this ID. A later opaque entry
    // can neither overwrite that receipt nor stop unrelated typed transfers.
    if (previous.format === undefined && previous.digest !== proposal.digest) return 'original_operation_digest_conflict';
  } else recordReceipt(state.receipts, proposal.operation_id, { digest: proposal.digest, index: record.index, term: record.term });
}
