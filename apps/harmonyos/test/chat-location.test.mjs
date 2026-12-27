import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import test from 'node:test';
import * as chat from '../entry/src/main/ets/chat/ChatState.ts';
import * as positions from '../entry/src/main/ets/entryability/ContinuationPosition.ts';

function load(path, host, start, end) {
  let source = readFileSync(new URL('../entry/src/main/ets/' + path + '.ets', import.meta.url), 'utf8');
  const name = path.split('/').at(-1);
  source = start ? 'class ' + name + ' {\n' + source.slice(source.indexOf(start), source.indexOf(end)) + '\n}' :
    source.replace(/^import[\s\S]*?;\r?\n/gm, '').replace(/^export /gm, '');
  return new Function(...Object.keys(host), stripTypeScriptTypes(source) + '\nreturn ' + name)(...Object.values(host));
}

const flush = () => new Promise(resolve => setImmediate(resolve));
const original = { sequence: 2, event_id: 'original', task_id: 'original-task', kind: 'message', role: 'user',
  text: 'question', created_at_ms: 1, attachment_count: 2, state: 'running' };
const reply = { ...original, sequence: 4, event_id: 'reply', task_id: null, kind: 'reply', role: 'assistant',
  text: 'response', attachment_count: 0, state: null };
const found = { status: 'found', anchor_event_id: 'original', events: [original, reply] };
const response = value => ({ responseCode: 200, result: JSON.stringify(value) });

function device(node) {
  const config = { node_id: node, session_id: node + '-session', mesh_id: 'mesh', authority_id: 'authority',
    resource_url: 'https://example.test/phone/node' };
  const journal = chat.freshChatJournal(node, config.session_id);
  const old = { ...original, attachments: [] };
  const events = [old, ...Array.from({ length: 1200 }, (_, i) =>
    ({ ...reply, sequence: 10 + i, event_id: 'message-' + i, attachments: [] }))];
  const approvals = [{ interaction_id: 'other', task_id: 'other-task', prompt: 'untouched' }];
  chat.mergeChatEvents(journal, { events, next_cursor: 1209, approvals });
  journal.draft = { text: node + ' draft', attachments: [] };
  journal.queue = [{ event_id: 'pending', created_at_ms: 10, text: 'queued', attachments: [] }];
  const runtime = { now: 900000, credential: { nodeId: node, token: 'synthetic', scope: ['phone:node', 'phone:chat'] },
    calls: [], locate: () => response(found), sync: args => ({ events: [], next_cursor: args.after, approvals }) };
  const storage = new Map();
  storage.setOrCreate = (key, value) => storage.set(key, value);
  const host = { ...positions, ...chat, AppStorage: storage, Date: { now: () => runtime.now },
    AbilityConstant: { LaunchReason: { CONTINUATION: 3, PREPARE_CONTINUATION: 10 } } };
  const mesh = load('entryability/MeshContinuation', host);
  const Page = load('pages/Index', { ...host, MeshContinuation: mesh },
    '  private rememberInteraction(', '  private setSharing(');
  const page = Object.assign(new Page(), { memberConfigured: true, memberMeshId: 'mesh', foreground: true,
    settingsLevel: 0, visibleEvent: '', selectedTask: '', chatAnchor: '', chatNotice: '', historyView: null,
    lookupGeneration: 0, locateAfter: 0, locating: false, incrementalOnlySerial: -1, continuationSerial: 0, locationSerial: -1 });
  const http = { RequestMethod: {}, HttpDataType: {}, createHttp() {
    return { destroy() {}, async request(url, options) {
      const { action, arguments: args } = JSON.parse(options.extraData);
      runtime.calls.push([action, args]);
      if (action === 'mesh_chat_events') return runtime.rejected ? { responseCode: 403 } : response(runtime.sync(args));
      if (action === 'mesh_chat_locate') return runtime.locate(args);
      throw new Error('unexpected action');
    } };
  } };
  const Client = load('chat/PhoneChatClient', { ...chat, http, deviceInfo: { sdkApiVersion: 26 },
    util: { Base64Helper: class {} }, validateWorkConfig() {},
    NodeCredentialStore: class { async load() { return structuredClone(runtime.credential); } },
    PhoneChatStore: class {
      load() { return structuredClone(journal); }
      save(next) { Object.assign(journal, structuredClone(next)); }
    } });
  const client = page.chat = new Client({}, node, () => config, view => {
    page.chatView = view;
    page.restorePosition();
  });
  client.foreground = true;
  function receive(eventId = '', taskId = '', meshId = 'mesh') {
    const hint = positions.positionFor(meshId, taskId ? 'tasks' : 'chat', eventId, taskId);
    const parameters = { 'org.personalassistant.mesh.position': positions.encodePosition(hint, runtime.now) };
    mesh.receive({ parameters }, { launchReason: 3 });
    page.continuationSerial = storage.get('meshContinuationReceived');
    page.restorePosition();
  }
  return { runtime, mesh, client, page, journal, config, receive, sync: () => client.syncEvents(client.generation),
    requests: () => runtime.calls.filter(([action]) => action === 'mesh_chat_locate').map(([, args]) => args) };
}

