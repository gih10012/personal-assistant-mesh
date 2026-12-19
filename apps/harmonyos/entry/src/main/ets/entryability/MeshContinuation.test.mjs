import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import test from 'node:test';
import { decodePosition, encodePosition, positionFor } from './ContinuationPosition.ts';

const source = readFileSync(new URL('./MeshContinuation.ets', import.meta.url), 'utf8')
  .replace(/^import .*;$/gm, '').replace('export class', 'class');

test('only OS continuation imports one navigation hint into the same mesh, independent of startup order', async () => {
  const storage = new Map();
  const states = [];
  const runtime = new Function('AppStorage', 'canIUse', 'AbilityConstant', 'wantConstant', 'decodePosition',
    'encodePosition', 'positionFor', stripTypeScriptTypes(source) + '\nreturn MeshContinuation;')(
    { setOrCreate: (key, val) => storage.set(key, val) }, () => true, {
      ContinueState: { ACTIVE: 0, INACTIVE: 1 }, OnContinueResult: { AGREE: 0, REJECT: 1, MISMATCH: 2 },
      LaunchReason: { CONTINUATION: 3, PREPARE_CONTINUATION: 10 }
    }, { Params: { SUPPORT_CONTINUE_PAGE_STACK_KEY: 'stack', SUPPORT_CONTINUE_SOURCE_EXIT_KEY: 'exit' } },
    decodePosition, encodePosition, positionFor);
  runtime.attach({ setMissionContinueState: async state => { states.push(state); } });
  assert.equal(runtime.send({}), 1);
  runtime.publish('owner', 'chat', 'event-1', 'unrelated');
  const parameters = { version: 1000022 };
  assert.equal(runtime.send({ version: 1000021 }), 2);
  assert.equal(runtime.send(parameters), 0);
  assert.equal(parameters.stack, false);
  assert.equal(parameters.exit, false);
  const wire = JSON.parse(parameters['org.personalassistant.mesh.position']);
  assert.deepEqual(Object.keys(wire).sort(), ['eventId', 'issued', 'meshId', 'panel', 'taskId', 'version']);
  assert.equal(wire.taskId, '');
  assert.equal(runtime.receive({ parameters }, { launchReason: 1 }), false);
  assert.equal(runtime.receive({ parameters }, { launchReason: 10 }), true);
  assert.equal(runtime.take('owner'), null);
  const restore = () => runtime.receive({ parameters }, { launchReason: 3 });
  assert.equal(restore(), true);
  assert.equal(runtime.take(''), null);
  assert.equal(storage.get('meshContinuationReceived'), 1);
  assert.deepEqual(runtime.take('owner'), { meshId: 'owner', panel: 'chat', eventId: 'event-1', taskId: '' });
  assert.equal(runtime.take('owner'), null);
  restore();
  assert.equal(runtime.take('other'), null);
  assert.equal(runtime.take('owner'), null);
  runtime.publish('owner', 'tasks', '', 'task-42');
  assert.equal(runtime.send(parameters), 0);
  restore();
  assert.equal(runtime.take('owner').taskId, 'task-42');
  await Promise.resolve();
  runtime.publish('owner', '');
  await Promise.resolve();
  assert.deepEqual(states, [1, 0, 1]);
  assert.equal(runtime.send({}), 1);
});

test('rejects malformed, stale, unsupported or action-bearing position envelopes', () => {
  const wire = JSON.parse(encodePosition(positionFor('owner', 'tasks', '', 'a'), 1000000));
  for (const fields of [{ panel: 'approval' }, { version: 2 }, { text: 'private' }, { decision: 'allow' },
    { eventId: 'chat' }, { taskId: 'a b' }, { meshId: null }, { issued: 0 }, { issued: 1100000 }]) {
    assert.equal(decodePosition(JSON.stringify({ ...wire, ...fields }), 1000000), null);
  }
  assert.equal(decodePosition('x'.repeat(2048), 1000000), null);
});
