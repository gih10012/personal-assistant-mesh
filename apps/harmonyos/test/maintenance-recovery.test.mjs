import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import test from 'node:test';
import { SelfMaintenanceSupervisor, freshSupervisor } from '../entry/src/main/ets/selfmaintenance/SelfMaintenance.ts';

// Run the actual clients with isolated ArkTS host APIs and synthetic identities.
function load(file, name, host) {
  const source = readFileSync(new URL('../entry/src/main/ets/' + file, import.meta.url), 'utf8')
    .replace(/^import[\s\S]*?;\r?\n/gm, '').replace(/^export /gm, '');
  return new Function(...Object.keys(host), stripTypeScriptTypes(source) + `\nreturn ${name};`)(...Object.values(host));
}

const original = { format: 'mesh-phone-client/1', node_id: 'phone', authority_id: 'original',
  session_id: 'phone-session', mesh_id: 'mesh', resource_url: 'https://mesh.example.test/phone/node' };
const args = { session_id: original.session_id, incident_id: 'incident' };
const reply = { format: 'mesh-phone-maintenance/1', incident_id: 'incident', task_id: 'task',
  task_epoch: 2, status: 'completed', operation_id: 'operation', result_available: true,
  task_created: false, local_cognition: 'not_configured', automatic_repair: false };

function fixture() {
  const f = { credential: { nodeId: 'phone', scope: ['phone:maintenance'], token: 'synthetic' },
    member: { node_id: 'phone', config: { ...original } }, result: 'ok', requests: 0, closed: 0 };
  const Client = load('selfmaintenance/SelfMaintenanceClient.ets', 'SelfMaintenanceClient', {
    NodeCredentialStore: class { async load() { return f.credential; } },
    readWorkJournal: (_, scheduled) => { assert.equal(scheduled, false); return f.member; },
    util: { TextEncoder: class { encodeInto(s) { return new TextEncoder().encode(s); } } },
    http: { RequestMethod: { POST: 'POST' }, HttpDataType: { STRING: 0 }, createHttp: () => ({
      destroy() { f.closed++; },
      async request(url, options) {
        f.requests++;
        assert.equal(url, original.resource_url);
        assert.equal(options.maxRedirects, 0);
        assert.deepEqual(JSON.parse(options.extraData).arguments, args);
        const result = JSON.stringify({ ...reply, result: f.result });
        assert.ok(Buffer.byteLength(result) <= options.maxLimit && options.maxLimit <= 512 * 1024);
        f.onResponse?.();
        return { responseCode: 200, result };
      }
    }) }
  });
  const client = new Client({});
  client.config = { ...original };
  client.credential = structuredClone(f.credential);
  client.deadline = Date.now() + 10000;
  return Object.assign(f, { client, read: () => client.exchange('mesh_maintenance_result', args) });
}

test('maintenance accepts a fully escaped 64 KiB result and rejects larger decoded UTF-8', async () => {
  const f = fixture();
  f.result = '\x01'.repeat(65536);
  assert.equal((await f.read()).result, f.result);
  f.result = '🛠'.repeat(16384) + 'x';
  assert.equal(Buffer.byteLength(f.result), 65537);
  await assert.rejects(f.read(), /result_too_large/);
  assert.equal(f.closed, 2);
});

test('maintenance checks node, scope, session, authority and sign-out before and after transport', async () => {
  const changes = [
    f => { f.credential = null; },
    f => { f.credential.nodeId = 'pad'; },
    f => { f.credential.scope = ['phone:node']; },
    f => { f.credential.token = 'replacement'; },
    f => { f.member = null; },
    f => { f.member.config = null; },
    f => { f.member.config.session_id = 'pad-session'; },
    f => { f.member.config.mesh_id = 'other'; },
    f => { f.member.config.authority_id = 'other'; }
  ];
  for (const change of changes) {
    const early = fixture();
    change(early);
    await assert.rejects(early.read(), /scope_required/);
    assert.equal(early.requests, 0);
    const late = fixture();
    late.onResponse = () => change(late);
    await assert.rejects(late.read(), /scope_required/);
    assert.equal(late.requests, 1);
    assert.equal(late.closed, 1);
  }
  const stopped = fixture();
  stopped.onResponse = () => stopped.client.stop();
  await assert.rejects(stopped.read(), /budget_or_stop/);
  assert.equal(stopped.closed, 1);
});

test('stale and incomplete replies only resume the original incident after a valid status', async () => {
  const actions = [];
  let epoch = 3;
  const state = freshSupervisor();
  const host = { id: () => 'incident', async save() {}, async exchange(action, request) {
    assert.equal(request.incident_id, 'incident');
    actions.push(action);
    if (action === 'mesh_maintenance_result') { return { ...reply, task_epoch: epoch, result: 'done' }; }
    if (actions.length === 1) { return { ...reply, result_available: undefined }; }
    return reply;
  } };
  const supervisor = new SelfMaintenanceSupervisor(state, host);
  await supervisor.setEnabled(true);
  const row = await supervisor.incident({ diagnostic: 'node_connection', state: 'unreachable',
    pending_receipts: 1, data_version: 0 });
  await assert.rejects(supervisor.advance(original.session_id, row));
  assert.equal(row.state, 'unknown');
  await assert.rejects(supervisor.advance(original.session_id, row));
  assert.equal(row.state, 'accepted');
  assert.equal(row.task_epoch, 2);
  assert.equal(row.result, '');
  epoch = 2;
  await supervisor.advance(original.session_id, row);
  assert.deepEqual([row.state, row.result], ['finished', 'done']);
  assert.deepEqual(actions, ['mesh_maintenance_submit', 'mesh_maintenance_status', 'mesh_maintenance_result',
    'mesh_maintenance_status', 'mesh_maintenance_result']);
});

test('a late workspace check or connect after suspension starts no new foreground work', async () => {
  for (const suspendAt of ['workspace', 'connect']) {
    const calls = [];
    const native = { setForeground() {}, workCapabilities: () => ['capability'],
      setWorkspaceEnabled(enabled) { if (suspendAt === 'workspace') { assert.equal(enabled, false); } } };
    const Client = load('platform/WorkClient.ets', 'WorkClient', {
      NodeCredentialStore: class {}, TrustedRuntimeConfig: class { async load() { return null; } },
      PhoneWorkTransport: class { async request() {
        calls.push('workspace');
        if (suspendAt === 'workspace') { client.setForeground(false); }
        return { format: 'mesh-interactive-node/1', mesh_id: 'mesh', workspace: {
          format: 'amita-phone-workspace/1', enabled: true, capability_id: 'phone:workspace-files-v1', epoch: 1 } };
      } }, requireValue: assert.ok
    });
    const client = new Client({}, { ...native, snapshot: { node_id: 'phone' } }, () => {});
    const presence = state => ({ session: { network: { state, expires_at: 9999999999 } } });
    client.engine = {
      snapshot: { records: [], config: original, pending_control: null },
      async connect() { calls.push('connect'); client.setForeground(false); return presence('online'); },
      async control(online) { calls.push(online ? 'announce' : 'withdraw'); return presence('offline'); },
      async discover() { calls.push('discover'); }, async pull() { calls.push('pull'); return []; }
    };
    client.foreground = true;
    await client.tick();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(calls, suspendAt === 'workspace' ? ['workspace'] : ['workspace', 'connect', 'withdraw']);
    assert.equal(JSON.parse(client.status()).connection, 'suspended');
  }
});
