import { bundleManager, common } from '@kit.AbilityKit';
import { preferences } from '@kit.ArkData';
import { WorkSnapshot, validateWorkConfig } from '../core/WorkProtocol';
import { PhoneWorkTransport } from '../platform/PhoneWorkTransport';
import { NodeCredentialStore } from '../security/NodeCredentialStore';
import { TrustedRuntimeConfig } from '../update/TrustedRuntimeConfig';

interface ScheduledReport {
  session_id: string;
  run_id: string;
  started_at_ms: number;
  finished_at_ms: number;
  native_version_code: number;
  data_version: number;
  outcome: string;
}

interface ScheduledReceipt {
  format: string;
  node_id: string;
  report: ScheduledReport;
  observed_at_ms: number;
}

export class MaintenanceReceipt {
  private credentials: NodeCredentialStore = new NodeCredentialStore();
  private transport: PhoneWorkTransport = new PhoneWorkTransport(this.credentials);
  private context: common.Context;
  private stopped: boolean = false;

  constructor(context: common.Context) { this.context = context; }
  stop(): void { this.stopped = true; this.transport.stop(); }

  async report(id: string, started: number, finished: number, version: number, outcome: string,
    deadline: number): Promise<void> {
    const store = preferences.getPreferencesSync(this.context, { name: 'mesh_work_v1' });
    const raw = store.getSync('snapshot', '') as string;
    if (raw === '') { return; }
    const saved = JSON.parse(raw) as WorkSnapshot;
    if (saved.config === null) { return; }
    validateWorkConfig(saved.config, saved.node_id);
    const credential = await this.credentials.load();
    if (credential === null || credential.nodeId !== saved.node_id || !credential.scope?.includes('phone:node')) {
      return;
    }
    const signed = await new TrustedRuntimeConfig(this.context).load(saved.config);
    const config = signed === null ? saved.config : signed.work;
    const pkg = await bundleManager.getBundleInfoForSelf(bundleManager.BundleFlag.GET_BUNDLE_INFO_DEFAULT);
    const timeout = Math.min(4000, deadline - Date.now());
    if (this.stopped || timeout <= 0 || pkg.name !== 'org.personalassistant.mesh') { return; }
    const args: ScheduledReport = { session_id: config.session_id, run_id: id,
      started_at_ms: started, finished_at_ms: finished, native_version_code: pkg.versionCode,
      data_version: version, outcome: outcome };
    const reply = JSON.parse(await this.transport.requestText(config, saved.node_id,
      'mesh_phone_maintenance_observe', args, timeout)) as ScheduledReceipt;
    if (reply.format !== 'amita-phone-maintenance-observation/1' || reply.node_id !== saved.node_id ||
        reply.report.run_id !== id || reply.report.session_id !== config.session_id ||
        reply.report.native_version_code !== pkg.versionCode || reply.report.data_version !== version ||
        !Number.isSafeInteger(reply.observed_at_ms)) { throw new Error('maintenance_receipt_unconfirmed'); }
  }
}
