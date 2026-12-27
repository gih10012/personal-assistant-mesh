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
  client.sourceUrl = original.resource_url;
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
    f => { f.credential.expiresAt = 123; },
    f => { f.member = null; },
    f => { f.member.config.node_id = 'pad'; },
    f => { f.member.config.resource_url = 'https://other.example.test/phone/node'; },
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

test('a signed maintenance route preserves an interrupted incident when its original endpoint changes', async () => {
  const config = { ...original };
  const signed = { ...original, resource_url: 'https://signed.example.test/phone/node' };
  const calls = [];
  const state = freshSupervisor();
  state.enabled = true;
  const Client = load('selfmaintenance/SelfMaintenanceClient.ets', 'SelfMaintenanceClient', {
    SelfMaintenanceSupervisor, validateWorkConfig() {},
    util: { generateRandomUUID: () => 'incident' },
    UpdateDB: { async open() { return { async acquire() { return 'owner'; }, async release() {}, async close() {} }; } },
    NodeCredentialStore: class { async load() { return { nodeId: 'phone', scope: ['phone:maintenance'], token: 'synthetic' }; } },
    readWorkJournal: () => ({ node_id: 'phone', config: { ...config } }),
    TrustedRuntimeConfig: class { async load() { return { work: signed }; } },
    http: { RequestMethod: {}, HttpDataType: {}, createHttp: () => ({
      destroy() {},
      async request(url, options) {
        const request = JSON.parse(options.extraData);
        calls.push(request.action);
        assert.equal(request.arguments.incident_id, 'incident');
        assert.equal(url, signed.resource_url);
        if (calls.length === 1) { config.resource_url = 'https://other.example.test/phone/node'; }
        return { responseCode: 200, result: JSON.stringify({ ...reply, result_available: false }) };
      }
    }) }
  });
  const client = new Client({});
  client.open = async () => state;
  client.save = async () => {};
  const snapshot = { diagnostic: 'node_connection', state: 'unreachable', pending_receipts: 1, data_version: 0 };
  assert.equal((await client.runOnce(snapshot)).execution, 'unconfirmed');
  assert.equal(state.records[0].state, 'unknown');
  assert.equal((await client.runOnce(snapshot)).execution, 'finished');
  assert.equal(state.records.length, 1);
  assert.deepEqual(calls, ['mesh_maintenance_submit', 'mesh_maintenance_status']);
});

test('an interrupted callback closes the original observation and starts no further stage', async () => {
  for (const stopAt of ['screen', 'workspace', 'configuration', 'chat', 'results', 'sync', 'deadline']) {
    const events = [];
    let now = 1000;
    function stage(name) {
      events.push(name);
      if (name === stopAt) { supervisor.stop(); }
      if (name === 'workspace' && stopAt === 'deadline') { now += 110001; }
    }
    const Supervisor = load('maintenance/MaintenanceSupervisor.ets', 'MaintenanceSupervisor', {
      util: { generateRandomUUID: () => 'original-run' }, Date: { now: () => now },
      setTimeout: () => 1, clearTimeout() {}, maintenanceErrorCode: () => -1,
      MaintenanceApiError: class extends Error {},
      MaintenanceJournal: { async open() { return {
        async begin() {}, async finish(id, outcome, stopped) { events.push([id, outcome, stopped]); },
        async close() { events.push('closed'); }
      }; } },
      MaintenanceReceipt: class {
        stop() { this.stopped = true; }
        async report(_, id, phase) {
          if (phase === 'callback_end') { events.push([id, phase, this.stopped]); }
        }
      },
      ScheduledScreenProbe: class {
        async run() { stage('screen'); }
        stop() { if (stopAt === 'results') { throw new Error('native release failed'); } }
        async finish() { events.push('released'); }
      },
      ScheduledWorkspace: class { async run() { stage('workspace'); } stop() {} },
      UpdateDB: { async open() { return {
        async state() { stage('configuration'); return { trust: '{"enabled":true}', active: 1, pending: '' }; },
        async close() {}
      }; } },
      SelfMaintenanceClient: class { async isEnabled() { return false; } stop() {} },
      BackgroundChatDelivery: class { async drain() { stage('chat'); } stop() {} },
      BackgroundWorkResults: class { async reconcile() { stage('results'); } stop() { events.push('stop-results'); } },
      UpdateCoordinator: class { async syncSmall() { stage('sync'); } cancel() {} }
    });
    const supervisor = new Supervisor({});
    await assert.rejects(supervisor.runScheduled(), /maintenance_callback_stopped/);
    const order = ['screen', 'workspace', 'configuration', 'chat', 'results', 'sync'];
    const last = stopAt === 'deadline' ? 'workspace' : stopAt;
    const expected = order.slice(0, order.indexOf(last) + 1);
    if (stopAt === 'results') { expected.push('stop-results'); }
    assert.deepEqual(events, [...expected, ['original-run', 'stopped', true],
      ['original-run', 'callback_end', true], 'released', 'closed'], stopAt);
  }
});

