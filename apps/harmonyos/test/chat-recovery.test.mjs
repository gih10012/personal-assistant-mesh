import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import { DatabaseSync } from 'node:sqlite';
import test from 'node:test';
import * as state from '../entry/src/main/ets/chat/ChatState.ts';

function load(name, host) {
  const source = readFileSync(new URL('../entry/src/main/ets/chat/' + name + '.ets', import.meta.url), 'utf8')
    .replace(/^import[\s\S]*?;\r?\n/gm, '').replace(/^export /gm, '');
  return new Function(...Object.keys(host), stripTypeScriptTypes(source) + '\nreturn ' + name)(...Object.values(host));
}

const attachment = { attachment_id: 'phone-file-test', name: 'memo.txt', mime: 'text/plain', bytes: 3 };
const pending = { event_id: 'phone-original', created_at_ms: 15, text: 'question', attachments: [] };
const original = { ...pending, sequence: 1, kind: 'message', role: 'user', task_id: 'entrance-phone-original' };

test('a failed journal replacement leaves the original draft readable and a committed enqueue cannot fail cleanup', () => {
  const root = 'private/amita-chat-v1';
  const path = root + '/conversation.json';
  const files = new Map();
  let failRename = false;
  let committed = false;
  const fileIo = {
    OpenMode: { READ_ONLY: 0, CREATE: 1, TRUNC: 2, WRITE_ONLY: 4 },
    accessSync(name) {
      if (committed && name.endsWith('.tmp')) throw new Error('unexpected post-commit cleanup');
      return name === root || files.has(name);
    },
    openSync(name) { return { fd: name }; },
    writeSync(name, data) { files.set(name, Buffer.from(data)); return data.byteLength; },
    statSync(name) { return { size: files.get(name).length }; },
    readSync(name, block) { new Uint8Array(block).set(files.get(name)); return files.get(name).length; },
    closeSync() {}, fsyncSync() {},
    unlinkSync(name) { files.delete(name); },
    renameSync(from, to) {
      if (failRename) throw new Error('write failed');
      files.set(to, files.get(from));
      files.delete(from);
      committed = true;
    }
  };
  const util = { TextEncoder: class { encodeInto(text) { return Buffer.from(text); } },
    TextDecoder: class { decodeToString(bytes) { return Buffer.from(bytes).toString(); } } };
  const Store = load('PhoneChatStore', { ...state, util, fileIo });
  const store = new Store({ filesDir: 'private' });
  const draft = store.load('phone');
  draft.draft = { text: '保留草稿', attachments: [attachment] };
  store.save(draft);
  const queued = { ...draft, draft: undefined, queue: [pending] };
  committed = false;
  failRename = true;
  assert.throws(() => store.save(queued), /write failed/);
  assert.deepEqual([...files.keys()], [path]);
  assert.deepEqual(store.load('phone'), draft);
  failRename = false;
  store.save(queued);
  assert.equal(store.load('phone').draft, undefined);
  assert.deepEqual(store.load('phone').queue, [pending]);
  assert.throws(() => store.load('tablet'), /chat_journal_binding/);
});

