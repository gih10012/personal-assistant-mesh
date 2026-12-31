import { common } from '@kit.AbilityKit';
import { preferences } from '@kit.ArkData';
import { util } from '@kit.ArkTS';
import { Blob, requireValue } from '../core/Protocol';
import {
  PhoneResponse, ProviderDispatch, WorkConfig, WorkEngine, WorkHost, WorkRecord, WorkSnapshot,
  coldResumeWork, freshWorkSnapshot, validateWorkConfig, workspaceAction
} from '../core/WorkProtocol';
import { NodeCredential, NodeCredentialStore } from '../security/NodeCredentialStore';
import { NativeServices } from './NativeServices';
import { RescueSnapshot, rescueSnapshot } from '../core/RescueStatus';
import { PhoneWorkTransport } from './PhoneWorkTransport';
import { TrustedRuntimeConfig } from '../update/TrustedRuntimeConfig';
import { FOREGROUND_WORK_JOURNAL, ownsWork, readWorkJournal, releaseWorkspaceWorkLock, saveWorkJournal,
  tryWorkspaceWorkLock } from './WorkspaceWorkJournal';
import { scheduleUpdates } from '../background/Schedule';

interface RegistrationReceipt {
  format: string; operation_id: string; authority_id: string; publication_sha256: string; registry_ref: string;
}
interface BootstrapEnrollment {
  node_id: string; mesh_id: string; authority_id: string; operation_id: string;
  request_sha256: string; registration_receipt: RegistrationReceipt;
}
interface BootstrapCredential { kind: string; token: string; scope: string[]; expires_at?: number; }
interface SessionStatusRequest { session_id: string; }
interface WorkBootstrap {
  format: string; config: WorkConfig; credential: BootstrapCredential; enrollment: BootstrapEnrollment;
}
export class WorkStatus {
  configured: boolean = false;
  connection: string = 'unconfigured';
  presence_expires_at: number = 0;
  discovery_at: number = 0;
  tasks: number = 0;
  settled: number = 0;
  unknown: number = 0;
  pending_results: number = 0;
  error: string = '';
  runtime_config_error: string = '';
  task_states: WorkTaskStatus[] = [];
}
export interface WorkTaskStatus {
  task_id: string; task_epoch: number; operation_id: string; state: string;
  remote_state: string; lease_deadline: number;
}

// The foreground UI owns this loop and its control state.
export class WorkClient implements WorkHost {
  private native: NativeServices;
  private credentials: NodeCredentialStore = new NodeCredentialStore();
  private transport: PhoneWorkTransport = new PhoneWorkTransport(this.credentials);
  private engine: WorkEngine | null = null;
  private foreground: boolean = false;
  private closed: boolean = false;
  private busy: boolean = false;
  private connected: boolean = false;
  private announced: string = '';
  private reconcileCursor: number = 0;
  private timer: number = -1;
  private notify: (status: string) => void;
  private state: WorkStatus = new WorkStatus();
  private context: common.Context;
  private runtimeChecked: number = 0;
  private workspaceChecked: number = 0;
  private rescueGeneration: number = 0;

