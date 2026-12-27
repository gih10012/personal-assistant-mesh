import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { registerHooks, stripTypeScriptTypes } from 'node:module';
import test from 'node:test';
import { DatabaseSync } from 'node:sqlite';
import { requireValue } from '../entry/src/main/ets/core/Protocol.ts';

registerHooks({ resolve(specifier, context, next) {
  return next(specifier === './Protocol' ? './Protocol.ts' : specifier, context);
} });
const work = await import('../entry/src/main/ets/core/WorkProtocol.ts');

function load(file, name, host) {
  const source = readFileSync(new URL('../entry/src/main/ets/' + file, import.meta.url), 'utf8')
    .replace(/^import[\s\S]*?;\r?\n/gm, '').replace(/^export (default )?/gm, '');
  return new Function(...Object.keys(host), stripTypeScriptTypes(source) + `\nreturn ${name};`)(...Object.values(host));
}

test('system callback settles the new workspace write and leaves a foreground unknown operation fenced', async () => {
  const node = 'scheduled-phone';
  const cap = node + ':workspace-files-v1';
  const session = node + ':workspace-scheduled-v1';
  const original = { format: 'mesh-phone-client/1', resource_url: 'https://mesh.example.test/phone/node',
    node_id: node, session_id: 'original-owner-session', mesh_id: 'mesh', authority_id: 'authority' };
  const blob = body => ({ bytes: Buffer.byteLength(body), base64: Buffer.from(body).toString('base64'),
    sha256: createHash('sha256').update(body).digest('hex') });
  const path = 'inbox.txt';
  const dispatch = { operation_id: 'scheduled-original', capability_id: cap, provider: 'node:' + node,
    state: 'pending', epoch: 1, receipt_id: null, task_id: 'task', task_epoch: 7, deadline: 1090,
    selection: { capability_id: cap, epoch: 1, action: 'file.write.workspace',
      scope: { task_id: 'task', task_epoch: 7, path }, workload: { input: blob('assigned'), path } } };
  const fenced = { ...dispatch, operation_id: 'foreground-unconfirmed' };
  const foreground = work.freshWorkSnapshot(node);
  foreground.config = original;
  foreground.records.push({ operation_id: fenced.operation_id, capability_id: cap, state: 'unknown',
    task_id: 'task', task_epoch: 7, receipt_id: 'original-foreground-receipt' });
  const expectedForeground = structuredClone(foreground);
  let remote = structuredClone(dispatch);
  let scheduled = null;
  let locked = false;
  let now = 1000000;
  let sequence = 0;
  let executions = 0;
  let localRun, early;
  let finish;
  const done = new Promise(resolve => { finish = resolve; });
  const base = fields => ({ format: 'mesh-interactive-node/1', mesh_id: 'mesh', ...fields });
  const presence = [];
  const result = blob('write verified');
  class Transport {
    stop() {}
    async request(_config, nodeId, action, args) {
      assert.equal(nodeId, node);
      if (action === 'mesh_phone_workspace_status') {
        assert.equal(args.session_id, original.session_id);
        return base({ workspace: { format: 'amita-phone-workspace/1', enabled: true, capability_id: cap, epoch: 1 } });
      }
      assert.equal(args.session_id, session);
      if (action === 'mesh_connect' || action === 'mesh_node_update') {
        presence.push(args);
        assert.deepEqual(args.capabilities, args.online ? [cap] : []);
        return base({ session: { session_id: session, node_id: node, network: {
          state: args.online ? 'online' : 'offline', expires_at: now / 1000 + 30 } } });
      }
      if (action === 'mesh_work_pull') {
        return base({ dispatch: [fenced, ...(remote.state === 'pending' ? [dispatch] : [])] });
      }
      assert.equal(action, 'mesh_work_report');
      const command = args.provider;
      assert.equal(command.arguments.operation_id, dispatch.operation_id);
      if (command.action === 'inspect') {
        return base({ provider: { operation_id: dispatch.operation_id, task_id: dispatch.task_id, task_epoch: 7,
          plan: { selections: [dispatch.selection] }, dispatch: [remote] } });
      }
      assert.equal(args.report_id, command.arguments.receipt_id + ':' + command.action);
      if (command.action === 'accept') {
        remote = { ...remote, state: 'accepted', epoch: 2, receipt_id: command.arguments.receipt_id };
      } else if (command.action === 'start') {
        remote = { ...remote, state: 'running', epoch: 3, execute_once: true };
      } else if (command.action === 'result') {
        assert.deepEqual(command.arguments.result, result);
        return base({ provider: { result_reference: 'phone-result:' + result.sha256, ...result } });
      } else {
        assert.equal(command.action, 'settle');
        assert.equal(command.arguments.evidence.invocation_nonce, scheduled.records[0].invocation_nonce);
        remote = { ...remote, state: 'completed', epoch: 4,
          settlement: { outcome: 'completed', evidence: command.arguments.evidence } };
      }
      return base({ provider: remote });
    }
  }
  const util = { generateRandomUUID: () => 'sequence-' + ++sequence };
  const timer = (callback, delay) => {
    if (delay < 10000) { now += delay; callback(); }
    return ++sequence;
  };
  const ScheduledWorkspace = load('maintenance/ScheduledWorkspace.ets', 'ScheduledWorkspace', {
    ...work, requireValue, util, PhoneWorkTransport: Transport, Date: { now: () => now }, setTimeout: timer,
    NodeCredentialStore: class {}, TrustedRuntimeConfig: class { async load() { return null; } },
    WORKSPACE_PERMISSION: 'owner-workspace-v1',
    readWorkJournal: (_, background) => structuredClone(background ? scheduled : foreground),
    saveWorkJournal: (_, background, value) => { assert.equal(background, true); scheduled = structuredClone(value); },
    tryWorkspaceWorkLock: () => { assert.equal(locked, false); locked = true; return 4; },
    releaseWorkspaceWorkLock: fd => { assert.equal(fd, 4); locked = false; },
    ownsWork: (snapshot, incoming) => snapshot.records.some(row => row.operation_id === incoming.operation_id &&
      row.capability_id === incoming.capability_id),
    executeWorkspaceFiles: async (_, id, value, allowed) => {
      assert.equal(locked, true); assert.equal(id, node); assert.equal(allowed(), true);
      assert.equal(value.selection.workload.path, path);
      assert.equal(scheduled.records[0].state, 'attempted');
      assert.equal(scheduled.records[0].receipt_id, remote.receipt_id);
      executions++;
      return result;
    }
  });
  const MaintenanceSupervisor = load('maintenance/MaintenanceSupervisor.ets', 'MaintenanceSupervisor', {
    util, ScheduledWorkspace, setTimeout: timer, clearTimeout: () => {}, Date: { now: () => now },
    ScheduledScreenProbe: class { async run() {} async finish() {} },
    MaintenanceJournal: { open: async () => ({ begin: async (_, trigger) => assert.equal(trigger, 'system_work_scheduler'),
      finish: async (id, outcome) => { localRun = { id, outcome }; }, close: async () => {} }) },
    UpdateDB: { open: async () => ({ state: async () => ({ trust: '', active: 0, pending: '' }), close: async () => {} }) },
    SelfMaintenanceClient: class { async isEnabled() { return false; } },
    MaintenanceReceipt: class {
      async report(_, id, phase, started, finished, version, outcome) {
        if (phase === 'callback_start') {
          early = { id, started, finished, version, outcome, executions };
          return;
        }
        finish({ id, started, finished, version, outcome });
      }
    }
  });
  const Callback = load('maintenance/AmitaMaintenanceWork.ets', 'AmitaMaintenanceWork', {
    WorkSchedulerExtensionAbility: class { context = {}; }, UPDATE_WORK_ID: 3101, MaintenanceSupervisor
  });
  const extension = new Callback();
  extension.onWorkStart({ workId: 3101 });
  const reported = await done;
  assert.deepEqual(early, { id: reported.id, started: reported.started, finished: null, version: null,
    outcome: 'started', executions: 0 });
  assert.equal(reported.outcome, 'workspace_original_receipt_confirmed');
  assert.deepEqual(localRun, { id: reported.id, outcome: reported.outcome });
  assert.equal(reported.started, 1000000);
  assert.equal(reported.finished, now);
  assert.equal(reported.version, 0);
  assert.equal(locked, false);
  assert.equal(executions, 1);
  assert.equal(remote.state, 'completed');
  assert.equal(scheduled.records[0].receipt_id, remote.receipt_id);
  assert.deepEqual(foreground, expectedForeground);
  assert.deepEqual(presence.map(item => item.online), [true, false]);
});