test('callback end and delayed replies stay with the original member even during configuration changes', async () => {
  for (const changeAt of ['start', 'queue', 'route', 'response', 'end', 'not-configured']) {
    const originalBinding = JSON.stringify(['phone', original.session_id, original.mesh_id, original.authority_id]);
    let member = changeAt === 'not-configured' ? null : { node_id: original.node_id, config: { ...original } };
    const pending = new Map();
    const sent = [];
    function change(phase) {
      if (phase === changeAt) { member = { node_id: original.node_id, config: { ...original, session_id: 'new-session' } }; }
    }
    const journal = {
      async queueReport(binding, payload) { pending.set(payload, binding); change('queue'); },
      async pendingReports() { return []; },
      async confirmReport(_, payload) { pending.delete(payload); }
    };
    const Receipt = load('maintenance/MaintenanceReceipt.ets', 'MaintenanceReceipt', {
      readWorkJournal: () => structuredClone(member), validateWorkConfig() {},
      bundleManager: { BundleFlag: {}, getBundleInfoForSelfSync: () => ({ name: 'org.personalassistant.mesh', versionCode: 1 }) },
      NodeCredentialStore: class { async load() { return { nodeId: 'phone', scope: ['phone:node'], token: 'synthetic' }; } },
      TrustedRuntimeConfig: class { async load() { change('route'); return null; } },
      PhoneWorkTransport: class { async requestText(_, node, action, report) {
        sent.push(report);
        change('response');
        return JSON.stringify({ format: 'amita-phone-maintenance-observation/1', node_id: node,
          report, observed_at_ms: 100, live: false });
      } }
    });
    const receipt = new Receipt({});
    const report = (phase, finished, outcome) => receipt.report(journal, 'run', phase,
      100, finished, null, outcome, 0, Date.now() + 10000);
    change('start');
    await report('callback_start', null, 'started');
    change('end');
    change('not-configured');
    await report('callback_end', 200, 'stopped');
    if (changeAt === 'not-configured') {
      assert.equal(pending.size, 0);
      assert.equal(sent.length, 0);
      continue;
    }
    assert.deepEqual(sent.map(x => x.phase), ['end', 'response'].includes(changeAt) ? ['callback_start'] : [], changeAt);
    assert.deepEqual([...pending.keys()].map(x => JSON.parse(x).phase),
      changeAt === 'end' ? ['callback_end'] : ['callback_start', 'callback_end']);
    assert.ok([...pending.values()].every(binding => binding === originalBinding));
    assert.ok([...pending.keys()].every(x => JSON.parse(x).session_id === original.session_id));
  }
});