  constructor(context: common.UIAbilityContext, native: NativeServices, notify: (status: string) => void) {
    this.context = context;
    this.native = native; this.notify = notify;
  }
  async initialize(): Promise<void> {
    let snapshot = readWorkJournal(this.context, false);
    if (snapshot === null) {
      const store = preferences.getPreferencesSync(this.context, { name: FOREGROUND_WORK_JOURNAL });
      const saved = store.getSync('snapshot', '') as string;
      snapshot = saved.length === 0 ? freshWorkSnapshot(this.native.snapshot.node_id) : JSON.parse(saved) as WorkSnapshot;
    }
    coldResumeWork(snapshot, this.native.snapshot.node_id);
    this.engine = new WorkEngine(snapshot, this);
    await this.save(snapshot); this.publish();
    this.timer = setInterval(() => { this.tick(); }, 10000);
    if (snapshot.config !== null) { scheduleUpdates(this.context).catch((): void => {}); }
  }
  async save(snapshot: WorkSnapshot): Promise<void> {
    saveWorkJournal(this.context, false, snapshot);
    // Compatibility mirror for existing read-only consumers and installed predecessors.
    const store = preferences.getPreferencesSync(this.context, { name: FOREGROUND_WORK_JOURNAL });
    store.putSync('snapshot', JSON.stringify(snapshot)); await store.flush();
  }
  id(): string { return util.generateRandomUUID(); }
  now(): number { return Math.floor(Date.now() / 1000); }
  permission(dispatch: ProviderDispatch): string { return this.native.workPermission(dispatch); }
  allowed(dispatch: ProviderDispatch, permissionContext?: string): boolean {
    return !this.closed && this.foreground && this.native.workAllowed(dispatch, permissionContext);
  }
  async execute(dispatch: ProviderDispatch): Promise<Blob> {
    requireValue(this.foreground && this.state.presence_expires_at > this.now(), 'mesh_work_presence_required');
    return this.native.executeWorkDispatch(dispatch);
  }
  chatConfiguration(): WorkConfig | null {
    return this.engine === null ? null : this.engine.snapshot.config;
  }
  async exchange(action: string, args: Object): Promise<PhoneResponse> {
    const config: WorkConfig | null = (this.engine as WorkEngine).snapshot.config;
    requireValue(config !== null, 'mesh_work_secure_transport_required');
    return this.transport.request(config as WorkConfig, this.native.snapshot.node_id, action, args);
  }
  async readRescueStatus(): Promise<RescueSnapshot> {
    const config = this.chatConfiguration();
    if (config === null || this.closed || !this.foreground || !this.connected ||
      this.state.presence_expires_at <= this.now()) { throw new Error('rescue_session_required'); }
    const request: SessionStatusRequest = { session_id: config.session_id };
    const generation = this.rescueGeneration;
    const started = Date.now();
    const response = await this.exchange('mesh_rescue_status', request);
    if (this.closed || !this.foreground || !this.connected || this.rescueGeneration !== generation ||
      this.chatConfiguration() !== config ||
      this.state.presence_expires_at <= this.now()) { throw new Error('rescue_session_changed'); }
    return rescueSnapshot(config, response, Date.now() - started);
  }

