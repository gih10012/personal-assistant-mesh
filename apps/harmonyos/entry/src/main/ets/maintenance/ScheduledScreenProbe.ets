import { common } from '@kit.AbilityKit';
import { util } from '@kit.ArkTS';
import { Blob, requireValue } from '../core/Protocol';
import { PhoneResponse, ProviderDispatch, ReportArguments, WorkConfig, WorkEngine, WorkHost, WorkSnapshot,
  coldResumeWork, freshWorkSnapshot, validateWorkConfig } from '../core/WorkProtocol';
import { freshControlPreferences } from '../control/PhoneControlBridge';
import { controlBlob } from '../control/PhoneControlJSON';
import { PhoneWorkTransport } from '../platform/PhoneWorkTransport';
import { NativeScreenStartProbe, NativeScreenStartProbeResult } from '../screenshare/NativeScreenStartProbe';
import { NodeCredentialStore } from '../security/NodeCredentialStore';
import { TrustedRuntimeConfig } from '../update/TrustedRuntimeConfig';
import { MaintenanceJournal, ScreenProbeReceipt } from './MaintenanceJournal';

const FORMAT = 'amita-phone-screen-start-probe/1';
const PURPOSE = 'screen_capture_start_probe';
const WINDOW = 'mesh_screen_probe_window';
const WINDOW_MS = 30000;
const CALLBACK_BUDGET_MS = 40000;
const REQUEST_MS = 3000;
// Canonical input bytes from assistant_mesh.phone_screen_probe.selection_for.
const INPUT: Blob = {
  bytes: 103, sha256: 'e78640e361109423ec438f2723928a3ff276527fb886a2a9ed4cfeb163dac65e',
  base64: 'eyJjb21tYW5kIjoic2NyZWVuX2NhcHR1cmVfc3RhcnRfcHJvYmUiLCJmb3JtYXQiOiJhbWl0YS1waG9uZS1zY3JlZW4tc3RhcnQtcHJvYmUvMSIsInRpbWVvdXRfbXMiOjEwMDAwfQ=='
};

interface ControlIdentity { format: string; node_id: string; control_session_id: string; }
interface ProbeRequest { session_id: string; }
interface ProbeScope {
  operation_id: string; session_id: string; task_id: string; task_epoch: number; purpose: string; input_sha256: string;
}
interface ProbeWindowRequest extends ProbeRequest { operation_id: string; window_id: string; event: string; }
interface ProbeView {
  format: string; operation_id: string; session_id: string; task_id: string; task_epoch: number;
  capability_id: string; expires_at: number; window_id: string | null; window_expires_at: number | null; window_open: boolean;
}
interface ProbeResponse extends PhoneResponse { probes?: ProbeView[]; probe?: ProbeView; }
interface ProbeBinding { operation_id: string; window_id: string; }
interface ScopedPull extends ProbeRequest { pull_id: string; background_probe: ProbeBinding; }
interface ScopedReport extends ReportArguments { background_probe: ProbeBinding; }
interface WorkPull extends ProbeRequest { pull_id: string; }

function identifier(value: string): boolean {
  return typeof value === 'string' && /^[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,255}$/.test(value);
}

function quiescent(result: NativeScreenStartProbeResult): boolean {
  return result !== null && Object.keys(result).sort().join('|') === 'format|release_code|start_code|state|state_code|stop_code' &&
    result.format === FORMAT && ['started', 'canceled', 'error', 'timeout', 'stopped_before_start'].includes(result.state) &&
    [result.start_code, result.state_code, result.stop_code, result.release_code].every((code: number | null): boolean =>
      code === null || Number.isInteger(code) && code >= -2147483648 && code <= 2147483647) &&
    (result.release_code === 0 || result.start_code === null && result.release_code === null &&
      result.stop_code === null && ['error', 'stopped_before_start'].includes(result.state));
}

// Instantiated only by the existing WorkScheduler callback. All work and
// reconciliation stay on the original control session, without GUI presence.
export class ScheduledScreenProbe implements WorkHost {
  private context: common.Context;
  private journal: MaintenanceJournal;
  private transport = new PhoneWorkTransport(new NodeCredentialStore());
  private native: NativeScreenStartProbe;
  private config: WorkConfig | null = null;
  private current: ScreenProbeReceipt | null = null;
  private opened: ScreenProbeReceipt | null = null;
  private stopped = false;
  private systemStopped = false;
  private closure: Promise<void> | null = null;
  private deadline = 0;
  private activeUntil = 0;

  constructor(context: common.Context, journal: MaintenanceJournal) {
    this.context = context;
    this.journal = journal;
    this.native = new NativeScreenStartProbe(context);
  }