test('both members locate an evicted task or event without rewinding their own current conversation', async () => {
  for (const node of ['phone', 'tablet']) {
    const { page, client, journal, runtime, requests, receive, sync } = device(node);
    assert.equal(journal.events.length, 1000);
    assert.equal(journal.events.some(e => e.event_id === 'original'), false);
    const before = structuredClone(journal);
    receive('', 'original-task');
    assert.deepEqual(requests(), []); // Receiver has not synced yet.
    await sync();
    await flush();
    assert.deepEqual(requests(), [{ session_id: node + '-session', task_id: 'original-task' }]);
    assert.equal(page.selectedTask, 'original-task');
    assert.equal(page.chatAnchor, 'original');
    assert.equal(page.historyView.rows[0].progress, 'running');
    assert.equal(page.historyView.rows[0].text, 'question');
    assert.equal(page.historyView.rows[0].historyAttachments, 2);
    assert.deepEqual(page.historyView.rows[0].attachments, []);
    assert.deepEqual(page.historyView.approvals, []);
    assert.deepEqual(journal, before);
    assert.deepEqual(client.journal, before);
    runtime.sync = args => ({ events: [{ ...reply, sequence: args.after + 1, event_id: 'new', attachments: [] }],
      next_cursor: args.after + 1, approvals: [] });
    await sync();
    assert.equal(page.chatView.cursor, 1210);
    assert.equal(page.historyView.rows.length, 2);
    assert.equal(page.historyView.rows[0].locationTarget, true);
    page.clearHistory();
    assert.equal(page.selectedTask, '');
    assert.ok(page.chatView.rows.some(r => r.event_id === 'new'));
    assert.deepEqual(client.draft(), before.draft);
    runtime.locate = () => response({ ...found, anchor_event_id: 'reply', events: [{ ...original, state: null }, reply] });
    receive('reply');
    await flush();
    assert.equal(page.chatAnchor, 'reply');
    assert.equal(page.historyView.rows[1].locationTarget, true);
    assert.deepEqual(requests()[1], { session_id: node + '-session', event_id: 'reply' });
    assert.ok(runtime.calls.every(([a]) => a === 'mesh_chat_locate' || a === 'mesh_chat_events'));
    client.setForeground(false);
    assert.equal(page.historyView, null);
  }
});

test('only one lookup runs per hint and transient failures retry with the same identity', async () => {
  const { page, runtime, requests, receive, sync } = device('tablet');
  await sync();
  runtime.locate = () => { throw new Error('offline'); };
  receive('original');
  page.restorePosition();
  await flush();
  assert.equal(page.waitingForPosition, true);
  await sync();
  assert.equal(requests().length, 1);
  runtime.now += 5000;
  runtime.locate = () => ({ responseCode: 503 });
  await sync();
  await flush();
  assert.equal(requests().length, 2);
  runtime.now += 5000;
  runtime.locate = () => response(found);
  await sync();
  await flush();
  assert.equal(requests().length, 3);
  assert.deepEqual(requests()[0], requests()[2]);
  assert.equal(page.waitingForPosition, false);
  assert.equal(page.chatAnchor, 'original');
});

test('older server rejects the new action once and normal catch-up can still resolve the original hint', async () => {
  const { page, requests, runtime, receive, sync } = device('phone');
  await sync();
  runtime.locate = () => ({ responseCode: 409 });
  receive('delayed');
  await flush();
  runtime.now += 30000;
  page.foreground = false;
  page.restorePosition();
  page.foreground = true;
  await sync();
  assert.equal(page.waitingForPosition, true);
  runtime.sync = args => ({ events: [{ ...reply, sequence: args.after + 1, event_id: 'delayed', attachments: [] }],
    next_cursor: args.after + 1, approvals: [] });
  await sync();
  assert.equal(page.chatAnchor, 'delayed');
  assert.equal(page.waitingForPosition, false);
  assert.equal(page.historyView, null);
  assert.equal(requests().length, 1);
});

test('a replaced, expired or locally cancelled OS hint cannot be restored by a late response', async () => {
  for (const action of ['replace', 'expire', 'cancel', 'background', 'local']) {
    const { page, client, runtime, requests, receive, sync } = device('tablet');
    await sync();
    const delayed = Promise.withResolvers();
    runtime.locate = () => delayed.promise;
    receive('original');
    await flush();
    assert.equal(requests().length, 1);
    if (action === 'replace') receive('message-1199');
    if (action === 'expire') runtime.now += 300001;
    if (action === 'cancel') page.rememberInteraction();
    if (action === 'background') client.setForeground(false);
    if (action === 'local') {
      runtime.sync = args => ({ events: [{ ...original, sequence: args.after + 1, attachments: [] }],
        next_cursor: args.after + 1, approvals: [] });
      await sync();
    }
    delayed.resolve(response(found));
    await flush();
    assert.equal(page.historyView, null);
    assert.equal(page.chatAnchor, action === 'replace' ? 'message-1199' : action === 'local' ? 'original' : '');
    assert.equal(page.waitingForPosition, false);
  }
});