test('the real report transport fences a session change during Asset load and a credential swap in flight', async () => {
  for (const changeAt of ['asset', 'response', 'stable']) {
    const config = { ...original };
    const pkg = { name: 'org.personalassistant.mesh', versionCode: 1 };
    const token = { nodeId: 'phone', scope: ['phone:node'], token: 'synthetic' };
    const sent = [];
    const pending = new Set();
    const Transport = load('platform/PhoneWorkTransport.ets', 'PhoneWorkTransport', {
      requireValue: assert.ok, deviceInfo: { sdkApiVersion: 26 }, validateWorkConfig() {},
      http: { RequestMethod: {}, HttpDataType: {}, createHttp: () => ({
        async request(_, options) {
          const report = JSON.parse(options.extraData).arguments;
          sent.push(report);
          if (changeAt === 'response') { token.token = 'replacement'; }
          return { responseCode: 200, result: JSON.stringify({
            format: 'amita-phone-maintenance-observation/1', node_id: 'phone', report, observed_at_ms: 1, live: false
          }) };
        },
        destroy() {}
      }) }
    });
    const Receipt = load('maintenance/MaintenanceReceipt.ets', 'MaintenanceReceipt', {
      readWorkJournal: () => ({ node_id: 'phone', config: { ...config } }), validateWorkConfig() {},
      bundleManager: { BundleFlag: {}, getBundleInfoForSelfSync: () => pkg },
      NodeCredentialStore: class { async load() {
        if (changeAt === 'asset') { config.session_id = 'new-session'; }
        return { ...token };
      } },
      TrustedRuntimeConfig: class { async load() { return null; } },
      PhoneWorkTransport: Transport
    });
    const journal = {
      async queueReport(_, payload) { pending.add(payload); },
      async confirmReport(_, payload) { pending.delete(payload); },
      async pendingReports() { return []; }
    };
    const receipt = new Receipt({});
    const report = (phase, finished, outcome) => receipt.report(journal, 'original', phase,
      100, finished, null, outcome, 0, Date.now() + 10000);
    const start = report('callback_start', null, 'started');
    if (changeAt === 'asset') { await assert.rejects(start, /credential_required/); }
    else { await start; }
    pkg.versionCode++;
    const end = report('callback_end', 200, 'stopped');
    if (changeAt === 'response') { await assert.rejects(end, /credential_required/); }
    else { await end; }
    assert.equal(sent.length, changeAt === 'stable' ? 2 : changeAt === 'response' ? 1 : 0);
    assert.ok(sent.every(report => report.native_version_code === 1));
    assert.equal(pending.size, changeAt === 'stable' ? 0 : 2);
    assert.ok([...pending].every(payload => JSON.parse(payload).native_version_code === 1));
  }
});

test('local repair inspects only original receipts with a current node grant and stops after lost binding', async () => {
  for (const changeAt of ['before', 'scope', 'response', 'stop', 'stable']) {
    const f = fixture();
    f.credential.scope.push('phone:node');
    f.client.credential = structuredClone(f.credential);
    const row = { operation_id: 'operation', task_id: 'task', task_epoch: 2, capability_id: 'capability',
      receipt_id: 'receipt', state: 'unknown' };
    const work = { ...f.member, records: [row] };
    const updates = { async state() {
      if (changeAt === 'before') { f.credential.token = 'replacement'; }
      if (changeAt === 'scope') { f.credential.scope = ['phone:maintenance']; }
      return { lease: 'owner', active: 2 };
    } };
    const Actions = load('selfmaintenance/SafeRepairActions.ets', 'SafeRepairActions', {
      requireUpdate: assert.ok, validateWorkConfig() {}, util: { generateRandomUUID: () => 'inspect' },
      http: { RequestMethod: {}, HttpDataType: {}, createHttp: () => ({
        async request(_, options) {
          f.requests++;
          const payload = JSON.parse(options.extraData);
          assert.equal(payload.arguments.provider.action, 'inspect');
          assert.equal(payload.arguments.provider.arguments.operation_id, row.operation_id);
          if (changeAt === 'response') { f.member.config = null; }
          if (changeAt === 'stop') { actions.stop(); }
          return { responseCode: 200, result: JSON.stringify({ format: 'mesh-interactive-node/1', mesh_id: 'mesh',
            provider: { ...row, dispatch: [{ ...row, provider: 'node:phone' }] } }) };
        },
        destroy() { f.closed++; }
      }) }
    });
    const actions = new Actions({}, updates, 'owner', work, f.client.credential, () => 5000,
      () => true, scope => f.client.checkBinding(original.session_id, scope));
    const check = actions.observe({ action: 'observe_receipts' }, {});
    if (changeAt === 'stable') { assert.equal((await check).observed_receipts, 1); }
    else { await assert.rejects(check, /scope_required|budget_or_stop/); }
    assert.equal(f.requests, ['before', 'scope'].includes(changeAt) ? 0 : 1);
    assert.equal(f.closed, f.requests);
    assert.equal(row.state, 'unknown');
  }
});