function fixture(t, node = 'phone') {
  const sql = new DatabaseSync(':memory:');
  t.after(() => sql.close());
  const db = {
    async executeSql(query, args = []) { sql.prepare(query).run(...args); },
    async querySql(query, args) {
      const row = sql.prepare(query).get(...args);
      return { goToFirstRow: () => row !== undefined, getString: i => Object.values(row)[i], close() {} };
    },
    async close() {}
  };
  const relationalStore = { SecurityLevel: { S2: 2 }, async getRdbStore() { return db; } };
  const session = node === 'phone' ? 'session' : node + '-session';
  const disk = { journal: state.freshChatJournal(node, session), failure: '', writes: 0 };
  const config = { node_id: node, session_id: session, mesh_id: 'mesh', authority_id: 'test',
    resource_url: 'https://example.test/phone/node' };
  let uuid = 0;
  const util = { Base64Helper: class {}, generateRandomUUID: () => 'id' + ++uuid,
    TextEncoder: class { encodeInto(text) { return Buffer.from(text); } } };
  const PhoneChatOutbox = load('PhoneChatOutbox', { ...state, util, relationalStore });
  class PhoneChatStore {
    load() {
      if (disk.readFailure) throw new Error(disk.readFailure);
      return structuredClone(disk.journal);
    }
    save(next) {
      if (disk.failure) throw new Error(disk.failure);
      disk.journal = structuredClone(next);
      disk.writes++;
    }
  }
  const replies = {
    mesh_chat_status: () => ({ available: true, mode: 'shared' }),
    mesh_chat_events: args => ({ events: [], next_cursor: args.after, approvals: [] }),
    mesh_chat_send: args => ({ event_id: args.event_id, task_id: 'entrance-' + args.event_id, mode: 'shared' })
  };
  const calls = [];
  const http = { RequestMethod: {}, HttpDataType: {}, createHttp() {
    return {
      async request(_, options) {
        const { action, arguments: args } = JSON.parse(options.extraData);
        calls.push([action, args]);
        return { responseCode: 200, result: JSON.stringify(await replies[action](args)) };
      },
      destroy() {}
    };
  } };
  const storage = new Map();
  const PhoneChatClient = load('PhoneChatClient', { ...state, PhoneChatOutbox, PhoneChatStore, http, util,
    NodeCredentialStore: class { async load() { return { nodeId: node, scope: ['phone:node'] }; } },
    AppStorage: storage, deviceInfo: { sdkApiVersion: 26 }, validateWorkConfig() {},
    setInterval: () => 0, clearInterval() {} });
  function open() {
    const client = new PhoneChatClient({}, node, () => config, view => { disk.view = view; });
    client.foreground = true;
    client.syncOwnerPush = async () => {};
    return client;
  }
  return { open, disk, calls, replies, config, db, PhoneChatOutbox, PhoneChatClient, storage };
}

test('the composer retries the original journal and preserves an unsaved message on write failure', t => {
  const { PhoneChatClient, config, disk } = fixture(t);
  const index = readFileSync(new URL('../entry/src/main/ets/pages/Index.ets', import.meta.url), 'utf8');
  const methods = index.slice(index.indexOf('  private openChat('), index.indexOf('  private async pickChatAttachments('));
  const Page = new Function('PhoneChatClient', 'initialChatView',
    stripTypeScriptTypes('class Page {\n' + methods + '\n}') + '\nreturn Page;')(PhoneChatClient, state.initialChatView);
  const page = Object.assign(new Page(), {
    chat: null, foreground: false, nodeId: 'phone', getUIContext: () => ({ getHostContext: () => ({}) }),
    work: { chatConfiguration: () => config }
  });
  disk.journal.draft = { text: 'note', attachments: [attachment] };
  for (const failure of ['chat_journal_size', 'private file path']) {
    disk.readFailure = failure;
    page.retryChat();
    assert.equal(page.chat, null);
    assert.equal(disk.writes, 0);
    assert.match(state.chatStatusLabel(page.chatView), /保留原文件/);
  }
  disk.readFailure = '';
  page.retryChat();
  assert.equal(page.chatReady, true);
  assert.deepEqual(page.chatAttachments, [attachment]);
  assert.equal(page.chatDraft, 'note');
  page.chat.foreground = true;
  page.chat.busy = true;
  page.chatDraft = 'edited';
  disk.failure = 'chat_journal_full';
  page.sendChat();
  assert.equal(page.draftSaveFailed, true);
  assert.equal(page.chatDraft, 'edited');
  assert.deepEqual(page.chatAttachments, [attachment]);
  assert.deepEqual(disk.journal.queue, []);
  disk.failure = '';
  page.sendChat();
  assert.equal(page.draftSaveFailed, false);
  assert.deepEqual(page.chatAttachments, []);
  assert.equal(page.chatDraft, '');
  assert.equal(disk.journal.queue[0].text, 'edited');
  assert.throws(() => page.chat.discard(attachment), /chat_attachment_in_use/);
});