test('missing, foreign or revoked records do not change the page or leak the result', async () => {
  for (const reason of ['mesh', 'denied', 'revoked', 'redirect', 'new credential', 'unavailable', 'oversized']) {
    const { page, runtime, requests, config, receive, sync } = device('phone');
    await sync();
    runtime.locate = () => {
      if (reason === 'denied') return { responseCode: 403, result: JSON.stringify(found) };
      if (reason === 'revoked') runtime.credential = null;
      if (reason === 'redirect') config.resource_url += '-other';
      if (reason === 'new credential') runtime.credential.token = 'other';
      if (reason === 'unavailable' || reason === 'oversized') return response({ status: reason });
      return response(found);
    };
    receive('original', '', reason === 'mesh' ? 'other' : 'mesh');
    await flush();
    assert.equal(requests().length, reason === 'mesh' ? 0 : 1);
    assert.equal(page.historyView, null);
    assert.equal(page.chatAnchor, '');
    assert.equal(page.waitingForPosition, false);
    assert.doesNotMatch(page.chatNotice, /question|original|credential/);
  }
});

test('revocation on the next sync removes an open historical window without advancing the feed', async () => {
  const { page, client, runtime, receive, sync } = device('phone');
  await sync();
  receive('', 'original-task');
  await flush();
  assert.ok(page.historyView);
  const journal = structuredClone(client.journal);
  client.checkOutbox = false;
  client.lastProbe = Date.now();
  runtime.rejected = true;
  await client.tick();
  assert.equal(runtime.calls.at(-1)[0], 'mesh_chat_events');
  assert.equal(page.historyView, null);
  assert.equal(page.selectedTask, '');
  assert.equal(page.chatAnchor, '');
  assert.deepEqual(client.journal, journal);
});

test('a same-mesh endpoint change invalidates the previous read-only window', async () => {
  const { page, config, receive, sync } = device('phone');
  await sync();
  receive('original');
  await flush();
  assert.ok(page.historyView);
  config.resource_url += '-other';
  await sync();
  assert.equal(page.historyView, null);
  assert.equal(page.chatAnchor, '');
});

test('the receiver rejects unrelated anchors, duplicate IDs and non-display fields', () => {
  for (const [eventId, taskId] of [['', ''], ['e', 't'], ['bad id', ''], [12, ''], ['', 'a'.repeat(257)]]) {
    assert.throws(() => chat.locationId(eventId, taskId));
  }
  for (const changes of [{ anchor_event_id: 'reply' }, { next_cursor: 3 }, { events: [original, original] },
    { events: [original, { ...reply, state: 'done' }] }, { events: [{ ...original, kind: 'receipt' }] },
    { events: [{ ...original, attachments: [] }] }, { events: [{ ...original, task_id: 'wrong' }] },
    { events: [{ ...original, sequence: -1 }] }, { events: [{ ...original, role: 'assistant' }] },
    { events: [{ ...original, attachment_count: -1 }] }, { events: [{ ...original, event_id: 'other' }] },
    { events: Array(18).fill(original) }]) {
    assert.throws(() => chat.parseChatLocation(JSON.stringify({ ...found, ...changes }), '', 'original-task'));
  }
  assert.throws(() => chat.parseChatLocation(' '.repeat(1048577), 'original', ''), /oversized/);
});

test('the real chat list preserves the exact target while centered and resumes live following on return', () => {
  const visible = [];
  const scrolls = [];
  let scheduled;
  const Chat = load('pages/ChatHome', { ...chat, ScrollAlign: { CENTER: 1 }, Edge: { Bottom: 2 },
    setTimeout(fn) { scheduled = fn; return 1; } }, '  onHistoryChanged():', '  private fileSize(');
  const window = chat.parseChatLocation(JSON.stringify(found), 'original', '');
  const list = Object.assign(new Chat(), { history: true, scrollTimer: -1, anchor: window.anchor,
    view: { rows: window.rows, approvals: [] }, onVisible: id => visible.push(id),
    onAnchored: () => { list.anchor = ''; }, scroller: { scrollToIndex: (...args) => scrolls.push(args),
      scrollEdge: edge => scrolls.push(edge) } });
  list.onHistoryChanged();
  scheduled();
  list.visibleRows(0, 1);
  list.visibleRows(1, 1);
  assert.equal(list.following, false);
  assert.deepEqual(visible, ['original', 'reply']);
  list.history = false;
  list.onHistoryChanged();
  scheduled();
  assert.deepEqual(scrolls, [[0, false, 1], 2]);
});
