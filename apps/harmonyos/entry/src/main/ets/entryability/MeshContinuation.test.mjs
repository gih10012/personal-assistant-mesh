import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import test from 'node:test';
import { decodePosition, encodePosition, positionFor } from './ContinuationPosition.ts';
import { chatReceiptLabel, navigableRow } from '../chat/ChatState.ts';

const source = readFileSync(new URL('./MeshContinuation.ets', import.meta.url), 'utf8')
  .replace(/^import .*;$/gm, '').replace('export class', 'class');

function runtimeFixture(supported = true) {
  const storage = new Map();
  const states = [];
  const app = { setOrCreate: (key, val) => storage.set(key, val) };
  const runtime = new Function('AppStorage', 'canIUse', 'AbilityConstant', 'wantConstant', 'decodePosition',
    'encodePosition', 'positionFor', stripTypeScriptTypes(source) + '\nreturn MeshContinuation;')(
    app, () => supported, {
      ContinueState: { ACTIVE: 0, INACTIVE: 1 }, OnContinueResult: { AGREE: 0, REJECT: 1, MISMATCH: 2 },
      LaunchReason: { CONTINUATION: 3, PREPARE_CONTINUATION: 10 }
    }, { Params: { SUPPORT_CONTINUE_PAGE_STACK_KEY: 'stack', SUPPORT_CONTINUE_SOURCE_EXIT_KEY: 'exit' } },
    decodePosition, encodePosition, positionFor);
  runtime.attach({ setMissionContinueState: async state => { states.push(state); } });
  return { runtime, states, storage, app };
}