  stop(systemStopped: boolean): void {
    this.stopped = true;
    this.systemStopped = this.systemStopped || systemStopped;
    try { this.native.stop(); }
    finally { this.transport.stop(); this.startClosure(); }
  }

  private startClosure(): void {
    if (!this.systemStopped || this.opened === null || this.closure !== null) { return; }
    const receipt: ScreenProbeReceipt = this.opened;
    this.closure = this.journal.closeScreenProbe(receipt.operation_id, true)
      .then((): Promise<void> => this.closeWindow(receipt))
      .catch((): void => { /* Retry the same close receipt on a subsequent callback. */ });
  }

  async finish(): Promise<void> {
    this.startClosure();
    if (this.closure !== null) { await this.closure; }
  }

  id(): string { return util.generateRandomUUID(); }
  now(): number { return Math.floor(Date.now() / 1000); }
  permission(_dispatch: ProviderDispatch): string {
    const receipt = this.current as ScreenProbeReceipt;
    return receipt.window_id;
  }
  private receptionAllowed(): boolean {
    const preferences = freshControlPreferences(this.context, 'amita_screen_share_runtime_v1');
    return preferences.getSync('reception_paused', 'false') === 'false';
  }
  private matches(dispatch: ProviderDispatch, receipt: ScreenProbeReceipt): boolean {
    const selection = dispatch.selection;
    const input = selection?.workload.input;
    const scope = selection?.scope as ProbeScope;
    return dispatch.operation_id === receipt.operation_id && dispatch.capability_id === receipt.capability_id &&
      dispatch.task_id === receipt.task_id && dispatch.task_epoch === receipt.task_epoch &&
      selection?.capability_id === receipt.capability_id && selection?.action === 'inspect' &&
      scope !== null && scope !== undefined &&
      Object.keys(scope).sort().join('|') === 'input_sha256|operation_id|purpose|session_id|task_epoch|task_id' &&
      scope.operation_id === receipt.operation_id && scope.session_id === receipt.snapshot.config?.session_id &&
      scope.task_id === receipt.task_id && scope.task_epoch === receipt.task_epoch &&
      scope.purpose === PURPOSE && scope.input_sha256 === INPUT.sha256 && input !== undefined &&
      Object.keys(input).sort().join('|') === 'base64|bytes|sha256' &&
      input.bytes === INPUT.bytes && input.sha256 === INPUT.sha256 && input.base64 === INPUT.base64;
  }
  allowed(dispatch: ProviderDispatch, permissionContext?: string): boolean {
    const receipt = this.current;
    if (this.stopped || receipt === null || receipt !== this.opened ||
      Date.now() >= Math.min(this.activeUntil, (dispatch.deadline as number) * 1000) ||
      !this.matches(dispatch, receipt) || permissionContext !== undefined && permissionContext !== this.permission(dispatch)) {
      return false;
    }
    try { return this.receptionAllowed(); } catch (_) { return false; }
  }
  reportAllowed(dispatch: ProviderDispatch, permissionContext: string): boolean {
    // The six state fields contain no screen contents. Source permits the
    // original receipt to finish after the window or local grant has expired.
    return this.current !== null && this.matches(dispatch, this.current) &&
      permissionContext === this.permission(dispatch);
  }
  async save(snapshot: WorkSnapshot): Promise<void> {
    const receipt = this.current as ScreenProbeReceipt;
    requireValue(receipt.snapshot === snapshot, 'phone_screen_probe_original_journal_required');
    await this.journal.saveScreenProbe(receipt);
  }

  private async call(action: string, args: Object, timeout: number, transport: PhoneWorkTransport): Promise<ProbeResponse> {
    const config = this.config as WorkConfig;
    requireValue(config !== null && timeout > 0, 'phone_screen_probe_callback_expired');
    const value = await transport.request(config, config.node_id, action, args, timeout) as ProbeResponse;
    requireValue(value !== null && value.format === 'mesh-interactive-node/1' && value.mesh_id === config.mesh_id,
      'phone_screen_probe_authority_mismatch');
    return value;
  }

  async exchange(action: string, args: Object): Promise<PhoneResponse> {
    const receipt = this.current as ScreenProbeReceipt;
    const config = this.config as WorkConfig;
    requireValue(!this.stopped && receipt !== null, 'phone_screen_probe_callback_stopped');
    const binding: ProbeBinding = { operation_id: receipt.operation_id, window_id: receipt.window_id };
    if (action === 'mesh_work_pull') {
      const pull = args as WorkPull;
      const request: ScopedPull = { session_id: config.session_id, pull_id: pull.pull_id, background_probe: binding };
      return this.call(action, request, Math.min(REQUEST_MS, this.activeUntil - Date.now()), this.transport);
    }
    requireValue(action === 'mesh_work_report', 'phone_screen_probe_original_work_route_required');
    const report = args as ReportArguments;
    const request: ScopedReport = { session_id: config.session_id, report_id: report.report_id,
      provider: report.provider, background_probe: binding };
    const admit = report.provider.action === 'accept' || report.provider.action === 'start';
    const ends = admit ? this.activeUntil : this.deadline;
    return this.call(action, request, Math.min(REQUEST_MS, ends - Date.now()), this.transport);
  }

