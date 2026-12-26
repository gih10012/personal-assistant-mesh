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

function fixture(t) {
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
  const disk = { journal: state.freshChatJournal('phone', 'session'), failure: '', writes: 0 };
  const config = { node_id: 'phone', session_id: 'session', mesh_id: 'mesh', authority_id: 'test',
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
  const PhoneChatClient = load('PhoneChatClient', { ...state, PhoneChatOutbox, PhoneChatStore, http, util,
    NodeCredentialStore: class { async load() { return { nodeId: 'phone', scope: ['phone:node'] }; } },
    AppStorage: { get() { return 0; } }, deviceInfo: { sdkApiVersion: 26 }, validateWorkConfig() {},
    setInterval: () => 0, clearInterval() {} });
  function open() {
    const client = new PhoneChatClient({}, 'phone', () => config, view => { disk.view = view; });
    client.foreground = true;
    client.syncOwnerPush = async () => {};
    return client;
  }
  return { open, disk, calls, replies, config, db, PhoneChatOutbox, PhoneChatClient };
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