test('journal limits and I/O failures keep the saved cursor and queue, with a storage-specific retry', async t => {
  const { open, disk, replies } = fixture(t);
  disk.journal.queue.push(pending);
  const client = open();
  replies.mesh_chat_events = () => ({ events: [original], next_cursor: 1, approvals: [] });
  for (const failure of ['chat_journal_full', 'chat_journal_size', 'private I/O detail']) {
    disk.failure = failure;
    client.nextSync = 0;
    await client.tick();
    assert.equal(disk.journal.cursor, 0);
    assert.deepEqual(disk.journal.queue, [pending]);
    assert.match(disk.view.problem, /^storage/);
    assert.doesNotMatch(state.chatStatusLabel(disk.view), /离线|private/);
  }
  disk.failure = '';
  client.nextSync = 0;
  await client.tick();
  assert.equal(disk.view.problem, '');
  assert.equal(disk.journal.cursor, 1);
  assert.deepEqual(disk.journal.queue, []);
  assert.deepEqual(disk.view.rows.map(row => row.event_id), [pending.event_id]);
});

test('a draft and its attachment survive a rejected enqueue and disappear atomically with a saved enqueue', t => {
  const { open, disk } = fixture(t);
  const client = open();
  client.saveDraft('original', [attachment]);
  disk.failure = 'chat_journal_full';
  assert.throws(() => client.enqueue('original', [attachment]));
  assert.match(disk.view.problem, /^storage/);
  assert.deepEqual(disk.journal.queue, []);
  disk.failure = '';
  const restored = open();
  assert.deepEqual(restored.draft(), { text: 'original', attachments: [attachment] });
  restored.busy = true;
  restored.enqueue('original', [attachment]);
  assert.equal(open().draft(), null);
  assert.equal(disk.journal.queue.length, 1);
  assert.deepEqual(disk.journal.queue[0].attachments, [attachment]);
});

test('resume reconciles a scheduled receipt before network I/O even when offline', async t => {
  const { open, disk, calls, replies, PhoneChatOutbox } = fixture(t);
  disk.journal.queue.push(pending);
  const scheduler = await PhoneChatOutbox.open({}, {});
  await scheduler.deliver('phone', 'session', pending, async () => '',
    async (_, args) => JSON.stringify(replies.mesh_chat_send(args)));
  await scheduler.close();
  replies.mesh_chat_events = () => { throw new Error('offline'); };
  const client = open();
  await client.tick();
  assert.equal(disk.journal.queue[0].accepted, true);
  assert.equal(disk.view.queued, 0);
  assert.equal(disk.view.rows[0].sending, false);
  assert.match(state.chatStatusLabel(disk.view), /离线/);
  assert.ok(!calls.some(([action]) => action === 'mesh_chat_send'));
});

test('a mismatched receipt or unreadable route never acknowledges, sends or discards the original', async t => {
  const { open, calls, db, disk, PhoneChatOutbox } = fixture(t);
  disk.journal.queue.push(pending);
  const scheduler = await PhoneChatOutbox.open({}, {});
  await db.executeSql('INSERT INTO routes VALUES(?,?,?,?,?)',
    [pending.event_id, 'phone', 'session', '', 'entrance-different']);
  await scheduler.close();
  await open().tick();
  assert.equal(disk.view.problem, 'session');
  db.querySql = async () => { throw new Error('private error'); };
  await open().tick();
  assert.equal(disk.view.problem, 'storage_outbox');
  assert.deepEqual(calls, []);
  assert.deepEqual(disk.journal.queue, [pending]);
});

test('a lost send acknowledgement stays on the original ID and is reconciled by the next event', async t => {
  const { open, disk, calls, replies } = fixture(t);
  disk.journal.queue.push(pending);
  replies.mesh_chat_send = () => { throw new Error('ack lost'); };
  const client = open();
  await client.tick();
  assert.equal(disk.view.rows[0].event_id, pending.event_id);
  assert.match(state.chatReceiptLabel(disk.view.rows[0].progress), /原回执/);
  replies.mesh_chat_events = () => ({ events: [original], next_cursor: 1, approvals: [] });
  await open().tick();
  assert.deepEqual(calls.filter(([action]) => action === 'mesh_chat_send').map(([, args]) => args.event_id),
    [pending.event_id]);
  assert.equal(disk.journal.queue.length, 0);
  assert.deepEqual(disk.view.rows.map(row => row.event_id), [pending.event_id]);
});