  async execute(dispatch: ProviderDispatch): Promise<Blob> {
    requireValue(this.allowed(dispatch), 'phone_screen_probe_window_closed');
    const receipt = this.current as ScreenProbeReceipt;
    const config = this.config as WorkConfig;
    const ends = Math.floor(Math.min(this.activeUntil, (dispatch.deadline as number) * 1000));
    let authorized = true;
    let checking = false;
    let finished = false;
    const timer: number = setInterval((): void => {
      if (checking || finished || !authorized) { return; }
      checking = true;
      // A scoped pull only observes Source's current admission, including the
      // original task lease and owner grant. It cannot start another operation.
      const check: WorkPull = { session_id: config.session_id, pull_id: this.id() };
      this.exchange('mesh_work_pull', check).catch((): void => {
        if (!finished) { authorized = false; this.native.stop(); }
      }).finally((): void => { checking = false; });
    }, 1000);
    try {
      const result = await this.native.start(config.session_id, receipt.operation_id, ends,
        (): boolean => authorized && this.allowed(dispatch));
      requireValue(quiescent(result), 'phone_screen_probe_cleanup_unconfirmed');
      return await controlBlob(result);
    } finally {
      finished = true;
      clearInterval(timer);
    }
  }

  private windowRequest(receipt: ScreenProbeReceipt, event: string): ProbeWindowRequest {
    return { session_id: (this.config as WorkConfig).session_id, operation_id: receipt.operation_id,
      window_id: receipt.window_id, event: event };
  }
  private sameWindow(probe: ProbeView, receipt: ScreenProbeReceipt): boolean {
    return probe.format === FORMAT && probe.session_id === (this.config as WorkConfig).session_id &&
      probe.operation_id === receipt.operation_id && probe.window_id === receipt.window_id &&
      probe.task_id === receipt.task_id && probe.task_epoch === receipt.task_epoch &&
      probe.capability_id === receipt.capability_id;
  }
  private async closeWindow(receipt: ScreenProbeReceipt): Promise<void> {
    // onWorkStop cancels work traffic immediately. Its original close receipt
    // has an independent, bounded request and survives a lost acknowledgement.
    const transport = new PhoneWorkTransport(new NodeCredentialStore());
    try {
      const reply = await this.call(WINDOW, this.windowRequest(receipt, 'onWorkStop'), REQUEST_MS, transport);
      requireValue(reply.probe !== undefined && this.sameWindow(reply.probe, receipt) && reply.probe.window_open === false,
        'phone_screen_probe_close_unconfirmed');
      await this.journal.closeScreenProbe(receipt.operation_id, false);
    } finally { transport.stop(); }
  }

  private async runNew(binding: string, callbackEnds: number): Promise<void> {
    const config = this.config as WorkConfig;
    if (this.stopped || !this.receptionAllowed()) { return; }
    const request: ProbeRequest = { session_id: config.session_id };
    const reply = await this.call('mesh_screen_probe_pending', request, REQUEST_MS, this.transport);
    const probes = reply.probes;
    if (probes === undefined || !Array.isArray(probes) || probes.length > 1) {
      throw new Error('phone_screen_probe_pending_shape');
    }
    if (probes.length === 0 || this.stopped) { return; }
    const probe: ProbeView = probes[0];
    requireValue(probe.format === FORMAT && probe.session_id === config.session_id &&
      probe.capability_id === config.node_id + ':ui-control-v1' && probe.window_id === null &&
      probe.window_open === false && identifier(probe.operation_id) && identifier(probe.task_id) &&
      Number.isSafeInteger(probe.task_epoch) && probe.task_epoch > 0 &&
      Number.isFinite(probe.expires_at) && probe.expires_at * 1000 > Date.now(), 'phone_screen_probe_original_pending_required');
    const snapshot = freshWorkSnapshot(config.node_id);
    snapshot.config = config;
    const receipt: ScreenProbeReceipt = {
      operation_id: probe.operation_id, window_id: this.id(), task_id: probe.task_id,
      task_epoch: probe.task_epoch, capability_id: probe.capability_id, snapshot: snapshot
    };
    await this.journal.beginScreenProbe(binding, receipt);
    this.opened = receipt;
    if (this.stopped) { this.startClosure(); return; }
    const window = await this.call(WINDOW, this.windowRequest(receipt, 'onWorkStart'), REQUEST_MS, this.transport);
    const opened = window.probe;
    if (opened === undefined || !this.sameWindow(opened, receipt) || !opened.window_open ||
      opened.window_expires_at === null || !Number.isFinite(opened.window_expires_at)) {
      throw new Error('phone_screen_probe_window_unconfirmed');
    }
    this.activeUntil = Math.min(callbackEnds, probe.expires_at * 1000, opened.window_expires_at * 1000);
    if (this.stopped || Date.now() >= this.activeUntil) { return; }
    this.current = receipt;
    const engine = new WorkEngine(snapshot, this);
    const dispatch = await engine.pull();
    if (dispatch.length === 1 && this.allowed(dispatch[0])) { await engine.run(dispatch[0]); }
  }

