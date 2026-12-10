import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import test from 'node:test';

test('concurrent restores reuse the same work and preserve it for an enrolled member', async () => {
  const source = readFileSync(new URL('../entry/src/main/ets/background/Schedule.ets', import.meta.url), 'utf8')
    .replace(/^import.*\n/gm, '').replace(/^export /gm, '');
  let registered = null, enrolled = true, updates = false, starts = 0, stops = 0;
  const states = [];
  const schedule = {
    NetworkType: { NETWORK_TYPE_ANY: 1 },
    BatteryStatus: { BATTERY_STATUS_OKAY: 1 },
    StorageRequest: { STORAGE_LEVEL_OKAY: 1 },
    async obtainAllWorks() { return registered ? [registered] : []; },
    startWork(work) { assert.equal(registered, null); starts++; registered = work; },
    stopWork(work, remove) { assert.equal(work.workId, registered.workId); assert.equal(remove, true); stops++; registered = null; }
  };
  const db = { async open() {
    return { async state() { return { trust: JSON.stringify({ enabled: updates }) }; },
      async scheduled(value) { states.push(value); }, async close() {} };
  } };
  const load = new Function('workScheduler', 'UpdateDB', 'workspaceScheduled', 'SelfMaintenanceClient',
    stripTypeScriptTypes(source) + '\nreturn scheduleUpdates;');
  const reconcile = load(schedule, db, () => enrolled, class { async isEnabled() { return false; } });
  await Promise.all([reconcile({}), reconcile({}), reconcile({})]);
  assert.equal(starts, 1);
  assert.equal(registered.workId, 3101);
  assert.equal(registered.isPersisted, true);
  assert.deepEqual(states, [true, true, true]);
  enrolled = false;
  updates = true;
  await reconcile({});
  assert.equal(stops, 0);
  updates = false;
  await Promise.all([reconcile({}), reconcile({})]);
  assert.equal(stops, 1);
  assert.equal(registered, null);
});
