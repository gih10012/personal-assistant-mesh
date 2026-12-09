import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { registerHooks, stripTypeScriptTypes } from 'node:module';
import test from 'node:test';
import { requireValue } from '../entry/src/main/ets/core/Protocol.ts';

registerHooks({ resolve(specifier, context, next) {
  return next(specifier === './Protocol' ? './Protocol.ts' : specifier, context);
} });
const work = await import('../entry/src/main/ets/core/WorkProtocol.ts');
const source = readFileSync(new URL('../entry/src/main/ets/maintenance/ScheduledScreenProbe.ets', import.meta.url),
  'utf8').replace(/^import[\s\S]*?;\r?\n/gm, '').replace(/^export /gm, '');
const body = value => {
  const raw = JSON.stringify(value);
  return { bytes: Buffer.byteLength(raw), sha256: createHash('sha256').update(raw).digest('hex'),
    base64: Buffer.from(raw).toString('base64') };
};

function fixture({ loseStart = false, loseResult = false, waitForStop = false, paused = false } = {}) {
  const format = 'amita-phone-screen-start-probe/1';
  const operation = 'original-operation';
  const session = 'harmony-control-original';
  const node = 'original-node';
  const capability = node + ':ui-control-v1';
  const input = body({ command: 'screen_capture_start_probe', format, timeout_ms: 10000 });
  const task = 'original-task';
  const taskEpoch = 7;
  const request = { format, operation_id: operation, session_id: session, task_id: task, task_epoch: taskEpoch,
    capability_id: capability, expires_at: 1120, window_id: null, window_open: false };
  const config = { format: 'mesh-phone-client/1', resource_url: 'https://mesh.example.test/phone/node', mesh_id: 'mesh',
    authority_id: 'source', node_id: node, session_id: 'main-foreground-session' };
  const selection = { capability_id: capability, epoch: 1, action: 'inspect',
    scope: { operation_id: operation, session_id: session, task_id: task, task_epoch: taskEpoch,
      purpose: 'screen_capture_start_probe', input_sha256: input.sha256 }, workload: { input } };
  let remote = { operation_id: operation, task_id: task, task_epoch: taskEpoch, capability_id: capability,
    provider: 'node:' + node, state: 'pending', epoch: 1, receipt_id: null, selection, deadline: 1030 };
  let now = 1000000;
  let sequence = 0;
  let saved = null;
  let closePending = false;
  let window = null;
  let windowOpen = false;
  let executions = 0;
  let resultReads = 0;
  let nativeFinished = false;
  let cleanup;
  let began;
  const nativeBegan = new Promise(resolve => { began = resolve; });
  const events = [];
  const reports = [];
  const fullResult = { format, state: waitForStop ? 'canceled' : 'started', start_code: 0,
    state_code: waitForStop ? null : 0, stop_code: 0, release_code: 0 };
  const base = fields => ({ format: 'mesh-interactive-node/1', mesh_id: 'mesh', ...fields });
  const bound = args => {
    assert.equal(args.session_id, session);
    assert.deepEqual(args.background_probe, { operation_id: operation, window_id: window });
  };
  class Transport {
    stopped = false;
    stop() { this.stopped = true; }
    async request(trusted, id, action, args) {
      assert.equal(this.stopped, false);
      assert.deepEqual(trusted, { ...config, session_id: session });
      assert.equal(id, node);
      if (action === 'mesh_screen_probe_pending') {
        assert.deepEqual(args, { session_id: session });
        return base({ probes: window === null ? [request] : [] });
      }
      if (action === 'mesh_screen_probe_window') {
        events.push(args);
        assert.equal(args.session_id, session);
        assert.equal(args.operation_id, operation);
        assert.equal(args.window_id, saved.window_id);
        if (args.event === 'onWorkStop') {
          assert.equal(closePending, true);
          windowOpen = false;
        } else {
          assert.equal(args.event, 'onWorkStart');
          assert.equal(window, null);
          assert.equal(saved.snapshot.records.length, 0);
          windowOpen = true;
        }
        window = args.window_id;
        return base({ probe: { ...request, window_id: window, window_open: windowOpen, window_expires_at: 1030 } });
      }
      bound(args);
      if (action === 'mesh_work_pull') {
        assert.equal(windowOpen, true);
        return base({ dispatch: remote.state === 'pending' ? [remote] : [] });
      }
      assert.equal(action, 'mesh_work_report');
      const command = args.provider;
      reports.push(structuredClone(args));
      assert.equal(command.arguments.operation_id, operation);
      assert.equal(command.arguments.capability_id, capability);
      if (command.action === 'inspect') {
        return base({ provider: { operation_id: operation, task_id: task, task_epoch: taskEpoch,
          plan: { selections: [selection] }, dispatch: [remote] } });
      }
      assert.equal(args.report_id, saved.snapshot.records[0].receipt_id + ':' + command.action);
      if (command.action === 'accept') {
        assert.equal(windowOpen, true);
        remote = { ...remote, state: 'accepted', epoch: 2, receipt_id: command.arguments.receipt_id };
      } else if (command.action === 'start') {
        assert.equal(windowOpen, true);
        remote = { ...remote, state: 'running', epoch: 3 };
        if (loseStart) { throw new Error('start acknowledgement lost'); }
        return base({ provider: { ...remote, execute_once: true } });
      } else if (command.action === 'unknown') {
        remote = { ...remote, state: 'unknown', epoch: 4 };
      } else if (command.action === 'result') {
        assert.equal(command.arguments.receipt_id, remote.receipt_id);
        assert.deepEqual(command.arguments.result, body(fullResult));
        if (loseResult) {
          loseResult = false;
          throw new Error('result acknowledgement lost');
        }
        return base({ provider: { result_reference: 'phone-result:' + body(fullResult).sha256, ...body(fullResult) } });
      } else {
        assert.equal(command.action, 'settle');
        assert.equal(command.arguments.evidence.invocation_nonce, saved.snapshot.records[0].invocation_nonce);
        assert.equal(command.arguments.evidence.resource_quiescent, true);
        remote = { ...remote, state: 'completed', epoch: remote.epoch + 1,
          settlement: { outcome: 'completed', evidence: command.arguments.evidence } };
      }
      return base({ provider: remote });
    }
  }
  const journal = {
    async beginScreenProbe(_, receipt) { assert.equal(saved, null); saved = structuredClone(receipt); },
    async saveScreenProbe(receipt) { assert.equal(receipt.window_id, saved.window_id); saved = structuredClone(receipt); },
    async pendingScreenProbe(_, exclude) {
      return saved === null || saved.operation_id === exclude ? null :
        { receipt: structuredClone(saved), close_pending: closePending };
    },
    async checkScreenProbe(id) { assert.equal(id, operation); },
    async closeScreenProbe(id, pending) { assert.equal(id, operation); closePending = pending; }
  };
  const stubs = {
    ...work, requireValue, util: { generateRandomUUID: () => 'id-' + ++sequence },
    Date: { now: () => now }, PhoneWorkTransport: Transport, NodeCredentialStore: class {},
    TrustedRuntimeConfig: class { async load() { return null; } },
    freshControlPreferences: (_, name) => ({ getSync: () => name === 'amita_screen_share_runtime_v1' ? String(paused) :
      JSON.stringify(name === 'mesh_work_v1' ?
      { node_id: node, config } : { format: 'amita-phone-control-runtime-identity/1', node_id: node, control_session_id: session }) }),
    controlBlob: async result => body(result),
    NativeScreenStartProbe: class {
      async start(originalSession, originalOperation, expiry, authorized) {
        assert.equal(originalSession, session);
        assert.equal(originalOperation, operation);
        assert.equal(expiry, 1030000);
        assert.equal(authorized(), true);
        assert.equal(saved.snapshot.records[0].state, 'attempted');
        assert.equal(saved.snapshot.records[0].receipt_id, remote.receipt_id);
        assert.ok(saved.snapshot.records[0].invocation_nonce);
        executions++;
        began();
        if (waitForStop) {
          await new Promise(resolve => { cleanup = resolve; });
          assert.equal(authorized(), false);
        }
        nativeFinished = true;
        return fullResult;
      }
      stop() { cleanup?.(); }
      read(originalSession, originalOperation) {
        assert.equal(originalSession, session);
        assert.equal(originalOperation, operation);
        assert.equal(nativeFinished, true);
        resultReads++;
        return fullResult;
      }
    }
  };
  const Probe = new Function(...Object.keys(stubs), stripTypeScriptTypes(source) +
    '\nreturn ScheduledScreenProbe;')(...Object.values(stubs));
  return { create: () => new Probe({}, journal), advance: () => { now = 1040000; windowOpen = false; },
    get executions() { return executions; }, get saved() { return saved; }, get resultReads() { return resultReads; },
    nativeBegan, reports, events };
}

