import { taskStatusGeneration } from './TaskStatusGeneration';
import { common } from '@kit.AbilityKit';
import { preferences } from '@kit.ArkData';
import type { WorkSnapshot } from '../../core/WorkProtocol';
import { TASK_STATUS_KEY, buildTaskStatusProjection } from '../TaskStatusProjection';

// Only the experimental staging hook calls this after WorkClient's journal flush.
export async function publishCommittedTaskStatus(context: common.Context, snapshot: WorkSnapshot, generation: object): Promise<void> {
  try {
    if (!taskStatusGeneration.isCurrent(generation)) return;
    const projection = buildTaskStatusProjection(snapshot, Date.now());
    const store = preferences.getPreferencesSync(context, { name: 'amita_intent_status_v1' });
    store.putSync(TASK_STATUS_KEY, projection);
    await store.flush();
    taskStatusGeneration.confirm(generation, projection);
  } catch (_) {
    // This optional projection never retries or changes the committed work operation.
  }
}