  async bindBootstrap(raw: string): Promise<void> {
    requireValue(this.foreground && !this.busy && raw.length <= 131072 && this.engine !== null,
      'mesh_work_foreground_configuration_required');
    const value: WorkBootstrap = JSON.parse(raw) as WorkBootstrap;
    requireValue(value.format === 'mesh-phone-bootstrap/1', 'mesh_work_bootstrap_invalid');
    validateWorkConfig(value.config, this.native.snapshot.node_id);
    const binding: BootstrapEnrollment = value.enrollment;
    const receipt: RegistrationReceipt = binding.registration_receipt;
    requireValue(binding.node_id === value.config.node_id && binding.mesh_id === value.config.mesh_id &&
      binding.authority_id === value.config.authority_id && /^[0-9a-f]{64}$/.test(binding.request_sha256) &&
      receipt.format === 'mesh-enrollment-registration/1' && receipt.operation_id === binding.operation_id &&
      receipt.authority_id === binding.authority_id && /^[0-9a-f]{64}$/.test(receipt.publication_sha256) &&
      typeof receipt.registry_ref === 'string' && receipt.registry_ref.length > 0,
      'mesh_work_original_registration_required');
    this.native.verifyWorkBinding(value.config, binding.operation_id, binding.request_sha256);
    const old: WorkConfig | null = (this.engine as WorkEngine).snapshot.config;
    requireValue(old === null || old.node_id === value.config.node_id && old.session_id === value.config.session_id &&
      old.mesh_id === value.config.mesh_id && old.authority_id === value.config.authority_id,
      'mesh_work_original_session_changed');
    requireValue(value.credential.kind === 'bearer' && typeof value.credential.token === 'string' &&
      value.credential.token.length >= 32 && !/\s/.test(value.credential.token) &&
      Array.isArray(value.credential.scope) && value.credential.scope.includes('phone:node'),
      'mesh_work_node_credential_invalid');
    const credential: NodeCredential = { nodeId: value.config.node_id, token: value.credential.token,
      scope: value.credential.scope };
    if (value.credential.expires_at !== undefined) {
      requireValue(Number.isFinite(value.credential.expires_at) && value.credential.expires_at > this.now(),
        'mesh_work_node_credential_expired');
      credential.expiresAt = value.credential.expires_at;
    }
    this.busy = true;
    try {
      this.rescueGeneration++;
      await this.credentials.save(credential);
      (this.engine as WorkEngine).snapshot.config = value.config;
      await this.save((this.engine as WorkEngine).snapshot);
      this.connected = false; this.state.error = ''; this.publish();
    } finally { this.busy = false; }
    scheduleUpdates(this.context).catch((): void => {});
    await this.tick();
  }
  setForeground(value: boolean): void {
    if (value !== this.foreground) { this.workspaceChecked = 0; this.rescueGeneration++; }
    this.foreground = value; this.native.setForeground(value);
    if (!value) { this.state.connection = 'suspended'; }
    this.publish(); this.tick();
  }
  refresh(): void { this.tick(); }
  close(): void {
    this.closed = true; this.foreground = false; this.native.setForeground(false);
    if (this.timer !== -1) { clearInterval(this.timer); this.timer = -1; }
    this.tick();
  }
  status(): string { return JSON.stringify(this.state); }
  private publish(): void {
    const engine: WorkEngine | null = this.engine;
    this.state.configured = engine !== null && engine.snapshot.config !== null;
    if (engine !== null) {
      this.state.tasks = engine.snapshot.records.length;
      this.state.settled = engine.snapshot.records.filter((row: WorkRecord): boolean => row.state === 'settled').length;
      this.state.unknown = engine.snapshot.records.filter((row: WorkRecord): boolean => row.state === 'unknown').length;
      this.state.pending_results = engine.snapshot.records.filter((row: WorkRecord): boolean => row.result_json.length > 0 && row.state !== 'settled').length;
      this.state.task_states = engine.snapshot.records.map((row: WorkRecord): WorkTaskStatus => {
        const dispatch: ProviderDispatch = JSON.parse(row.dispatch_json) as ProviderDispatch;
        return { task_id: row.task_id, task_epoch: row.task_epoch, operation_id: row.operation_id,
          state: row.state, remote_state: row.last_remote_state, lease_deadline: dispatch.deadline as number };
      });
    }
    this.notify(this.status());
  }
  private observe(response: PhoneResponse): void {
    if (response.session === undefined || response.session.network === undefined ||
      !Number.isFinite(response.session.network.expires_at)) {
      throw new Error('mesh_work_presence_response_required');
    }
    this.state.presence_expires_at = response.session.network.expires_at;
    this.state.connection = response.session.network.state;
  }
  private async refreshWorkspace(config: WorkConfig): Promise<void> {
    this.workspaceChecked = Date.now();
    try {
      const request: SessionStatusRequest = { session_id: config.session_id };
      const response = await this.exchange('mesh_phone_workspace_status', request);
      const policy = response.workspace;
      this.native.setWorkspaceEnabled(this.foreground && !this.closed &&
        response.format === 'mesh-interactive-node/1' && response.mesh_id === config.mesh_id &&
        policy !== undefined && policy.format === 'amita-phone-workspace/1' && policy.enabled === true &&
        policy.capability_id === config.node_id + ':workspace-files-v1' && policy.epoch === 1);
    } catch (_) { this.native.setWorkspaceEnabled(false); }
  }
  private async runDispatch(engine: WorkEngine, dispatch: ProviderDispatch): Promise<void> {
    if (!workspaceAction(dispatch.selection?.action ?? '')) { await engine.run(dispatch); return; }
    const lock = tryWorkspaceWorkLock(this.context);
    if (lock < 0) { return; }
    try {
      const scheduled = readWorkJournal(this.context, true);
      if (scheduled !== null) { requireValue(scheduled.node_id === engine.snapshot.node_id, 'mesh_work_original_node_required'); }
      if (!ownsWork(scheduled, dispatch)) { await engine.run(dispatch); }
    } finally { releaseWorkspaceWorkLock(lock); }
  }
  async tick(): Promise<void> {
    if (this.busy || this.engine === null || this.engine.snapshot.config === null) { return; }
    this.busy = true;
    const engine: WorkEngine = this.engine;
    try {
      if (this.foreground && Date.now() - this.runtimeChecked >= 30000) {
        this.runtimeChecked = Date.now();
        try {
          const runtime = await new TrustedRuntimeConfig(this.context).load(engine.snapshot.config as WorkConfig);
          if (runtime !== null && runtime.work.resource_url !== (engine.snapshot.config as WorkConfig).resource_url) {
            engine.snapshot.config = runtime.work;
            await this.save(engine.snapshot);
            this.connected = false;
          }
          this.state.runtime_config_error = '';
        } catch (_) { this.state.runtime_config_error = 'mesh_work_signed_runtime_rejected_old_route_retained'; }
      }
      if (!this.foreground || this.closed) {
        // Best effort withdrawal; local execution stops immediately even offline.
        if (this.connected || engine.snapshot.pending_control !== null) { this.observe(await engine.control(false, [])); }
        this.connected = false; this.state.connection = 'suspended'; return;
      }
      if (Date.now() - this.workspaceChecked >= 30000) {
        await this.refreshWorkspace(engine.snapshot.config as WorkConfig);
      }
      // A background transition during a status request must not announce a
      // new foreground presence. A late connect only needs its withdrawal.
      if (!this.foreground || this.closed) { return; }
      const capabilities: string[] = this.native.workCapabilities();
      this.observe(this.connected ? await engine.control(true, capabilities) : await engine.connect(capabilities));
      this.connected = true; this.announced = capabilities.join('|');
      if (!this.foreground || this.closed) { this.state.connection = 'suspended'; return; }
      if (this.now() - this.state.discovery_at >= 30) { await engine.discover(); this.state.discovery_at = this.now(); }
      // A stale journal can only inspect/report its original receipt, never execute.
      let reconciled: number = 0;
      for (let i: number = 0; i < engine.snapshot.records.length && this.foreground && reconciled < 4; i++) {
        this.reconcileCursor = this.reconcileCursor % engine.snapshot.records.length;
        const row: WorkRecord = engine.snapshot.records[this.reconcileCursor++];
        if (row.state !== 'settled') { await engine.reconcile(row); reconciled++; }
      }
      this.state.error = '';
      if (this.foreground && this.native.workCapabilities().length > 0 && this.state.presence_expires_at > this.now()) {
        const dispatch: ProviderDispatch[] = await engine.pull();
        for (let i: number = 0; i < dispatch.length && i < 4 && this.foreground; i++) {
          try { await this.runDispatch(engine, dispatch[i]); }
          catch (error) { this.state.error = 'mesh_work_dispatch_unavailable_original_preserved'; }
        }
      }
    } catch (error) {
      this.rescueGeneration++;
      this.connected = false; this.state.connection = this.foreground ? 'unreachable' : 'suspended';
      this.native.setWorkspaceEnabled(false); this.workspaceChecked = 0;
      this.state.error = 'mesh_work_connection_or_receipt_unconfirmed';
    } finally {
      this.busy = false; this.publish();
      // Catch a visibility/permission change that arrived during an HTTP call.
      if ((!this.foreground || this.closed) && this.connected) { this.tick(); }
      else if (this.foreground && this.connected && this.announced !== this.native.workCapabilities().join('|')) { this.tick(); }
    }
  }
}
