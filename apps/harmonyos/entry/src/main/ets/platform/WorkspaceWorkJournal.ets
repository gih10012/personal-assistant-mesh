import { common } from '@kit.AbilityKit';
import { fileIo } from '@kit.CoreFileKit';
import workspace from 'libharmony_agent_workspace.so';
import { ProviderDispatch, WorkRecord, WorkSnapshot, coldResumeWork } from '../core/WorkProtocol';

export const FOREGROUND_WORK_JOURNAL = 'mesh_work_v1';
export function readWorkJournal(context: common.Context, scheduled: boolean): WorkSnapshot | null {
  const source: string = workspace.workJournal(context.filesDir, scheduled);
  if (source.length === 0) { return null; }
  const snapshot = JSON.parse(source) as WorkSnapshot;
  coldResumeWork(snapshot, snapshot.node_id);
  return snapshot;
}

export function saveWorkJournal(context: common.Context, scheduled: boolean, snapshot: WorkSnapshot): void {
  workspace.workJournal(context.filesDir, scheduled, JSON.stringify(snapshot));
}

export function workspaceScheduled(context: common.Context): boolean {
  const snapshot = readWorkJournal(context, false);
  return snapshot !== null && snapshot.config !== null;
}

export function ownsWork(snapshot: WorkSnapshot | null, dispatch: ProviderDispatch): boolean {
  return snapshot !== null && snapshot.records.some((row: WorkRecord): boolean =>
    row.operation_id === dispatch.operation_id && row.capability_id === dispatch.capability_id);
}

export function tryWorkspaceWorkLock(context: common.Context): number { return workspace.tryWorkLock(context.filesDir); }
export function releaseWorkspaceWorkLock(fd: number): void { fileIo.closeSync(fd); }
