import { common } from '@kit.AbilityKit';
import { http } from '@kit.NetworkKit';
import { util } from '@kit.ArkTS';
import { NodeCredential, NodeCredentialStore } from '../security/NodeCredentialStore';
import { Artifact, BACKGROUND_BYTES, DataManifest, SMALL_ARTIFACT_BYTES, UpdateTrust,
  manifestRoutes, requireUpdate, sameRelease, validateTrust } from './Manifest';
import { UpdateDB, UpdateState } from './UpdateDB';
import { UpdateFiles } from './UpdateFiles';
import { verifyEnvelope } from './UpdateCrypto';
import { MaintenanceApiError } from '../maintenance/MaintenanceError';

// No request.agent dependency: safe to share with WorkScheduler Extension.
export class UpdateCoordinator {
  private context: common.Context;
  private activeRequest: http.HttpRequest | null = null;
  private stopped: boolean = false;
  private deadline: number = 0;
  private used: number = 0;
  private ownerAllowed: () => boolean = (): boolean => true;
  constructor(context: common.Context) { this.context = context; }
  cancel(): void {
    this.stopped = true;
    if (this.activeRequest !== null) { this.activeRequest.destroy(); this.activeRequest = null; }
  }
  private available(): void {
    requireUpdate(!this.stopped && Date.now() < this.deadline && this.ownerAllowed(), 'update_budget_or_stop');
  }
  private async get(url: string, credential: NodeCredential, limit: number): Promise<Uint8Array> {
    this.available();
    requireUpdate(this.used + limit <= BACKGROUND_BYTES, 'update_small_budget_exceeded');
    const transport: http.HttpRequest = http.createHttp();
    this.activeRequest = transport;
    try {
      const remaining: number = Math.max(1, Math.min(8000, this.deadline - Date.now()));
      const response: http.HttpResponse = await transport.request(url, {
        method: http.RequestMethod.GET, header: { 'Authorization': 'Bearer ' + credential.token, 'Accept': 'application/octet-stream' },
        expectDataType: http.HttpDataType.ARRAY_BUFFER, connectTimeout: remaining, readTimeout: remaining,
        usingCache: false, maxLimit: Math.max(1, limit), maxRedirects: 0
      });
      this.available();
      requireUpdate(response.responseCode === 200 && response.result instanceof ArrayBuffer, 'update_http_unavailable');
      const bytes: Uint8Array = new Uint8Array(response.result as ArrayBuffer);
      requireUpdate(bytes.length <= limit, 'update_http_budget_exceeded');
      this.used += bytes.length;
      return bytes;
    } finally {
      transport.destroy();
      if (this.activeRequest === transport) { this.activeRequest = null; }
    }
  }
  private async fetchManifest(trust: UpdateTrust, credential: NodeCredential): Promise<Uint8Array> {
    const routes: string[] = manifestRoutes(trust);
    for (let index: number = 0; index < routes.length; index++) {
      try { return await this.get(routes[index], credential, 65536); }
      catch (error) {
        this.available();
        if (index === routes.length - 1) { throw error as Error; }
      }
    }
    throw new Error('update_manifest_routes_invalid');
  }
  // Trusted in-process callers may reuse their existing update/self-maintenance
  // lease. No wire request supplies these objects or an owner string.
  async syncSmall(heldDB: UpdateDB | null = null, heldOwner: string = '', budgetMs: number = 90000,
    ownerAllowed: () => boolean = (): boolean => true): Promise<void> {
    requireUpdate(Number.isSafeInteger(budgetMs) && budgetMs >= 1 && budgetMs <= 90000, 'update_remaining_budget_required');
    this.stopped = false; this.deadline = Date.now() + budgetMs; this.used = 0;
    this.ownerAllowed = ownerAllowed;
    this.available();
    const db: UpdateDB = heldDB === null ? await UpdateDB.open(this.context) : heldDB;
    let owner: string = '';
    const timeout: number = setTimeout((): void => this.cancel(), budgetMs);
    try {
      owner = heldDB === null ? await db.acquire() : heldOwner;
      requireUpdate(owner.length > 0 && (await db.state()).lease === owner, 'update_original_lease_required');
      const state: UpdateState = await db.state();
      if (state.trust.length === 0) { return; }
      const credential: NodeCredential | null = await new NodeCredentialStore().load();
      requireUpdate(credential !== null, 'update_node_credential_required');
      const trust: UpdateTrust = JSON.parse(state.trust) as UpdateTrust;
      validateTrust(trust, (credential as NodeCredential).nodeId);
      if (!trust.enabled) { return; }
      await db.checked(owner);
      const bytes: Uint8Array = await this.fetchManifest(trust, credential as NodeCredential);
      const raw: string = new util.TextDecoder('utf-8', { fatal: true }).decodeToString(bytes);
      const manifest: DataManifest = await verifyEnvelope(raw, trust, state.highest);
      if (manifest.version === state.active) {
        const active: DataManifest = await verifyEnvelope(state.active_json, trust, 0, true);
        requireUpdate(sameRelease(manifest, active), 'update_version_equivocation');
        return;
      }
      if (state.pending.length > 0) {
        const pending: DataManifest = await verifyEnvelope(state.pending, trust, state.highest);
        requireUpdate(manifest.version >= pending.version &&
          (manifest.version !== pending.version || sameRelease(manifest, pending)), 'update_pending_version_changed');
      }
      if (manifest.version === state.highest && state.active < state.highest) {
        // Explicit local rollback remains in force until a strictly newer version.
        return;
      }
      await db.pending(raw, owner);
      const files: UpdateFiles = new UpdateFiles(this.context);
      for (let index: number = 0; index < manifest.artifacts.length; index++) {
        this.available();
        const item: Artifact = manifest.artifacts[index];
        if (item.size > SMALL_ARTIFACT_BYTES) { continue; }
        if (await files.valid(item)) { continue; }
        if (this.used + Math.max(1, item.size) > BACKGROUND_BYTES) { continue; }
        await files.accept(item, await this.get(item.url, credential as NodeCredential, Math.max(1, item.size)));
      }
      const small: boolean = manifest.artifacts.every((item: Artifact): boolean => item.size <= SMALL_ARTIFACT_BYTES);
      const total: number = manifest.artifacts.reduce((sum: number, item: Artifact): number => sum + item.size, 0);
      if (small && total <= BACKGROUND_BYTES) { await this.activateIfComplete(db, owner, raw, manifest, files); }
    } catch (error) {
      if (owner.length > 0) { await db.checked(owner, 'update_failed_old_version_retained'); }
      throw new MaintenanceApiError(error as Error);
    } finally {
      clearTimeout(timeout);
      if (heldDB === null) {
        if (owner.length > 0) { await db.release(owner); }
        await db.close();
      }
    }
  }
  async activateIfComplete(db: UpdateDB, owner: string, raw: string, manifest: DataManifest, files: UpdateFiles): Promise<boolean> {
    for (let index: number = 0; index < manifest.artifacts.length; index++) {
      if (!await files.valid(manifest.artifacts[index])) { return false; }
    }
    if (this.deadline > 0) { this.available(); }
    await db.activate(raw, manifest.version, owner);
    return true;
  }
  async rollback(): Promise<void> {
    const db: UpdateDB = await UpdateDB.open(this.context);
    let owner: string = '';
    try {
      owner = await db.acquire();
      const state: UpdateState = await db.state();
      requireUpdate(state.previous > 0 && state.trust.length > 0, 'update_no_previous_version');
      const trust: UpdateTrust = JSON.parse(state.trust) as UpdateTrust;
      const manifest: DataManifest = await verifyEnvelope(state.previous_json, trust, 0, true);
      const files: UpdateFiles = new UpdateFiles(this.context);
      for (let index: number = 0; index < manifest.artifacts.length; index++) {
        requireUpdate(await files.valid(manifest.artifacts[index]), 'update_previous_incomplete');
      }
      await db.rollback(owner);
    } finally { if (owner.length > 0) { await db.release(owner); } await db.close(); }
  }
}