  private async reconcile(binding: string): Promise<void> {
    const config = this.config as WorkConfig;
    const saved = await this.journal.pendingScreenProbe(binding, this.opened?.operation_id ?? '');
    if (saved === null || this.stopped) { return; }
    const receipt = saved.receipt;
    const snapshot = receipt.snapshot;
    const old = snapshot.config;
    requireValue(old !== null && old.node_id === config.node_id && old.session_id === config.session_id &&
      old.mesh_id === config.mesh_id && old.authority_id === config.authority_id && identifier(receipt.operation_id) &&
      identifier(receipt.window_id) && receipt.capability_id === config.node_id + ':ui-control-v1' &&
      snapshot.records.length <= 1, 'phone_screen_probe_original_journal_required');
    await this.journal.checkScreenProbe(receipt.operation_id);
    if (saved.close_pending) {
      try { await this.closeWindow(receipt); }
      catch (_) { /* Preserve the exact close intent. */ }
    }
    if (this.stopped || snapshot.records.length === 0) { return; }
    coldResumeWork(snapshot, config.node_id);
    snapshot.config = config;
    const row = snapshot.records[0];
    const dispatch = JSON.parse(row.dispatch_json) as ProviderDispatch;
    requireValue(this.matches(dispatch, receipt), 'phone_screen_probe_original_journal_required');
    this.current = receipt;
    if (row.result_json.length === 0 && row.invocation_nonce.length > 0) {
      try {
        const result = this.native.read(config.session_id, receipt.operation_id);
        requireValue(quiescent(result), 'phone_screen_probe_cleanup_unconfirmed');
        row.result_json = JSON.stringify(await controlBlob(result));
        row.state = 'result_ready';
        await this.save(snapshot);
      } catch (_) { /* Attempt-only or unconfirmed native cleanup remains unknown. */ }
    }
    await new WorkEngine(snapshot, this).reconcile(row);
  }

  async run(): Promise<void> {
    const started = Date.now();
    this.deadline = started + CALLBACK_BUDGET_MS;
    const memberRaw: string = freshControlPreferences(this.context, 'mesh_work_v1').getSync('snapshot', '') as string;
    const controlRaw: string = freshControlPreferences(this.context, 'amita_control_runtime_v1').getSync('identity', '') as string;
    if (memberRaw.length === 0 || controlRaw.length === 0 || this.stopped) { return; }
    const member = JSON.parse(memberRaw) as WorkSnapshot;
    const control = JSON.parse(controlRaw) as ControlIdentity;
    if (member.config === null) { return; }
    validateWorkConfig(member.config, member.node_id);
    requireValue(control.format === 'amita-phone-control-runtime-identity/1' && control.node_id === member.node_id &&
      /^[A-Za-z0-9._:-]{1,160}$/.test(control.control_session_id) && control.control_session_id !== member.config.session_id,
      'phone_screen_probe_original_control_session_required');
    const runtime = await new TrustedRuntimeConfig(this.context).load(member.config);
    const work = runtime === null ? member.config : runtime.work;
    const config: WorkConfig = {
      format: work.format, node_id: work.node_id, session_id: control.control_session_id,
      resource_url: work.resource_url, mesh_id: work.mesh_id, authority_id: work.authority_id
    };
    validateWorkConfig(config, member.node_id);
    this.config = config;
    const binding = JSON.stringify([config.node_id, config.session_id, config.mesh_id, config.authority_id]);
    try { await this.runNew(binding, started + WINDOW_MS); }
    catch (_) { /* An older Source may not support the action. Keep original receipts. */ }
    if (!this.stopped && Date.now() < this.deadline) { await this.reconcile(binding); }
  }
}
