// Standalone opt-in experiment: no host, persistence, permissions or registration.
import type { WorkSnapshot } from '../../entry/src/main/ets/core/WorkProtocol';

export const TASK_STATUS_KEY: string = 'current_task_status_v1';
const MAX_ROWS: number = 256;
const MAX_AGE_MS: number = 5 * 60 * 1000;

export interface TaskStatusSummary {
  status: string;
  activeCount: number;
  pendingReceiptCount: number;
}

interface TaskBucket { epoch: number; active: boolean; pending: boolean; }

function summary(status: string, activeCount: number = 0, pendingReceiptCount: number = 0): TaskStatusSummary {
  return { status, activeCount, pendingReceiptCount };
}

function activeState(state: string): boolean {
  return state === 'prepared' || state === 'accept_intent' || state === 'accepted' ||
    state === 'start_intent' || state === 'attempted';
}

function pendingState(state: string): boolean {
  return state === 'unknown' || state === 'result_ready' || state === 'result_pending' ||
    state === 'settlement_pending';
}

// Canonical wire schema: [version, local write time, configured 0/1, active, pending].
// Invalid writes return an empty record so callers can invalidate an old projection.
export function buildTaskStatusProjection(snapshot: WorkSnapshot, nowMs: number): string {
  if (!Number.isSafeInteger(nowMs) || nowMs < 0 || !snapshot ||
      snapshot.format !== 'mesh-phone-journal/1' || !Array.isArray(snapshot.records) ||
      snapshot.records.length > MAX_ROWS) { return ''; }
  if (snapshot.config === null) { return JSON.stringify([1, nowMs, 0, 0, 0]); }
  if (!snapshot.config || snapshot.config.format !== 'mesh-phone-client/1' ||
      typeof snapshot.node_id !== 'string' || snapshot.node_id.length === 0 ||
      snapshot.config.node_id !== snapshot.node_id) { return ''; }

  const tasks: Map<string, TaskBucket> = new Map<string, TaskBucket>();
  for (const row of snapshot.records) {
    if (!row || typeof row.task_id !== 'string' || row.task_id.length === 0 || row.task_id.length > 256 ||
        !Number.isSafeInteger(row.task_epoch) || row.task_epoch < 1) { return ''; }
    const active: boolean = activeState(row.state);
    const pending: boolean = pendingState(row.state);
    if (!active && !pending && row.state !== 'settled') { return ''; }
    const previous: TaskBucket | undefined = tasks.get(row.task_id);
    if (previous === undefined || previous.epoch < row.task_epoch) {
      tasks.set(row.task_id, { epoch: row.task_epoch, active, pending });
    } else if (previous.epoch === row.task_epoch) {
      previous.active = previous.active || active;
      previous.pending = previous.pending || pending;
    }
  }
  let activeCount: number = 0;
  let pendingReceiptCount: number = 0;
  tasks.forEach((bucket: TaskBucket): void => {
    if (bucket.active) { activeCount++; }
    if (bucket.pending) { pendingReceiptCount++; }
  });
  return JSON.stringify([1, nowMs, 1, activeCount, pendingReceiptCount]);
}

export function readTaskStatusProjection(raw: string, nowMs: number): TaskStatusSummary {
  if (!Number.isSafeInteger(nowMs) || nowMs < 0 || typeof raw !== 'string' || raw.length > 64 ||
      !/^\[1,(0|[1-9][0-9]{0,15}),[01],(0|[1-9][0-9]{0,2}),(0|[1-9][0-9]{0,2})\]$/.test(raw)) {
    return summary('unavailable');
  }
  const fields: number[] = JSON.parse(raw) as number[];
  const written: number = fields[1];
  const configured: number = fields[2];
  const active: number = fields[3];
  const pending: number = fields[4];
  if (JSON.stringify(fields) !== raw || !Number.isSafeInteger(written) || written > nowMs ||
      nowMs - written > MAX_AGE_MS || active > MAX_ROWS || pending > MAX_ROWS ||
      (configured === 0 && (active !== 0 || pending !== 0))) { return summary('unavailable'); }
  if (configured === 0) { return summary('not_configured'); }
  if (active > 0) { return summary('active', active, pending); }
  if (pending > 0) { return summary('awaiting_original_receipt', 0, pending); }
  return summary('idle');
}
