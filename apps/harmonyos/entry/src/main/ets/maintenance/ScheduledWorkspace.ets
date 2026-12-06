import { common } from '@kit.AbilityKit';
import { util } from '@kit.ArkTS';
import { Blob, requireValue } from '../core/Protocol';
import { PhoneResponse, ProviderDispatch, WorkConfig, WorkEngine, WorkHost, WorkRecord, WorkSnapshot,
  freshWorkSnapshot, validateWorkConfig, workspaceAction } from '../core/WorkProtocol';
import { PhoneWorkTransport } from '../platform/PhoneWorkTransport';
import { executeWorkspaceFiles, WORKSPACE_PERMISSION } from '../platform/WorkspaceFiles';
import { ownsWork, readWorkJournal, releaseWorkspaceWorkLock, saveWorkJournal, tryWorkspaceWorkLock }
  from '../platform/WorkspaceWorkJournal';
import { NodeCredentialStore } from '../security/NodeCredentialStore';
import { TrustedRuntimeConfig } from '../update/TrustedRuntimeConfig';

const WINDOW_MS = 23000;
const WITHDRAW_MS = 3500;
const SUFFIX = ':workspace-scheduled-v1';

interface WorkspaceStatusRequest { session_id: string; }
interface ScheduledJournal extends WorkSnapshot { reconcile_cursor?: number; }

// Only AmitaMaintenanceWork instantiates this host. Its system window is the
// execution permit, and each operation also needs the original owner grant.
export class ScheduledWorkspace implements WorkHost {
  private context: common.Context;
  private transport = new PhoneWorkTransport(new NodeCredentialStore());
  private windowEnds = 0;
  private presenceExpires = 0;
  private config: WorkConfig | null = null;
  private stopped = false;
  private withdrawing = false;

  constructor(context: common.Context) { this.context = context; }

  stop(): void { this.stopped = true; this.transport.stop(); }
  id(): string { return util.generateRandomUUID(); }
  now(): number { return Math.floor(Date.now() / 1000); }
  private active(): boolean { return !this.stopped && Date.now() < this.windowEnds && this.now() < this.presenceExpires; }
  permission(_dispatch: ProviderDispatch): string { return WORKSPACE_PERMISSION; }
  allowed(dispatch: ProviderDispatch, permissionContext?: string): boolean {
    return this.active() && this.config !== null && dispatch.capability_id === this.config.node_id + ':workspace-files-v1' &&
      workspaceAction(dispatch.selection?.action ?? '') &&
      (permissionContext === undefined || permissionContext === WORKSPACE_PERMISSION);
  }
  async save(snapshot: WorkSnapshot): Promise<void> { saveWorkJournal(this.context, true, snapshot); }
  async execute(dispatch: ProviderDispatch): Promise<Blob> {
    requireValue(this.config !== null && this.allowed(dispatch), 'mesh_workspace_scheduled_window_closed');
    return executeWorkspaceFiles(this.context, (this.config as WorkConfig).node_id, dispatch,
      (): boolean => this.allowed(dispatch));
  }
  async exchange(action: string, args: Object): Promise<PhoneResponse> {
    const remaining = this.windowEnds - Date.now();
    requireValue(!this.stopped && this.config !== null && (remaining > 0 || this.withdrawing),
      'mesh_workspace_scheduled_window_closed');
    const config = this.config as WorkConfig;
    const budget = this.withdrawing ? WITHDRAW_MS : Math.min(3500, remaining);
    return this.transport.request(config, config.node_id, action, args, budget);
  }

