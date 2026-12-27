import { common } from '@kit.AbilityKit';
import { util } from '@kit.ArkTS';
import { UpdateCoordinator } from '../update/UpdateCoordinator';
import { UpdateDB, UpdateState } from '../update/UpdateDB';
import { UpdateTrust } from '../update/Manifest';
import { MaintenanceJournal, MaintenanceRun } from './MaintenanceJournal';
import { MaintenanceApiError, maintenanceErrorCode } from './MaintenanceError';
import { readWorkJournal } from '../platform/WorkspaceWorkJournal';
import { SelfMaintenanceClient } from '../selfmaintenance/SelfMaintenanceClient';
import { BackgroundWorkResults } from './BackgroundWorkResults';
import { BackgroundChatDelivery } from './BackgroundChatDelivery';
import { MaintenanceReceipt } from './MaintenanceReceipt';
import { ScheduledWorkspace } from './ScheduledWorkspace';
import { ScheduledScreenProbe } from './ScheduledScreenProbe';

export interface MaintenanceObservation {
  runtime: string;
  cognition: string;
  cognitionReason: string;
  alwaysRunning: boolean;
  callbacks: MaintenanceRun[];
}

// Model-independent bounded supervision, not an LLM execution claim. The
// existing narrow phone credential has no cognition-delegation permission.
export class MaintenanceSupervisor {
  private context: common.Context;
  private coordinator: UpdateCoordinator | null = null;
  private running: boolean = false;
  private stopped: boolean = false;
  private self: SelfMaintenanceClient | null = null;
  private results: BackgroundWorkResults | null = null;
  private chat: BackgroundChatDelivery | null = null;
  private receipt: MaintenanceReceipt | null = null;
  private workspace: ScheduledWorkspace | null = null;
  private screenProbe: ScheduledScreenProbe | null = null;
  constructor(context: common.Context) { this.context = context; }
  stop(systemStopped: boolean = true): void {
    this.stopped = true;
    // One SDK cleanup failure must not leave another transport running.
    try { this.screenProbe?.stop(systemStopped); } catch (_) {}
    try { this.coordinator?.cancel(); } catch (_) {}
    try { this.self?.stop(); } catch (_) {}
    try { this.results?.stop(); } catch (_) {}
    try { this.chat?.stop(); } catch (_) {}
    try { this.receipt?.stop(); } catch (_) {}
    try { this.workspace?.stop(); } catch (_) {}
  }
  private requireWindow(deadline: number): void {
    // A delayed timer must not let a resumed callback start a new stage.
    if (!this.stopped && Date.now() >= deadline) { this.stop(false); }
    if (this.stopped) { throw new Error('maintenance_stop_before_execution'); }
  }
  private async state(): Promise<UpdateState> {
    const db: UpdateDB = await UpdateDB.open(this.context);
    try { return await db.state(); } finally { await db.close(); }
  }
  async runScheduled(): Promise<void> {
    if (this.running) { throw new Error('maintenance_callback_already_running'); }
    this.running = true;
    const started = Date.now();
    const deadline = started + 110000;
    const timeout: number = setTimeout((): void => this.stop(false), 110000);
    const id: string = util.generateRandomUUID();
    let journal: MaintenanceJournal | null = null;
    let began: boolean = false;
    const receipt = new MaintenanceReceipt(this.context);
    this.receipt = receipt;
    try {
      journal = await MaintenanceJournal.open(this.context);
      await journal.begin(id, 'system_work_scheduler'); began = true;
      this.requireWindow(deadline);
      try {
        await receipt.report(journal, id, 'callback_start', started, null, null, 'started', 0, started + 2500);
      } catch (_) { /* A missing transport must not block scheduled work. */ }
      this.requireWindow(deadline);
      try {
        this.screenProbe = new ScheduledScreenProbe(this.context, journal);
        await this.screenProbe.run();
      }
      catch (_) { /* Existing maintenance and original receipt recovery remain independent. */ }
      this.requireWindow(deadline);
      this.workspace = new ScheduledWorkspace(this.context);
      let workspaceState = 'workspace_window_unconfirmed';
      try { workspaceState = await this.workspace.run(); }
      catch (_) { /* The work journal retains the original receipt for a later window. */ }
      this.workspace = null;
      this.requireWindow(deadline);
      const before: UpdateState = await this.state();
      this.requireWindow(deadline);
      this.self = new SelfMaintenanceClient(this.context);
      const selfEnabled: boolean = await this.self.isEnabled();
      this.requireWindow(deadline);
      const dataEnabled: boolean = before.trust.length > 0 && (JSON.parse(before.trust) as UpdateTrust).enabled;
      let queuedSent = 0;
      let reconciled = 0;
      if (dataEnabled || selfEnabled) {
        this.chat = new BackgroundChatDelivery(this.context);
        try { queuedSent = await this.chat.drain(); }
        catch (_) { /* The next scheduled window can resume the original queue. */ }
        this.chat = null;
        this.requireWindow(deadline);
        this.results = new BackgroundWorkResults(this.context);
        try { reconciled = await this.results.reconcile(journal); }
        catch (_) { /* The next callback can observe the same receipt. */ }
        this.results = null;
        this.requireWindow(deadline);
      }
      let syncState: string = 'ok';
      let syncError: number = 0;
      // This real path already enforces a 90s deadline, 1MiB total response
      // budget, pinned signature/key/node, exact routes and immutable hashes.
      // It never calls NativeServices, selected files, request.agent or a model.
      if (dataEnabled) {
        const remaining = deadline - Date.now() - 5000;
        if (remaining > 0) {
          this.coordinator = new UpdateCoordinator(this.context);
          try { await this.coordinator.syncSmall(null, '', Math.min(90000, remaining)); }
          catch (error) {
            syncState = 'unconfirmed';
            syncError = maintenanceErrorCode(error as Error);
          }
        } else {
          syncState = 'unconfirmed';
        }
      }
      this.requireWindow(deadline);
      const state: UpdateState = await this.state();
      this.requireWindow(deadline);
      if (selfEnabled && Date.now() + 5000 < deadline) {
        // The update coordinator released its lease before this separate bounded
        // maintenance opportunity. No model is called for a healthy snapshot.
        const work = readWorkJournal(this.context, false);
        const pending: number = work === null ? 0 : work.records.filter(row =>
          row.state === 'unknown' || row.state === 'result_pending' || row.state === 'settlement_pending').length;
        await this.self.runOnce({ diagnostic: dataEnabled ? 'signed_data_sync' : 'receipt_reconciliation',
          state: dataEnabled ? syncState : pending > 0 ? 'unconfirmed' : 'ok',
          data_version: state.active, pending_receipts: Math.min(256, pending) });
        this.requireWindow(deadline);
      }
      const workspaceObserved = workspaceState === 'workspace_original_receipt_confirmed' ||
        workspaceState === 'workspace_original_outcome_unconfirmed';
      const outcome = workspaceObserved ? workspaceState :
        syncState !== 'ok' ? 'unconfirmed_old_data_retained' : queuedSent > 0 ? 'queued_chat_confirmed' :
          reconciled > 0 ? 'original_results_confirmed' :
          state.pending.length > 0 ? 'pending_foreground' : 'check_finished';
      const finished = Date.now();
      await journal.finish(id, outcome, this.stopped, state.active, state.pending.length > 0, syncError);
      try {
        await receipt.report(journal, id, 'callback_end', started, finished, state.active,
          outcome, syncError, deadline);
      } catch (_) { /* The next window can recover the original observation. */ }
    } catch (error) {
      const code = maintenanceErrorCode(error as Error);
      const outcome = this.stopped ? 'stopped' : 'callback_failed';
      const finished = Date.now();
      try {
        if (journal !== null && began) { await journal.finish(id, outcome, this.stopped, 0, false, code); }
      } catch (_) { /* Try to report the original failure independently. */ }
      try {
        await receipt.report(journal, id, 'callback_end', started, finished, null, outcome, code, deadline);
      } catch (_) { /* Preserve the original exception. */ }
      if (this.stopped) { throw new Error('maintenance_callback_stopped'); }
      throw new MaintenanceApiError(error as Error);
    } finally {
      this.coordinator = null; this.running = false;
      this.self = null; clearTimeout(timeout);
      this.results = null;
      this.chat = null;
      this.receipt = null;
      this.workspace = null;
      try { if (this.screenProbe !== null) { await this.screenProbe.finish(); } }
      finally {
        this.screenProbe = null;
        if (journal !== null) { await journal.close(); }
      }
    }
  }
  async status(): Promise<MaintenanceObservation> {
    const journal: MaintenanceJournal = await MaintenanceJournal.open(this.context);
    try {
      return { runtime: 'bounded_system_callback', cognition: 'not_configured', cognitionReason: 'no_authorized_route',
        alwaysRunning: false, callbacks: await journal.recent() };
    } finally { await journal.close(); }
  }
}