test('only OS continuation imports one navigation hint into the same mesh, independent of startup order', async () => {
  const { runtime, states, storage } = runtimeFixture();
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

test('a failed system change retries on the next position or foreground without polling or retry loops', async () => {
  const { runtime, storage } = runtimeFixture();
  const calls = [];
  const context = { async setMissionContinueState(state) {
    calls.push(state);
    if (calls.length === 2 || calls.length === 4) { throw new Error('transient'); }
  } };
  runtime.attach(context);
  await Promise.resolve();
  runtime.publish('owner', 'chat', 'first');
  await Promise.resolve();
  assert.equal(storage.get('meshContinuationStatus'), '系统未确认本机接续状态');
  for (let i = 0; i < 10; i++) { runtime.publish('owner', 'chat', 'first'); }
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls, [1, 0]);
  runtime.publish('owner', 'tasks', '', 'task');
  await Promise.resolve();
  assert.deepEqual(calls, [1, 0, 0]);
  assert.equal(storage.get('meshContinuationStatus'), '本机已开启当前页面接续');
  runtime.publish('owner', 'chat', 'second');
  runtime.publish('', '');
  await Promise.resolve();
  assert.equal(runtime.send({}), 1);
  assert.equal(storage.get('meshContinuationStatus'), '系统未确认本机接续状态');
  const oldContext = {};
  runtime.foreground(oldContext);
  runtime.detach(oldContext);
  assert.deepEqual(calls, [1, 0, 0, 1]);
  runtime.foreground(context);
  await Promise.resolve();
  runtime.foreground(context);
  assert.deepEqual(calls, [1, 0, 0, 1, 1]);
  assert.equal(storage.get('meshContinuationStatus'), '系统接续适用于对话和任务页');
});

test('coalesces changes during a failed setting and fences late callbacks even after reattaching a context', async () => {
  const { runtime, storage } = runtimeFixture();
  const pending = [];
  const context = { setMissionContinueState(state) {
    return new Promise((resolve, reject) => pending.push({ state, resolve, reject }));
  } };
  runtime.attach(context);
  runtime.publish('owner', 'chat', 'first');
  runtime.attach(null);
  runtime.attach(context);
  runtime.publish('owner', 'chat', 'second');
  pending[1].resolve();
  await Promise.resolve();
  pending[2].resolve();
  await Promise.resolve();
  pending[0].reject(new Error('old'));
  await Promise.resolve();
  assert.equal(storage.get('meshContinuationStatus'), '本机已开启当前页面接续');
  runtime.publish('', '');
  runtime.publish('owner', 'chat', 'third');
  runtime.publish('owner', 'chat', 'fourth');
  pending[3].reject(new Error('unconfirmed'));
  await Promise.resolve();
  assert.deepEqual(pending.map(change => change.state), [1, 1, 0, 1, 0]);
  pending[4].reject(new Error('unconfirmed again'));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(pending.length, 5);
  const params = {};
  runtime.send(params);
  assert.equal(JSON.parse(params['org.personalassistant.mesh.position']).eventId, 'fourth');
});

test('unsupported missions stay offline without system requests on page changes', () => {
  const { runtime, states, storage } = runtimeFixture(false);
  runtime.publish('owner', 'chat', 'first');
  runtime.publish('owner', 'tasks', '', 'task');
  assert.equal(storage.get('meshContinuationStatus'), '本机不支持系统接续');
  assert.deepEqual(states, []);
});

test('rejects malformed, stale, unsupported or action-bearing position envelopes', () => {
  const wire = JSON.parse(encodePosition(positionFor('owner', 'tasks', '', 'a'), 1000000));
  for (const fields of [{ panel: 'approval' }, { version: 2 }, { text: 'private' }, { decision: 'allow' },
    { eventId: 'chat' }, { taskId: 'a b' }, { meshId: null }, { issued: 0 }, { issued: 1100000 }]) {
    assert.equal(decodePosition(JSON.stringify({ ...wire, ...fields }), 1000000), null);
  }
  assert.equal(decodePosition('x'.repeat(2048), 1000000), null);
});

function component(name, start, end, host) {
  const file = readFileSync(new URL('../pages/' + name + '.ets', import.meta.url), 'utf8');
  const methods = file.slice(file.indexOf(start), file.indexOf(end));
  const Page = new Function(...Object.keys(host),
    stripTypeScriptTypes('class Page {\n' + methods + '\n}') + '\nreturn Page;')(...Object.values(host));
  return new Page();
}

const message = { source: 'message', event_id: 'original', task_id: 'entrance-original', progress: 'running' };
const draft = { source: 'local', event_id: 'private', text: 'unsent draft' };

function device(mesh = 'owner') {
  const fixture = runtimeFixture();
  const page = component('Index', '  private rememberInteraction(', '  private setSharing(', {
    AppStorage: fixture.app, MeshContinuation: fixture.runtime, navigableRow
  });
  Object.assign(page, { memberConfigured: true, memberMeshId: mesh, foreground: true,
    settingsLevel: 0, visibleEvent: 'original', selectedTask: '', chatAnchor: '',
    chatView: { syncedMeshId: mesh, rows: [message, draft] }, chatDraft: 'local draft' });
  return { ...fixture, page };
}

test('the real page restores a task only after a matching local feed, with local draft and session intact', () => {
  const phone = device();
  const tablet = device();
  phone.page.viewTask(message.task_id);
  const parameters = {};
  assert.equal(phone.runtime.send(parameters), 0);
  assert.doesNotMatch(JSON.stringify(parameters), /draft|private|session|progress/);
  tablet.page.settingsLevel = 2;
  tablet.page.chatView = { syncedMeshId: '', rows: [draft] };
  tablet.runtime.receive({ parameters }, { launchReason: 3 });
  tablet.page.restorePosition();
  assert.equal(tablet.page.settingsLevel, 2);
  assert.equal(tablet.runtime.send({}), 1);
  tablet.page.chatView.syncedMeshId = 'owner';
  tablet.page.restorePosition();
  assert.equal(tablet.page.waitingForPosition, true);
  assert.equal(tablet.page.settingsLevel, 2);
  tablet.page.chatView.rows.unshift(message);
  tablet.page.restorePosition();
  assert.equal(tablet.page.settingsLevel, 0);
  assert.equal(tablet.page.chatAnchor, message.event_id);
  assert.equal(tablet.page.selectedTask, message.task_id);
  assert.equal(tablet.page.chatDraft, 'local draft');
  assert.equal(tablet.runtime.take('owner'), null);
  const other = device('unrelated');
  other.runtime.receive({ parameters }, { launchReason: 3 });
  other.page.restorePosition();
  assert.equal(other.page.selectedTask, '');
});

test('no local queue ID leaves the device and real input cancels a delayed position without background focus', () => {
  const phone = device();
  const tablet = device();
  phone.page.visibleEvent = 'private';
  phone.page.publishPosition();
  const parameters = {};
  assert.equal(phone.runtime.send(parameters), 0);
  assert.doesNotMatch(JSON.stringify(parameters), /private/);
  phone.page.visibleEvent = message.event_id;
  phone.page.publishPosition();
  assert.equal(phone.runtime.send(parameters), 0);
  tablet.page.chatView.rows = [draft];
  tablet.runtime.receive({ parameters }, { launchReason: 3 });
  tablet.page.restorePosition();
  assert.equal(tablet.page.waitingForPosition, true);
  tablet.page.foreground = false;
  tablet.page.rememberInteraction();
  assert.equal(tablet.storage.has('amitaInteractionAt'), false);
  tablet.page.foreground = true;
  tablet.page.rememberInteraction();
  assert.ok(tablet.storage.get('amitaInteractionAt') > 0);
  tablet.page.chatView.rows.push(message);
  tablet.page.restorePosition();
  assert.equal(tablet.page.chatAnchor, '');
  assert.equal(tablet.page.waitingForPosition, false);
  tablet.runtime.receive({ parameters }, { launchReason: 3 });
  tablet.page.restorePosition();
  assert.equal(tablet.page.chatAnchor, message.event_id);
});

test('the chat list centers the original event, ignores local rows and reflects the actual task receipt', () => {
  const actions = [];
  let scheduled;
  const list = component('ChatHome', '  onConversationChanged():', '  private fileSize(', {
    ScrollAlign: { CENTER: 1 }, chatReceiptLabel, navigableRow, setTimeout: fn => { scheduled = fn; return 1; }
  });
  Object.assign(list, { view: { rows: [draft, message, draft], approvals: [] }, scrollTimer: -1,
    scroller: { scrollToIndex: (...args) => actions.push(args) }, anchor: message.event_id, taskId: message.task_id,
    onAnchored: () => { list.anchor = ''; }, onVisible: event => actions.push(event) });
  list.onConversationChanged();
  scheduled();
  assert.equal(list.anchor, '');
  assert.equal(list.selectedProgress(), '正在处理');
  list.visibleRows(0, 2);
  list.visibleRows(2, 2);
  assert.deepEqual(actions, [[1, false, 1], message.event_id, '']);
});