  async run(): Promise<string> {
    const lock = tryWorkspaceWorkLock(this.context);
    if (lock < 0) { return 'workspace_executor_busy'; }
    this.windowEnds = Date.now() + WINDOW_MS;
    let engine: WorkEngine | null = null;
    try {
      const foreground = readWorkJournal(this.context, false);
      if (foreground === null || foreground.config === null || this.stopped) { return 'workspace_unconfigured'; }
      const runtime = await new TrustedRuntimeConfig(this.context).load(foreground.config);
      const original = runtime === null ? foreground.config : runtime.work;
      const cap = original.node_id + ':workspace-files-v1';
      this.config = original;
      const request: WorkspaceStatusRequest = { session_id: original.session_id };
      const status = await this.exchange('mesh_phone_workspace_status', request);
      requireValue(status.format === 'mesh-interactive-node/1' && status.mesh_id === original.mesh_id &&
        status.workspace !== undefined && status.workspace.format === 'amita-phone-workspace/1' &&
        status.workspace.capability_id === cap && status.workspace.epoch === 1, 'mesh_workspace_scheduled_policy_unconfirmed');
      if (status.workspace?.enabled !== true) { return 'workspace_owner_disabled'; }

      const config: WorkConfig = { format: original.format, resource_url: original.resource_url, node_id: original.node_id,
        session_id: original.node_id + SUFFIX, mesh_id: original.mesh_id, authority_id: original.authority_id };
      validateWorkConfig(config, foreground.node_id);
      requireValue(config.session_id !== original.session_id, 'mesh_workspace_scheduled_session_conflict');
      const saved = readWorkJournal(this.context, true);
      const snapshot = (saved === null ? freshWorkSnapshot(config.node_id) : saved) as ScheduledJournal;
      requireValue(saved === null || saved.node_id === config.node_id && saved.config !== null &&
        saved.config.session_id === config.session_id && saved.config.mesh_id === config.mesh_id &&
        saved.config.authority_id === config.authority_id, 'mesh_workspace_original_scheduled_session_changed');
      snapshot.config = config;
      this.config = config;
      engine = new WorkEngine(snapshot, this);
      let presence = await engine.connect([cap]);
      if (presence.session?.network.state !== 'online' || (presence.session?.network.expires_at ?? 0) <= this.now()) {
        presence = await engine.connect([cap]);
      }
      requireValue(presence.session?.network.state === 'online' &&
        Number.isFinite(presence.session.network.expires_at), 'mesh_workspace_scheduled_presence_unconfirmed');
      this.presenceExpires = presence.session?.network.expires_at ?? 0;

      let settled = 0;
      let examined = 0;
      const cursor = snapshot.reconcile_cursor ?? 0;
      const rows = snapshot.records;
      for (let offset = 0; offset < rows.length && examined < 2 && this.active(); offset++) {
        const index = (cursor + offset) % rows.length;
        const row: WorkRecord = rows[index];
        if (row.state === 'settled') { continue; }
        snapshot.reconcile_cursor = (index + 1) % rows.length;
        if ((await engine.reconcile(row)).state === 'settled') { settled++; }
        examined++;
      }

      let accepted = 0;
      while (accepted < 2 && this.active() && this.windowEnds - Date.now() > 3500) {
        const next = await engine.pull();
        for (const dispatch of next) {
          if (!this.active() || accepted >= 2) { break; }
          if (!this.allowed(dispatch) || ownsWork(foreground, dispatch) || ownsWork(snapshot, dispatch)) { continue; }
          accepted++;
          if ((await engine.run(dispatch)).state === 'settled') { settled++; }
        }
        if (accepted < 2 && this.windowEnds - Date.now() > 4700 && this.active()) {
          await new Promise<void>((resolve): void => { setTimeout(resolve, 1200); });
        } else { break; }
      }
      if (settled > 0) { return 'workspace_original_receipt_confirmed'; }
      return accepted > 0 ? 'workspace_original_outcome_unconfirmed' : 'workspace_window_checked';
    } finally {
      try {
        if (engine !== null && !this.stopped) {
          this.withdrawing = true;
          try { await engine.control(false, []); }
          catch (_) { /* The independent online window expires at the authority. */ }
        }
      } finally { this.stop(); releaseWorkspaceWorkLock(lock); }
    }
  }
}
