import { common } from '@kit.AbilityKit';
import { workScheduler } from '@kit.BackgroundTasksKit';
import { MaintenanceReceipt } from '../maintenance/MaintenanceReceipt';
import { maintenanceErrorCode } from '../maintenance/MaintenanceError';
import { workspaceScheduled } from '../platform/WorkspaceWorkJournal';
import { SelfMaintenanceClient } from '../selfmaintenance/SelfMaintenanceClient';
import { UpdateTrust } from '../update/Manifest';
import { UpdateDB } from '../update/UpdateDB';

export const UPDATE_WORK_ID: number = 3101;
let reconciliation: Promise<void> = Promise.resolve();
export function updateWork(): workScheduler.WorkInfo {
  return { workId: UPDATE_WORK_ID, bundleName: 'org.personalassistant.mesh', abilityName: 'AmitaUpdateWork',
    isPersisted: true, networkType: workScheduler.NetworkType.NETWORK_TYPE_ANY,
    batteryStatus: workScheduler.BatteryStatus.BATTERY_STATUS_OKAY,
    storageRequest: workScheduler.StorageRequest.STORAGE_LEVEL_OKAY,
    isRepeat: true, repeatCycleTime: 4 * 60 * 60 * 1000 };
}
// All callers reconcile the same job from current persisted configuration.
// An update setting read before an enrollment write cannot remove its job.
export function scheduleUpdates(context: common.Context): Promise<void> {
  const result: Promise<void> = reconciliation.then((): Promise<void> => reconcile(context));
  reconciliation = result.catch((): void => {});
  return result;
}
// These diagnostics only apply to the registered outcome. An absent optional
// field cannot erase a confirmed identity or justify replacing a running job.
function parameterCode(work: workScheduler.WorkInfo, job: workScheduler.WorkInfo): number {
  if ((work.isPersisted !== undefined && work.isPersisted !== job.isPersisted) ||
      (work.isRepeat !== undefined && work.isRepeat !== job.isRepeat) ||
      (work.repeatCycleTime !== undefined && work.repeatCycleTime !== job.repeatCycleTime) ||
      (work.networkType !== undefined && work.networkType !== job.networkType) ||
      (work.batteryStatus !== undefined && work.batteryStatus !== job.batteryStatus) ||
      (work.storageRequest !== undefined && work.storageRequest !== job.storageRequest)) { return -3; }
  if (work.isPersisted === undefined || work.isRepeat === undefined || work.repeatCycleTime === undefined ||
      work.networkType === undefined || work.batteryStatus === undefined || work.storageRequest === undefined) { return -2; }
  return 0;
}

async function registered(job: workScheduler.WorkInfo): Promise<workScheduler.WorkInfo | null> {
  const works: workScheduler.WorkInfo[] = await workScheduler.obtainAllWorks();
  for (const work of works) {
    if (work.workId !== job.workId) { continue; }
    if (work.bundleName !== job.bundleName || work.abilityName !== job.abilityName) {
      throw new Error('update_system_schedule_identity_mismatch');
    }
    return work;
  }
  return null;
}

async function reconcile(context: common.Context): Promise<void> {
  const started = Date.now();
  let db: UpdateDB | null = null;
  let outcome = 'registration_unconfirmed';
  let code = 0;
  try {
    db = await UpdateDB.open(context);
    const state = await db.state();
    const updates: boolean = state.trust.length > 0 && (JSON.parse(state.trust) as UpdateTrust).enabled;
    const enrolled: boolean = workspaceScheduled(context);
    const enabled: boolean = updates || enrolled || await new SelfMaintenanceClient(context).isEnabled();
    const job = updateWork();
    let actual = await registered(job);
    if (enabled !== (actual !== null)) {
      if (enabled) { workScheduler.startWork(job); }
      else { workScheduler.stopWork(job, true); }
      actual = await registered(job);
      if (enabled !== (actual !== null)) { throw new Error('update_system_schedule_readback_failed'); }
    }
    await db.scheduled(enabled);
    if (actual !== null) { code = parameterCode(actual, job); }
    outcome = enabled ? 'registered' : 'disabled';
  } catch (error) {
    code = maintenanceErrorCode(error as Error);
    if (db !== null) { await db.scheduled(false); }
    throw new Error('update_system_schedule_unavailable');
  } finally {
    // Never hold the registration queue or a DB transaction over HTTP.
    MaintenanceReceipt.registration(context, started, outcome, code).catch((): void => {});
    if (db !== null) { await db.close(); }
  }
}
