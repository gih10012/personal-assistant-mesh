import { bundleManager, common } from '@kit.AbilityKit';
import { util } from '@kit.ArkTS';
import { WorkConfig, validateWorkConfig } from '../core/WorkProtocol';
import { PhoneWorkTransport } from '../platform/PhoneWorkTransport';
import { readWorkJournal } from '../platform/WorkspaceWorkJournal';
import { NodeCredential, NodeCredentialStore } from '../security/NodeCredentialStore';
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

// PhoneWorkTransport loads Asset asynchronously immediately before HTTP.
// Check the binding again there and keep the credential only for this window.
class ReceiptCredentials extends NodeCredentialStore {
  private current: () => boolean;
  private original: NodeCredential | null = null;
  constructor(current: () => boolean) {
    super();
    this.current = current;
  }
  async load(): Promise<NodeCredential | null> {
    const value = await super.load();
    if (value === null || !value.scope?.includes('phone:node') || !this.current()) { return null; }
    if (this.original === null) { this.original = value; }
    return value.nodeId === this.original.nodeId && value.token === this.original.token &&
      value.expiresAt === this.original.expiresAt ? value : null;
  }
}

export class MaintenanceReceipt {
  private credentials: ReceiptCredentials;
  private transport: PhoneWorkTransport;
  private context: common.Context;
  private stopped: boolean = false;
  private original: WorkConfig | null = null;
  private nativeVersion: number = 0;
  private deadline: number = 0;

  constructor(context: common.Context) {
    this.context = context;
    this.credentials = new ReceiptCredentials((): boolean => !this.stopped && this.current() && Date.now() < this.deadline);
    this.transport = new PhoneWorkTransport(this.credentials);
    // One instance covers a single callback or registration. Keep the end
    // observation with the original start, even across sign-out or OS stop.
    try {
      const saved = readWorkJournal(this.context, false);
      if (saved === null || saved.config === null) { return; }
      validateWorkConfig(saved.config, saved.node_id);
      const pkg = bundleManager.getBundleInfoForSelfSync(bundleManager.BundleFlag.GET_BUNDLE_INFO_DEFAULT);
      if (pkg.name !== 'org.personalassistant.mesh') { return; }
      this.nativeVersion = pkg.versionCode;
      this.original = saved.config;
    } catch (_) { /* Keep the diagnostic local without a verified origin. */ }
  }
  stop(): void { this.stopped = true; this.transport.stop(); }

  static async registration(context: common.Context, started: number, outcome: string, code: number): Promise<void> {
    const receipt = new MaintenanceReceipt(context);
    const journal = await MaintenanceJournal.open(context);
    try {
      await receipt.report(journal, util.generateRandomUUID(), 'registration',
        started, Date.now(), null, outcome, code, Date.now() + 6000);
    } finally { await journal.close(); }
  }

  private current(): boolean {
    const original = this.original;
    const member = readWorkJournal(this.context, false);
    return original !== null && member !== null && member.config !== null &&
      member.node_id === original.node_id && member.config.node_id === original.node_id &&
      member.config.session_id === original.session_id && member.config.mesh_id === original.mesh_id &&
      member.config.authority_id === original.authority_id && member.config.resource_url === original.resource_url;
  }

  async report(journal: MaintenanceJournal | null, id: string, phase: string, started: number,
    finished: number | null, version: number | null, outcome: string, code: number, deadline: number): Promise<void> {
    const original = this.original;
    if (original === null) { return; }
    const binding = JSON.stringify([original.node_id, original.session_id, original.mesh_id, original.authority_id]);
    const args: ScheduledReport = { session_id: original.session_id, run_id: id, phase: phase,
      started_at_ms: started, finished_at_ms: finished, native_version_code: this.nativeVersion,
      data_version: version, outcome: outcome, error_code: code };
    const payload = JSON.stringify(args);
    if (journal !== null) { await journal.queueReport(binding, payload); }
    if (this.stopped || Date.now() >= deadline || !this.current()) { return; }
    const signed = await new TrustedRuntimeConfig(this.context).load(original);
    const config = signed === null ? original : signed.work;
    try {
      if (!await this.send(config, args, deadline)) { return; }
      if (journal !== null) { await journal.confirmReport(binding, payload); }
    } finally {
      // A rejected current observation must not prevent recovery of an older callback.
      if (journal !== null && phase !== 'callback_start' && !this.stopped && Date.now() < deadline && this.current()) {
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
        if (!await this.send(config, event, deadline)) { return; }
        await journal.confirmReport(binding, pending);
      } catch (_) { /* Keep this original payload for another window. */ }
    }
  }

  private async send(config: WorkConfig, args: ScheduledReport, deadline: number): Promise<boolean> {
    const timeout = Math.min(4000, deadline - Date.now());
    if (this.stopped || timeout <= 0 || args.session_id !== config.session_id) {
      throw new Error('maintenance_receipt_window_closed');
    }
    this.deadline = deadline;
    if (!this.current()) { return false; }
    const reply = JSON.parse(await this.transport.requestText(config, config.node_id,
      'mesh_phone_maintenance_observe', args, timeout)) as ScheduledReceipt;
    const actual = reply.report;
    if (reply.format !== 'amita-phone-maintenance-observation/1' || reply.node_id !== config.node_id ||
        actual.run_id !== args.run_id || actual.session_id !== args.session_id || actual.phase !== args.phase ||
        actual.native_version_code !== args.native_version_code || actual.data_version !== args.data_version ||
        actual.started_at_ms !== args.started_at_ms || actual.finished_at_ms !== args.finished_at_ms ||
        actual.outcome !== args.outcome || actual.error_code !== args.error_code || reply.live !== false ||
        !Number.isSafeInteger(reply.observed_at_ms)) { throw new Error('maintenance_receipt_unconfirmed'); }
    return !this.stopped && await this.credentials.load() !== null;
  }
}