test('returning to the foreground can sync immediately while a late prior page is discarded', async t => {
  const { open, disk, replies } = fixture(t);
  const start = Promise.withResolvers();
  const late = Promise.withResolvers();
  replies.mesh_chat_events = () => { start.resolve(); return late.promise; };
  const client = open();
  const old = client.tick();
  await start.promise;
  client.setForeground(false);
  replies.mesh_chat_events = () => ({ events: [original], next_cursor: 1, approvals: [] });
  client.setForeground(true);
  await new Promise(resolve => setImmediate(resolve));
  const before = disk.journal.cursor;
  late.resolve({ events: [{ ...original, event_id: 'stale', sequence: 2 }], next_cursor: 2, approvals: [] });
  await old;
  assert.equal(before, 1);
  assert.equal(disk.journal.cursor, 1);
  assert.deepEqual(disk.view.rows.map(row => row.event_id), [pending.event_id]);
});

test('a session change during the request rejects the old page without advancing the saved cursor', async t => {
  const { open, disk, config, replies } = fixture(t);
  replies.mesh_chat_events = () => {
    config.session_id = 'different-session';
    return { events: [original], next_cursor: 1, approvals: [] };
  };
  await open().tick();
  assert.equal(disk.view.problem, 'session');
  assert.equal(disk.journal.session_id, 'session');
  assert.equal(disk.journal.cursor, 0);
  assert.deepEqual(disk.view.rows, []);
});

const ids = { task_id: original.task_id, interaction_id: 'decision-one' };
const approval = { ...ids, prompt: 'original request' };

function approvalClient(device) {
  device.replies.mesh_chat_events = args => ({ events: args.after ? [] : [original], next_cursor: 1,
    approvals: [approval] });
  device.replies.mesh_chat_approval_status = () => ({ ...ids, status: 'pending' });
  return device.open();
}

test('two sessions locate one task and a late opposite decision reads the original result', async t => {
  const phone = fixture(t);
  const tablet = fixture(t, 'tablet');
  const first = approvalClient(phone);
  const second = approvalClient(tablet);
  let outcome;
  for (const device of [phone, tablet]) {
    device.replies.mesh_chat_approval_status = () => outcome ? { ...ids, status: 'resolved', decision: outcome }
      : { ...ids, status: 'pending' };
    device.replies.mesh_chat_approve = args => { outcome = args.decision; return { ...ids, decision: outcome }; };
  }
  await Promise.all([first.tick(), second.tick()]);
  assert.equal(await second.decide(approval, 'decline'), 'decline');
  assert.equal(await first.decide(approval, 'accept'), 'decline');
  assert.deepEqual([...phone.calls, ...tablet.calls].filter(([action]) => action === 'mesh_chat_approve'),
    [['mesh_chat_approve', { ...ids, decision: 'decline', session_id: 'tablet-session' }]]);
  for (const device of [phone, tablet]) {
    assert.deepEqual(device.disk.view.approvals, []);
    assert.equal(device.disk.view.rows[0].task_id, original.task_id);
    assert.ok(device.calls.every(([, args]) => args.session_id === device.disk.journal.session_id));
    assert.ok(device.calls.every(([action]) => action !== 'mesh_chat_send'));
  }
});

test('unknown approval survives restart and a missing feed row only permits original status lookup', async t => {
  const device = fixture(t);
  const { replies, calls, disk } = device;
  const client = approvalClient(device);
  await client.tick();
  replies.mesh_chat_approve = () => { throw new Error('lost acknowledgement'); };
  assert.equal(await client.decide(approval, 'accept'), 'pending');
  assert.equal(disk.journal.approvals[0].attempted, true);
  replies.mesh_chat_events = () => ({ events: [], approvals: [], next_cursor: 1 });
  const resumed = device.open();
  await resumed.tick();
  assert.equal(disk.view.approvals[0].attempted, true);
  assert.equal(await resumed.decide(approval, 'decline'), 'pending');
  replies.mesh_chat_approval_status = () => ({ ...ids, task_id: 'other', status: 'resolved', decision: 'accept' });
  await assert.rejects(resumed.decide(approval, 'check'), /unconfirmed/);
  assert.equal(disk.view.approvals[0].attempted, true);
  replies.mesh_chat_approval_status = () => ({ ...ids, status: 'resolved', decision: 'accept' });
  assert.equal(await resumed.decide(approval, 'check'), 'accept');
  assert.deepEqual(disk.journal.approvals, []);
  assert.equal(calls.filter(([action]) => action === 'mesh_chat_approve').length, 1);
});