test('failed and stopped callbacks recover only their original observations on the next registration', async () => {
  const config = { format: 'mesh-phone-client/1', resource_url: 'https://mesh.example.test/phone/node',
    node_id: 'device', session_id: 'original', mesh_id: 'mesh', authority_id: 'authority' };
  const pkg = { name: 'org.personalassistant.mesh', versionCode: 100 };
  const pending = new Map(), sent = [];
  let sequence = 0;
  const util = { generateRandomUUID: () => 'run-' + ++sequence };
  const journal = {
    async begin() {}, async finish() {}, async close() {},
    async queueReport(binding, payload) { pending.set(payload, binding); },
    async pendingReports(binding, current) {
      return [...pending.keys()].filter(payload => pending.get(payload) === binding && payload !== current);
    },
    async advanceReport() {},
    async confirmReport(binding, payload) { assert.equal(pending.get(payload), binding); pending.delete(payload); }
  };
  const MaintenanceJournal = { async open() { return journal; } };
  const MaintenanceReceipt = load('maintenance/MaintenanceReceipt.ets', 'MaintenanceReceipt', {
    ...work, util, MaintenanceJournal, readWorkJournal: () => ({ node_id: config.node_id, config }),
    bundleManager: { BundleFlag: {}, getBundleInfoForSelfSync: () => pkg },
    NodeCredentialStore: class { async load() { return { nodeId: 'device', scope: ['phone:node'], token: 'synthetic' }; } },
    TrustedRuntimeConfig: class { async load() { return null; } },
    PhoneWorkTransport: class {
      stop() {}
      async requestText(_, node, action, report) {
        sent.push({ node, action, report });
        const result = { format: 'amita-phone-maintenance-observation/1', node_id: node, report,
          observed_at_ms: Date.now(), live: false };
        if (report.outcome === 'callback_failed' && pkg.versionCode === 100) {
          result.report = { ...report, outcome: 'check_finished' };
        }
        return JSON.stringify(result);
      }
    }
  });
  let interrupt;
  const Supervisor = load('maintenance/MaintenanceSupervisor.ets', 'MaintenanceSupervisor', {
    util, MaintenanceJournal, MaintenanceReceipt, maintenanceErrorCode: error => error.code ?? -1,
    MaintenanceApiError: class extends Error {},
    ScheduledScreenProbe: class { async run() { interrupt?.(); } stop() {} async finish() {} },
    ScheduledWorkspace: class { async run() { return 'workspace_window_checked'; } },
    UpdateDB: { async open() { throw Object.assign(new Error('private'), { code: 235 }); } }
  });
  await assert.rejects(new Supervisor({}).runScheduled());
  assert.deepEqual(sent.map(x => x.report.outcome), ['started', 'callback_failed']);
  assert.equal(sent[1].report.error_code, 235);
  assert.equal(pending.size, 1);
  const supervisor = new Supervisor({});
  interrupt = () => supervisor.stop();
  await assert.rejects(supervisor.runScheduled(), /maintenance_callback_stopped/);
  assert.deepEqual(sent.map(x => x.report.outcome), ['started', 'callback_failed', 'started']);
  assert.equal(pending.size, 2);
  pkg.versionCode = 101;
  config.session_id = 'other';
  await MaintenanceReceipt.registration({}, Date.now(), 'registered', 0);
  assert.equal(pending.size, 2);
  config.session_id = 'original';
  await MaintenanceReceipt.registration({}, Date.now(), 'registered', 0);
  assert.equal(pending.size, 0);
  assert.deepEqual(sent.at(-2), sent[1]);
  assert.equal(sent.at(-1).report.outcome, 'stopped');
  assert.equal(sent.at(-1).report.run_id, sent[2].report.run_id);
  assert.equal(sent.at(-1).report.native_version_code, 100);
  assert.ok(sent.every(x => x.node === 'device' && x.action === 'mesh_phone_maintenance_observe'));
});

