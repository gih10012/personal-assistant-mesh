import test from 'node:test';
import assert from 'node:assert/strict';
import { buildTaskStatusProjection, readTaskStatusProjection } from './TaskStatusProjection.ts';

test('limits the local journal projection to recency, status and bounded counters', () => {
  const now = 1000;
  const row = { task_id: 'PRIVATE_TASK', task_epoch: 1, state: 'prepared', result_json: 'PRIVATE_RESULT' };
  const snapshot = { format: 'mesh-phone-journal/1', node_id: 'PRIVATE_NODE',
    config: { format: 'mesh-phone-client/1', node_id: 'PRIVATE_NODE' }, records: [
      row, { ...row, state: 'attempted' },
      { ...row, task_epoch: 2, state: 'result_pending' },
    ] } as unknown as Parameters<typeof buildTaskStatusProjection>[0];
  const wire = buildTaskStatusProjection(snapshot, now);
  assert.equal(wire, '[1,1000,1,0,1]');
  assert.deepEqual(readTaskStatusProjection(wire, now), {
    status: 'awaiting_original_receipt', activeCount: 0, pendingReceiptCount: 1,
  });
  assert.equal(readTaskStatusProjection(wire, now - 1).status, 'unavailable');
  assert.equal(readTaskStatusProjection(wire, now + 300001).status, 'unavailable');
  assert.equal(buildTaskStatusProjection({ ...snapshot, records: Array(257).fill(row) }, now), '');
});
