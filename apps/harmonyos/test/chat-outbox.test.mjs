import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import { DatabaseSync } from 'node:sqlite';
import test from 'node:test';
import { CHAT_CHUNK_BYTES } from '../entry/src/main/ets/chat/ChatState.ts';

const source = readFileSync(new URL('../entry/src/main/ets/chat/PhoneChatOutbox.ets', import.meta.url), 'utf8');
const code = stripTypeScriptTypes(source.replace(/^import .*;\n/gm, ''), { mode: 'strip' })
  .replace(/^export /gm, '');

test('scheduled and foreground delivery retain one route after a lost acknowledgement', async () => {
  const disk = new DatabaseSync(':memory:');
  const db = {
    async executeSql(sql, values = []) { disk.prepare(sql).run(...values); },
    async querySql(sql, values) {
      const row = disk.prepare(sql).get(...values);
      return { goToFirstRow: () => row !== undefined, getString: index => Object.values(row)[index], close() {} };
    },
    async close() {}
  };
  const relationalStore = { SecurityLevel: { S2: 2 }, async getRdbStore() { return db; } };
  const util = { Base64Helper: class { encodeToStringSync(bytes) { return Buffer.from(bytes).toString('base64'); } } };
  const PhoneChatOutbox = new Function('relationalStore', 'util', 'CHAT_CHUNK_BYTES',
    `${code}\nreturn PhoneChatOutbox;`)(relationalStore, util, CHAT_CHUNK_BYTES);
  const attachment = { attachment_id: 'original-file', name: 'note.txt', mime: 'text/plain', bytes: 3 };
  const event = { event_id: 'phone-original', created_at_ms: 2350, text: 'queued', attachments: [attachment] };
  const files = { readAttachment(value, offset, size) {
    assert.deepEqual([value, offset, size], [attachment, 0, 3]);
    return Uint8Array.of(65, 77, 65);
  } };
  const sender = await PhoneChatOutbox.open({}, files);
  const scheduler = await PhoneChatOutbox.open({}, files);
  let beginProbe;
  let releaseProbe;
  const probeStarted = new Promise(resolve => { beginProbe = resolve; });
  const probe = new Promise(resolve => { releaseProbe = resolve; });
  const requests = [];
  let accepted;
  const exchange = async (action, args) => {
    if (action === 'mesh_chat_upload') {
      assert.deepEqual(args, { session_id: 'phone-session', attachment_id: attachment.attachment_id,
        name: attachment.name, mime: attachment.mime, offset: 0, total: 3, base64: 'QU1B' });
      return JSON.stringify({ attachment_id: attachment.attachment_id, next_offset: 3, complete: true });
    }
    assert.equal(action, 'mesh_chat_send');
    requests.push(args);
    if (accepted === undefined) {
      accepted = structuredClone(args);
      throw new Error('lost acknowledgement');
    }
    assert.deepEqual(accepted, args);
    return JSON.stringify({ event_id: args.event_id, task_id: 'entrance-' + args.event_id, mode: 'independent' });
  };
  try {
    const foreground = sender.deliver('phone', 'phone-session', event, async () => { beginProbe(); return probe; }, exchange);
    await probeStarted;
    await assert.rejects(scheduler.deliver('phone', 'phone-session', event,
      async () => 'original-offline-branch', exchange), /lost acknowledgement/);
    releaseProbe('');
    assert.equal(await foreground, true);
    const resumed = await PhoneChatOutbox.open({}, files);
    assert.equal(await resumed.deliver('phone', 'phone-session', event,
      () => assert.fail('acknowledged route rediscovered'), () => assert.fail('acknowledged event replayed')), false);
    assert.deepEqual(requests, Array.from({ length: 2 }, () => ({ session_id: 'phone-session',
      event_id: event.event_id, created_at_ms: event.created_at_ms, text: event.text,
      attachment_ids: [attachment.attachment_id], branch_id: 'original-offline-branch' })));
    await assert.rejects(resumed.deliver('phone', 'different-session', event, () => assert.fail(), () => assert.fail()),
      /chat_original_route_changed/);
  } finally { disk.close(); }
});
