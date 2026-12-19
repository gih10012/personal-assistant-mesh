import { common } from '@kit.AbilityKit';
import { preferences } from '@kit.ArkData';
import { util } from '@kit.ArkTS';
import { Blob, requireValue } from '../core/Protocol';
import { PhoneResponse, ProviderDispatch, WorkConfig, WorkEngine, WorkHost, WorkRecord, WorkSnapshot,
  validateWorkConfig } from '../core/WorkProtocol';
import { PhoneWorkTransport } from '../platform/PhoneWorkTransport';
import { NodeCredentialStore } from '../security/NodeCredentialStore';
import { TrustedRuntimeConfig } from '../update/TrustedRuntimeConfig';
import { MaintenanceJournal } from './MaintenanceJournal';

interface PendingResult {
  record: WorkRecord;
  receipt: string;
  engine: WorkEngine;
  attempted: number;
}

function readSnapshot(context: common.Context, name: string, key: string): WorkSnapshot | null {
  preferences.removePreferencesFromCacheSync(context, name);
  const store = preferences.getPreferencesSync(context, { name: name });
  const raw: string = store.getSync(key, '') as string;
  return raw.length === 0 ? null : JSON.parse(raw) as WorkSnapshot;
}

// Shares the existing authority and receipt IDs. The system worker reads the
// UI journals without rewriting them, even if the UI starts concurrently.
export class BackgroundWorkResults implements WorkHost {
  private context: common.Context;
  private transport: PhoneWorkTransport = new PhoneWorkTransport(new NodeCredentialStore());
  private config: WorkConfig | null = null;
  private stopped: boolean = false;
  private deadline: number = 0;

  constructor(context: common.Context) { this.context = context; }
  stop(): void { this.stopped = true; this.transport.stop(); }
  now(): number { return Math.floor(Date.now() / 1000); }
  id(): string { return util.generateRandomUUID(); }
  permission(_dispatch: ProviderDispatch): string { return ''; }
  allowed(_dispatch: ProviderDispatch): boolean { return false; }
  async save(_snapshot: WorkSnapshot): Promise<void> { throw new Error('background_result_journal_read_only'); }
  async execute(_dispatch: ProviderDispatch): Promise<Blob> { throw new Error('background_result_native_execution_unavailable'); }

  async exchange(action: string, args: Object): Promise<PhoneResponse> {
    const report = args as BackgroundReport;
    const remaining = this.deadline - Date.now();
    requireValue(!this.stopped && remaining > 0 && this.config !== null && action === 'mesh_work_report' &&
      (report.provider.action === 'inspect' || report.provider.action === 'settle'),
      'background_original_result_only');
    const config = this.config as WorkConfig;
    return this.transport.request(config, config.node_id, action, args, Math.min(3500, remaining));
  }

  async reconcile(journal: MaintenanceJournal): Promise<number> {
    this.deadline = Date.now() + 16000;
    const member = readSnapshot(this.context, 'mesh_work_v1', 'snapshot');
    if (member === null || member.config === null) { return 0; }
    const original = member.config;
    validateWorkConfig(original, member.node_id);
    const data = await new TrustedRuntimeConfig(this.context).load(original);
    const work = data === null ? original : data.work;
    const screen = readSnapshot(this.context, 'amita_screen_share_runtime_v1', 'work_snapshot');
    const sources: WorkSnapshot[] = [member];
    if (screen !== null && screen.config !== null && screen.node_id === work.node_id &&
      screen.config.node_id === work.node_id && screen.config.mesh_id === work.mesh_id &&
      screen.config.authority_id === work.authority_id &&
      screen.config.session_id === work.node_id + ':screen-share-v1') { sources.push(screen); }
    const candidates: PendingResult[] = [];
    for (const source of sources) {
      if (source.format !== 'mesh-phone-journal/1' || !Array.isArray(source.records) || source.records.length > 256) { continue; }
      const prior = source.config as WorkConfig;
      const config: WorkConfig = { format: work.format, resource_url: work.resource_url, node_id: work.node_id,
        session_id: prior.session_id, mesh_id: work.mesh_id, authority_id: work.authority_id };
      const snapshot: WorkSnapshot = { format: source.format, node_id: source.node_id, config: config,
        pending_control: source.pending_control, pending_pull: source.pending_pull, records: source.records };
      const engine = new WorkEngine(snapshot, this);
      for (const row of snapshot.records) {
        if ((row.state !== 'settlement_pending' && row.state !== 'result_pending') ||
          row.result_reference.length === 0) { continue; }
        const receipt = JSON.stringify([config.node_id, config.session_id, row.operation_id,
          row.capability_id, row.receipt_id, row.result_reference]);
        const check = await journal.resultCheck(receipt);
        if (!check.confirmed) { candidates.push({ record: row, receipt: receipt, engine: engine, attempted: check.attempted }); }
      }
    }
    candidates.sort((left: PendingResult, right: PendingResult): number => left.attempted - right.attempted);
    let confirmed = 0;
    for (const item of candidates.slice(0, 2)) {
      if (this.stopped || Date.now() >= this.deadline) { break; }
      this.config = item.engine.snapshot.config;
      await journal.attemptResult(item.receipt);
      try { await item.engine.settleAcknowledgedResult(item.record); }
      catch (_) { continue; } // Leave it eligible for a later authenticated check of the same receipt.
      await journal.confirmResult(item.receipt);
      confirmed++;
    }
    this.config = null;
    return confirmed;
  }
}

interface BackgroundProvider { action: string; }
interface BackgroundReport { provider: BackgroundProvider; }
