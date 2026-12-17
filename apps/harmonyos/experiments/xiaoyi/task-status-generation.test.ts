import test from 'node:test';
import assert from 'node:assert/strict';
import { TaskStatusGeneration } from './reader/TaskStatusGeneration.ts';

test('never trusts persisted bytes until the same generation completes both durable saves', () => {
  const gate = new TaskStatusGeneration();
  assert.equal(gate.readable('old'), '');
  const a = gate.begin();
  gate.confirm(a, 'old');
  assert.equal(gate.readable('old'), 'old');
  const failing = gate.begin();
  assert.equal(gate.readable('old'), '');
  assert.equal(gate.readable('failed put or flush'), '');
  const latest = gate.begin();
  gate.confirm(failing, 'late');
  assert.equal(gate.readable('late'), '');
  gate.confirm(latest, 'new');
  assert.equal(gate.readable('new'), 'new');
  gate.confirm(failing, 'late');
  assert.equal(gate.readable('late'), '');
  assert.equal(new TaskStatusGeneration().readable('new'), '');
});
