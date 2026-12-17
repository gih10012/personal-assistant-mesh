import { taskStatusGeneration } from './TaskStatusGeneration';
import { common } from '@kit.AbilityKit';
import { preferences } from '@kit.ArkData';
import { TASK_STATUS_KEY, TaskStatusSummary, readTaskStatusProjection } from '../TaskStatusProjection';

// Compact local projection only. The intent does not open a work/chat journal,
// inspect a credential or request the mesh to fetch or start anything.
const STORE = 'amita_intent_status_v1';

export function loadLocalTaskStatus(context: common.Context, nowMs: number): TaskStatusSummary {
  try {
    const store = preferences.getPreferencesSync(context, { name: STORE });
    const value = store.getSync(TASK_STATUS_KEY, '');
    return readTaskStatusProjection(typeof value === 'string' ? taskStatusGeneration.readable(value) : '', nowMs);
  } catch (_) {
    return readTaskStatusProjection('', nowMs);
  }
}