test('the existing phone reception pause prevents a new consent request', async () => {
  const f = fixture({ paused: true });
  await f.create().run();
  assert.equal(f.saved, null);
  assert.equal(f.executions, 0);
  assert.equal(f.events.length, 0);
});

test('the original attempted receipt retains only the native state result and reconciles after expiry', async () => {
  const f = fixture({ loseResult: true });
  await f.create().run();
  assert.equal(f.executions, 1);
  assert.equal(f.saved.snapshot.records[0].state, 'result_pending');
  f.advance();
  await f.create().run();
  assert.equal(f.saved.snapshot.records[0].state, 'settled');
  assert.equal(f.executions, 1);
  assert.equal(f.resultReads, 0);
  assert.equal(f.events.length, 1);
  const resultReports = f.reports.filter(report => report.provider.action === 'result');
  assert.equal(resultReports.length, 2);
  assert.deepEqual(resultReports[0], resultReports[1]);
});

test('a lost start acknowledgement remains unknown without invoking or retrying native start', async () => {
  const f = fixture({ loseStart: true });
  await f.create().run();
  f.advance();
  await f.create().run();
  assert.equal(f.saved.snapshot.records[0].state, 'unknown');
  assert.equal(f.saved.snapshot.records[0].last_remote_state, 'unknown');
  assert.equal(f.events.length, 1);
  assert.equal(f.executions, 0);
  assert.equal(f.resultReads, 0);
  assert.equal(f.reports.filter(report => report.provider.action === 'start').length, 1);
});

test('onWorkStop cancels the original consent attempt and closes its original window', async () => {
  const f = fixture({ waitForStop: true });
  const probe = f.create();
  const callback = probe.run();
  await f.nativeBegan;
  probe.stop(true);
  await callback;
  await probe.finish();
  assert.equal(f.events.length, 2);
  assert.deepEqual(f.events[1], { ...f.events[0], event: 'onWorkStop' });
  assert.equal(f.saved.snapshot.records[0].state, 'result_pending');
  f.advance();
  await f.create().run();
  assert.equal(f.saved.snapshot.records[0].state, 'settled');
  assert.equal(f.executions, 1);
});