test('two failed reports rotate across windows without changing or blocking the next original', async () => {
  const disk = new DatabaseSync(':memory:');
  const db = {
    async executeSql(sql, values = []) { disk.prepare(sql).run(...values); },
    async querySql(sql, values) {
      const rows = disk.prepare(sql).all(...values);
      let i = -1;
      return { goToNextRow: () => ++i < rows.length, getString: n => Object.values(rows[i])[n], close() {} };
    },
    async close() {}
  };
  const Journal = load('maintenance/MaintenanceJournal.ets', 'MaintenanceJournal', {
    relationalStore: { SecurityLevel: { S2: 2 }, async getRdbStore() { return db; } }
  });
  const Receipt = load('maintenance/MaintenanceReceipt.ets', 'MaintenanceReceipt', {
    PhoneWorkTransport: class {}, NodeCredentialStore: class {}, readWorkJournal: () => null
  });
  const originals = ['first', 'second', 'third'].map(run_id =>
    JSON.stringify({ run_id, phase: 'callback_start', native_version_code: 1000020, session_id: 'original' }));
  const sent = [];
  const retry = new Receipt({});
  retry.send = async (_, event) => {
    sent.push(JSON.stringify(event));
    if (event.run_id !== 'third') { throw new Error('unconfirmed'); }
    return true;
  };
  try {
    // Simulate the previous schema with pending reports already stored.
    disk.exec('CREATE TABLE maintenance_reports (binding TEXT NOT NULL, payload TEXT PRIMARY KEY, created INTEGER NOT NULL)');
    for (const payload of originals) {
      disk.prepare('INSERT INTO maintenance_reports VALUES(?,?,?)').run('device', payload, Date.now());
    }
    const journal = await Journal.open({});
    await journal.queueReport('device', 'current');
    await journal.queueReport('other', 'foreign');
    await retry.recover(journal, 'device', 'current', {}, Date.now() + 10000);
    assert.deepEqual(sent, originals.slice(0, 2));
    await journal.close();
    const reopened = await Journal.open({});
    await retry.recover(reopened, 'device', 'current', {}, Date.now() + 10000);
    assert.deepEqual(sent, [...originals, originals[0]]);
    assert.deepEqual(disk.prepare('SELECT payload FROM maintenance_reports ORDER BY rowid').all().map(x => x.payload),
      [...originals.slice(0, 2), 'current', 'foreign']);
  } finally { disk.close(); }
});