test('approval writes require a saved attempt, an original route and one in-flight request', async t => {
  const device = fixture(t);
  const { replies, calls, disk } = device;
  const client = approvalClient(device);
  await client.tick();
  disk.failure = 'chat_journal_full';
  await assert.rejects(client.decide(approval, 'decline'), /journal_full/);
  assert.equal(disk.journal.approvals[0].attempted, undefined);
  disk.failure = '';
  const resumed = device.open();
  await resumed.tick();
  const started = Promise.withResolvers();
  const reply = Promise.withResolvers();
  replies.mesh_chat_approval_status = () => { started.resolve(); return reply.promise; };
  const decision = resumed.decide(approval, 'accept');
  await started.promise;
  await assert.rejects(resumed.decide(approval, 'decline'), /original_approval/);
  device.config.authority_id = 'changed';
  reply.resolve({ ...ids, status: 'pending' });
  await assert.rejects(decision, /original_session/);
  assert.equal(calls.filter(([action]) => action === 'mesh_chat_approve').length, 0);
});

test('a delayed feed cannot revive a confirmed approval and partial pages retain stale rows for lookup only', async t => {
  const device = fixture(t);
  const client = approvalClient(device);
  const { disk, replies, calls } = device;
  await client.tick();
  replies.mesh_chat_events = () => ({ events: [], next_cursor: 7, approvals: [], approvals_incomplete: true });
  await client.syncEvents(client.generation);
  assert.equal(disk.journal.cursor, 7);
  assert.equal(disk.view.approvalsIncomplete, true);
  assert.equal(disk.view.approvals[0].stale, true);
  assert.equal(await client.decide(approval, 'decline'), 'pending');
  assert.equal(calls.filter(([action]) => action === 'mesh_chat_approve').length, 0);
  replies.mesh_chat_events = () => ({ events: [{ ...original, event_id: 'big', sequence: 8,
    kind: 'oversized', role: 'system', text: '未载入' }], next_cursor: 8, approvals: [approval] });
  await client.syncEvents(client.generation);
  assert.equal(disk.view.approvalsIncomplete, false);
  assert.equal(disk.view.rows[1].source, 'oversized');
  assert.equal(disk.view.rows[1].task_id, '');
  const started = Promise.withResolvers();
  const delayed = Promise.withResolvers();
  replies.mesh_chat_events = () => { started.resolve(); return delayed.promise; };
  const old = client.syncEvents(client.generation);
  await started.promise;
  replies.mesh_chat_approve = args => ({ ...ids, decision: args.decision });
  assert.equal(await client.decide(approval, 'accept'), 'accept');
  delayed.resolve({ events: [], next_cursor: 9, approvals: [approval] });
  await old;
  assert.equal(disk.journal.cursor, 9);
  assert.deepEqual(disk.journal.approvals, []);
});

test('focus IDs rotate for local input while passive poll and background retain no new focus', async t => {
  const { open, storage, calls, replies } = fixture(t);
  replies.mesh_chat_status = () => ({ mode: 'shared', available: true, foreground_routing: true });
  const client = open();
  client.setForeground(false);
  client.setForeground(true);
  await new Promise(resolve => setImmediate(resolve));
  await client.syncEvents(client.generation);
  storage.set('amitaInteractionAt', Date.now());
  await client.syncEvents(client.generation);
  client.setForeground(false);
  await client.tick();
  const focus = calls.filter(([action]) => action === 'mesh_chat_events').map(([, args]) => args.interaction_id);
  assert.equal(focus.length, 3);
  assert.ok(focus[0] && focus[2]);
  assert.equal(focus[0], focus[1]);
  assert.notEqual(focus[2], focus[1]);
});
