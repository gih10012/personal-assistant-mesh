import { bundleManager, common } from '@kit.AbilityKit';
import { util } from '@kit.ArkTS';
import { WorkConfig, validateWorkConfig } from '../core/WorkProtocol';
import { PhoneWorkTransport } from '../platform/PhoneWorkTransport';
import { readWorkJournal } from '../platform/WorkspaceWorkJournal';
import { NodeCredentialStore } from '../security/NodeCredentialStore';
import { TrustedRuntimeConfig } from '../update/TrustedRuntimeConfig';
import { MaintenanceJournal } from './MaintenanceJournal';

interface ScheduledReport {
  session_id: string;
  run_id: string;
  phase: string;
  started_at_ms: number;
  finished_at_ms: number | null;
  native_version_code: number;
  data_version: number | null;
  outcome: string;
  error_code: number;
}

interface ScheduledReceipt {
  format: string;
  node_id: string;
  report: ScheduledReport;
  observed_at_ms: number;
  live: boolean;
}

export class MaintenanceReceipt {
  private transport: PhoneWorkTransport = new PhoneWorkTransport(new NodeCredentialStore());
  private context: common.Context;
  private stopped: boolean = false;

  constructor(context: common.Context) { this.context = context; }
  stop(): void { this.stopped = true; this.transport.stop(); }

  static async registration(context: common.Context, started: number, outcome: string, code: number): Promise<void> {
    const journal = await MaintenanceJournal.open(context);
    try {
      await new MaintenanceReceipt(context).report(journal, util.generateRandomUUID(), 'registration',
        started, Date.now(), null, outcome, code, Date.now() + 6000);
    } finally { await journal.close(); }
  }

  async report(journal: MaintenanceJournal | null, id: string, phase: string, started: number,
    finished: number | null, version: number | null, outcome: string, code: number, deadline: number): Promise<void> {
    const saved = readWorkJournal(this.context, false);
    if (saved === null || saved.config === null) { return; }
    const original = saved.config;
    validateWorkConfig(original, saved.node_id);
    const binding = JSON.stringify([saved.node_id, original.session_id, original.mesh_id, original.authority_id]);
    const pkg = bundleManager.getBundleInfoForSelfSync(bundleManager.BundleFlag.GET_BUNDLE_INFO_DEFAULT);
    if (pkg.name !== 'org.personalassistant.mesh') { return; }
    const args: ScheduledReport = { session_id: original.session_id, run_id: id, phase: phase,
      started_at_ms: started, finished_at_ms: finished, native_version_code: pkg.versionCode,
      data_version: version, outcome: outcome, error_code: code };
    const payload = JSON.stringify(args);
    if (journal !== null) { await journal.queueReport(binding, payload); }
    if (this.stopped || Date.now() >= deadline) { return; }
    const signed = await new TrustedRuntimeConfig(this.context).load(original);
    const config = signed === null ? original : signed.work;
    try {
      await this.send(config, args, deadline);
      if (journal !== null) { await journal.confirmReport(binding, payload); }
    } finally {
      // A rejected current observation must not prevent recovery of an older callback.
      if (journal !== null && phase !== 'callback_start' && !this.stopped && Date.now() < deadline) {
        await this.recover(journal, binding, payload, config, deadline);
      }
    }
  }

  private async recover(journal: MaintenanceJournal, binding: string, current: string,
    config: WorkConfig, deadline: number): Promise<void> {
    for (const pending of await journal.pendingReports(binding, current)) {
      if (this.stopped || Date.now() >= deadline) { return; }
      try {
        // Advance before HTTP so that even a timeout consuming the entire
        // remaining window cannot monopolize subsequent windows.
        await journal.advanceReport(binding, pending);
        const event = JSON.parse(pending) as ScheduledReport;
        await this.send(config, event, deadline);
        await journal.confirmReport(binding, pending);
      } catch (_) { /* Keep this original payload for another window. */ }
    }
  }

  private async send(config: WorkConfig, args: ScheduledReport, deadline: number): Promise<void> {
    const timeout = Math.min(4000, deadline - Date.now());
    if (this.stopped || timeout <= 0 || args.session_id !== config.session_id) {
      throw new Error('maintenance_receipt_window_closed');
    }
    const reply = JSON.parse(await this.transport.requestText(config, config.node_id,
      'mesh_phone_maintenance_observe', args, timeout)) as ScheduledReceipt;
    const actual = reply.report;
    if (reply.format !== 'amita-phone-maintenance-observation/1' || reply.node_id !== config.node_id ||
        actual.run_id !== args.run_id || actual.session_id !== args.session_id || actual.phase !== args.phase ||
        actual.native_version_code !== args.native_version_code || actual.data_version !== args.data_version ||
        actual.started_at_ms !== args.started_at_ms || actual.finished_at_ms !== args.finished_at_ms ||
        actual.outcome !== args.outcome || actual.error_code !== args.error_code || reply.live !== false ||
        !Number.isSafeInteger(reply.observed_at_ms)) { throw new Error('maintenance_receipt_unconfirmed'); }
  }
}
