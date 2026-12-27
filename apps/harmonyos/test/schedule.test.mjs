import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import test from 'node:test';

test('concurrent restores reuse the same work and preserve it for an enrolled member', async () => {
  const source = readFileSync(new URL('../entry/src/main/ets/background/Schedule.ets', import.meta.url), 'utf8')
    .replace(/^import.*\n/gm, '').replace(/^export /gm, '');
  let registered = null, enrolled = true, updates = false, starts = 0, stops = 0;
  const states = [], events = [];
  let dropped = false, failed = false;
  const schedule = {
    NetworkType: { NETWORK_TYPE_ANY: 1 },
    BatteryStatus: { BATTERY_STATUS_OKAY: 1 },
    StorageRequest: { STORAGE_LEVEL_OKAY: 1 },
    async obtainAllWorks() {
      if (failed) { throw Object.assign(new Error('private sdk text'), { code: 9900001 }); }
      return registered && !dropped ? [registered] : [];
    },
    startWork(work) { assert.equal(registered, null); starts++; registered = work; },
    stopWork(work, remove) { assert.equal(work.workId, registered.workId); assert.equal(remove, true); stops++; registered = null; }
  };
  const db = { async open() {
    return { async state() { return { trust: JSON.stringify({ enabled: updates }) }; },
      async scheduled(value) { states.push(value); }, async close() {} };
  } };
  const load = new Function('workScheduler', 'UpdateDB', 'workspaceScheduled', 'SelfMaintenanceClient', 'MaintenanceReceipt', 'maintenanceErrorCode',
    stripTypeScriptTypes(source) + '\nreturn scheduleUpdates;');
  const reconcile = load(schedule, db, () => enrolled, class { async isEnabled() { return false; } },
    { async registration(_, started, outcome, code) { events.push([outcome, code]); } }, error => error.code ?? -1);
  await Promise.all([reconcile({}), reconcile({}), reconcile({})]);
  assert.equal(starts, 1);
  assert.equal(registered.workId, 3101);
  assert.equal(registered.isPersisted, true);
  assert.deepEqual(states, [true, true, true]);
  assert.deepEqual(events.at(-1), ['registered', 0]);
  const full = registered;
  registered = { workId: full.workId, bundleName: full.bundleName, abilityName: full.abilityName };
  await reconcile({});
  assert.deepEqual(events.at(-1), ['registered', -2]);
  registered.isRepeat = false;
  await reconcile({});
  assert.deepEqual(events.at(-1), ['registered', -3]);
  registered = { ...full, repeatCycleTime: full.repeatCycleTime * 2 };
  await reconcile({});
  assert.deepEqual(events.at(-1), ['registered', -3]);
  assert.ok(states.every(Boolean));
  assert.equal(starts, 1);
  registered = full;
  enrolled = false;
  updates = true;
  await reconcile({});
  assert.equal(stops, 0);
  updates = false;
  await Promise.all([reconcile({}), reconcile({})]);
  assert.equal(stops, 1);
  assert.equal(registered, null);
  assert.equal(events[0][0], 'registered');
  assert.equal(events.at(-1)[0], 'disabled');
  enrolled = true;
  dropped = true;
  await assert.rejects(reconcile({}), /update_system_schedule_unavailable/);
  assert.equal(states.at(-1), false);
  assert.deepEqual(events.at(-1), ['registration_unconfirmed', -1]);
  failed = true;
  await assert.rejects(reconcile({}), /update_system_schedule_unavailable/);
  assert.deepEqual(events.at(-1), ['registration_unconfirmed', 9900001]);
  // The scheduler still owns this exact registration despite the failed read.
  const surviving = registered;
  assert.equal(surviving.workId, full.workId);
  assert.equal(surviving.bundleName, full.bundleName);
  assert.equal(surviving.abilityName, full.abilityName);
  const mutations = [starts, stops];
  failed = false;
  dropped = false;
  await reconcile({});
  assert.equal(registered, surviving);
  assert.deepEqual([starts, stops], mutations);
  assert.equal(states.at(-1), true);
  assert.deepEqual(events.at(-1), ['registered', 0]);
});
