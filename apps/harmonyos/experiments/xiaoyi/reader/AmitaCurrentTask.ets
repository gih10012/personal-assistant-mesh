import { application, InsightIntentEntry, InsightIntentEntryExecutor, insightIntent } from '@kit.AbilityKit';
import { TaskStatusSummary, readTaskStatusProjection } from '../TaskStatusProjection';
import { loadLocalTaskStatus } from './TaskStatusStore';

@InsightIntentEntry({
  intentName: 'AmitaCurrentTask',
  domain: 'AmitaDomain',
  intentVersion: '1.0.0',
  displayName: 'AMITA 查当前任务',
  displayDescription: '只读查询本机 AMITA 已记录的任务状态',
  llmDescription: '查看本机 AMITA 正在处理或等回执的任务数量，不读取任务正文，也不执行任务。',
  keywords: ['AMITA', '当前任务', '任务进度'],
  icon: $r('app.media.app_icon'),
  abilityName: 'AmitaTaskStatusAbility',
  executeMode: [insightIntent.ExecuteMode.UI_ABILITY_BACKGROUND],
  result: {
    type: 'object',
    properties: {
      status: { type: 'string', description: '本机状态或不可用' },
      activeCount: { type: 'integer', description: '本机进行中的任务数量' },
      pendingReceiptCount: { type: 'integer', description: '本机等待回执的任务数量' }
    },
    required: ['status', 'activeCount', 'pendingReceiptCount']
  }
})
export default class AmitaCurrentTask extends InsightIntentEntryExecutor<TaskStatusSummary> {
  async onExecute(): Promise<insightIntent.IntentResult<TaskStatusSummary>> {
    const now = Date.now();
    if (this.executeMode !== insightIntent.ExecuteMode.UI_ABILITY_BACKGROUND) {
      return { code: 0, result: readTaskStatusProjection('', now) };
    }
    try {
      return { code: 0, result: loadLocalTaskStatus(application.getApplicationContext(), now) };
    } catch (_) {
      return { code: 0, result: readTaskStatusProjection('', now) };
    }
  }
}
