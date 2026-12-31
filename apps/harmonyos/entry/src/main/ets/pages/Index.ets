import { common } from '@kit.AbilityKit';
import { notificationManager } from '@kit.NotificationKit';
import { NativeServices } from '../platform/NativeServices';
import { WorkClient, WorkStatus, WorkTaskStatus } from '../platform/WorkClient';
import { MaintenanceService } from '../update/MaintenanceService';
import { OwnerSetup } from '../core/SetupProtocol';
import { UpdateTrust, validateTrust } from '../update/Manifest';
import { WorkConfig } from '../core/WorkProtocol';
import { RescueSnapshot } from '../core/RescueStatus';
import { RescuePanel } from './RescuePanel';
import { PhoneFeatures } from './PhoneFeatures';
import { ComputerUsePanel } from '../control/ComputerUsePanel';
import { ChatHome } from './ChatHome';
import { PhoneChatClient } from '../chat/PhoneChatClient';
import { CHAT_MAX_FILES, ChatApproval, ChatAttachment, ChatLocation, ChatRow, ChatView, chatStatusLabel,
  initialChatView, navigableRow } from '../chat/ChatState';
import { MeshContinuation } from '../entryability/MeshContinuation';
import { ContinuationPosition } from '../entryability/ContinuationPosition';

@Entry
@Component
struct Index {
  @StorageLink('meshForeground') @Watch('onVisibilityChanged') foreground: boolean = false;
  @StorageProp('meshContinuationReceived') @Watch('restorePosition') continuationSerial: number = 0;
  @StorageLink('meshUpdateStatus') updateStatus: string = '尚未配置维护';
  @StorageLink('meshPushState') pushState: string = '';
  @State nodeId: string = '正在读取应用私有身份';
  @State status: string = '未配置；未注册 Mesh';
  @State enrollment: string = '';
  @State endpoint: string = '';
  @State token: string = '';
  @State challenge: string = '';
  @State relayConfig: string = '';
  @State operationId: string = '';
  @State output: string = '';
  @State share: boolean = false;
  @State ready: boolean = false;
  @State workBootstrap: string = '';
  @State workStatus: string = '未配置持续出站任务连接';
  @State workTasks: string = '';
  @State workOnline: boolean = false;
  @State rescueRevision: number = 0;
  private rescueBinding: WorkConfig | null = null;
  @State updateConfig: string = '';
  @State maintenanceEnabled: boolean = false;
  @State importing: boolean = false;
  @State importedRelayReady: boolean = false;
  @State memberConfigured: boolean = false;
  @State memberMeshId: string = '';
  @State @Watch('publishPosition') settingsLevel: number = 0;
  @State @Watch('restorePosition') chatView: ChatView = initialChatView();
  @State selectedTask: string = '';
  @State chatAnchor: string = '';
  @State waitingForPosition: boolean = false;
  @State incrementalOnlySerial: number = -1;
  @State historyView: ChatView | null = null;
  private locationSerial: number = -1;
  private lookupGeneration: number = 0;
  private locating: boolean = false;
  private locateAfter: number = 0;
  private visibleEvent: string = '';
  @State chatDraft: string = '';
  @State draftSaveFailed: boolean = false;
  @State chatAttachments: ChatAttachment[] = [];
  @State chatNotice: string = '';
  @State chatReady: boolean = false;
  @State chatPicking: boolean = false;
  @State chatSaving: boolean = false;
  @State chatDeciding: boolean = false;
  private importedRelayToken: string = '';
  private native: NativeServices | null = null;
  private work: WorkClient | null = null;
  private maintenance: MaintenanceService | null = null;
  private chat: PhoneChatClient | null = null;

  aboutToAppear(): void { this.initialize(); }
  private async initialize(): Promise<void> {
    try {
      const context: common.UIAbilityContext = this.getUIContext().getHostContext() as common.UIAbilityContext;
      this.native = new NativeServices(context);
      await this.native.initialize();
      this.native.setForeground(this.foreground);
      this.nodeId = this.native.snapshot.node_id;
      this.enrollment = this.native.snapshot.enrollment_json;
      this.work = new WorkClient(context, this.native, (value: string): void => { this.showWorkStatus(value); });
      await this.work.initialize();
      this.work.setForeground(this.foreground);
      this.openChat();
      this.maintenance = new MaintenanceService(context);
      const maintenanceStatus = await this.maintenance.status();
      this.maintenanceEnabled = maintenanceStatus.enabled;
      AppStorage.setOrCreate('meshUpdateStatus', JSON.stringify(maintenanceStatus));
      this.ready = true;
      this.status = this.memberConfigured ? 'AMITA 成员身份已恢复' : '身份已恢复；等待加入 AMITA';
    } catch (error) { this.status = '私有状态不可用，保留原记录；不自动初始化替代身份'; }
  }
  private showWorkStatus(raw: string): void {
    const value: WorkStatus = JSON.parse(raw) as WorkStatus;
    this.memberConfigured = value.configured;
    const binding = this.work?.chatConfiguration() ?? null;
    if (this.rescueBinding !== binding) {
      this.rescueBinding = binding;
      this.rescueRevision++;
    }
    this.workOnline = value.connection === 'online' && value.presence_expires_at > Date.now() / 1000;
    this.memberMeshId = binding?.mesh_id ?? '';
    this.restorePosition();
    this.workStatus = '连接：' + value.connection + ' · 完成 ' + value.settled + '/' + value.tasks +
      ' · 待核对 ' + value.unknown + ' · 待回传 ' + value.pending_results;
    if (value.runtime_config_error.length > 0) { this.workStatus += ' · 新运行配置被拒绝，保留原路由'; }
    this.workTasks = value.task_states.map((row: WorkTaskStatus): string =>
      row.task_id + ' · ' + row.state + ' · 原任务期次 ' + row.task_epoch +
      ' · 租约截至 ' + new Date(row.lease_deadline * 1000).toLocaleString()).join('\n');
  }
  async maintain(action: string): Promise<void> {
    try {
      const service: MaintenanceService = this.maintenance as MaintenanceService;
      if (action === 'configure') { await service.configureTrusted(this.updateConfig, this.nodeId); }
      else if (action === 'sync') { await service.syncForeground(); }
      else if (action === 'rollback') { await service.rollback(); }
      else { await service.setEnabled(this.maintenanceEnabled); }
      AppStorage.setOrCreate('meshUpdateStatus', JSON.stringify(await service.status()));
      this.status = '维护状态已更新；大文件与系统后台回调按实际回执显示';
    } catch (error) { this.status = '维护未确认；保留旧版本与原下载记录'; }
  }
  aboutToDisappear(): void {
    this.resetLookup();
    this.clearHistory();
    MeshContinuation.publish('', '');
    this.clearImportedRelayToken();
    this.clearSetupText();
    if (this.chat !== null) {
      this.chat.setForeground(false);
      this.keepChatDraft();
      this.chat = null;
      this.chatReady = false;
    }
    if (this.work !== null) { this.work.close(); }
  }
  onVisibilityChanged(): void {
    if (this.native !== null) { this.native.setForeground(this.foreground); }
    if (this.work !== null) { this.work.setForeground(this.foreground); }
    if (this.chat !== null) { this.chat.setForeground(this.foreground); }
    this.restorePosition();
    if (!this.foreground) {
      this.keepChatDraft();
      this.share = false; this.clearImportedRelayToken(); this.clearSetupText();
      this.status = '后台/熄屏暂停 Mesh 新调用；原请求与未知状态保留';
    }
  }

  private rememberInteraction(): void {
    if (!this.foreground) { return; }
    AppStorage.setOrCreate<number>('amitaInteractionAt', Date.now());
    MeshContinuation.cancelPending();
    this.resetLookup();
  }

  private resetLookup(): void {
    this.lookupGeneration++;
    this.locating = false;
    this.locateAfter = 0;
    this.waitingForPosition = false;
  }

  private clearHistory(): void {
    if (!this.historyView) { return; }
    this.historyView = null;
    this.selectedTask = '';
    this.chatAnchor = '';
    this.visibleEvent = '';
  }

  private syncedMember(): boolean {
    return this.foreground && this.memberConfigured && this.memberMeshId !== '' &&
      this.chatView.syncedMeshId === this.memberMeshId;
  }

  private selectedRow(taskId: string): ChatRow | undefined {
    const matches = (this.historyView ?? this.chatView).rows.filter((row: ChatRow): boolean =>
      row.source === 'message' && row.task_id === taskId);
    return matches.length === 1 ? matches[0] : undefined;
  }

  private viewTask(taskId: string): void {
    const row = this.selectedRow(taskId);
    if (taskId !== '' && row === undefined) { return; }
    this.selectedTask = taskId;
    if (taskId !== '' && row !== undefined) { this.chatAnchor = row.event_id; }
    this.publishPosition();
  }

  publishPosition(): void {
    if (!this.syncedMember() || this.settingsLevel !== 0) {
      MeshContinuation.publish('', '');
      return;
    }
    if (this.selectedTask && this.selectedRow(this.selectedTask) !== undefined) {
      MeshContinuation.publish(this.memberMeshId, 'tasks', '', this.selectedTask);
      return;
    }
    const visible = (this.historyView ?? this.chatView).rows.find((row: ChatRow): boolean =>
      row.event_id === this.visibleEvent && navigableRow(row));
    MeshContinuation.publish(this.memberMeshId, 'chat', visible?.event_id ?? '');
  }

  private async locatePosition(hint: ContinuationPosition): Promise<void> {
    const client = this.chat;
    if (!client || this.locating || this.incrementalOnlySerial === this.continuationSerial ||
        Date.now() < this.locateAfter) { return; }
    this.locating = true;
    const generation = this.lookupGeneration;
    let location: ChatLocation | null = null;
    let failure = '';
    try {
      location = await client.locate(hint.eventId, hint.taskId);
    } catch (error) { failure = (error as Error).message; }
    if (generation !== this.lookupGeneration) { return; }
    this.locating = false;
    if (client !== this.chat || !this.syncedMember() || this.memberMeshId !== hint.meshId ||
        this.locationSerial !== this.continuationSerial) { return; }
    if (failure === 'chat_location_unsupported') {
      // Keep using the incremental feed for this hint, even after reconnecting.
      this.incrementalOnlySerial = this.continuationSerial;
      return;
    }
    if (failure === 'chat_network_unavailable' || failure === 'chat_request_timeout') {
      this.locateAfter = Date.now() + 5000;
      return;
    }
    // Recheck the OS hint after I/O. Never consume a replacement or extend
    // the original five-minute lifetime while disconnected or cancelled.
    const position = MeshContinuation.take(this.memberMeshId, (pending: ContinuationPosition): boolean =>
      pending.panel === hint.panel && pending.eventId === hint.eventId && pending.taskId === hint.taskId);
    this.resetLookup();
    if (position === null) { return; }
    if (location === null) {
      this.chatNotice = failure === 'chat_location_oversized' ? '原记录过大，无法在此显示' :
        '本机无法定位原记录，已保留当前对话';
      return;
    }
    const preview = initialChatView();
    preview.rows = location.rows;
    this.historyView = preview;
    this.selectedTask = position.taskId;
    this.chatAnchor = location.anchor;
    this.visibleEvent = location.anchor;
    this.settingsLevel = 0;
    this.publishPosition();
  }

  restorePosition(): void {
    if (this.locationSerial !== this.continuationSerial) {
      this.locationSerial = this.continuationSerial;
      this.resetLookup();
      this.clearHistory();
    }
    if (!this.syncedMember()) {
      this.resetLookup();
      this.clearHistory();
      this.publishPosition();
      return;
    }
    if (this.historyView) { this.publishPosition(); return; }
    if (this.selectedTask && this.selectedRow(this.selectedTask) === undefined) { this.selectedTask = ''; }
    let waiting = false;
    const position = MeshContinuation.take(this.memberMeshId, (hint: ContinuationPosition): boolean => {
      waiting = hint.panel === 'tasks' ? !hint.taskId || this.selectedRow(hint.taskId) === undefined :
        hint.eventId !== '' && !this.chatView.rows.some((row: ChatRow): boolean =>
          row.event_id === hint.eventId && navigableRow(row));
      if (waiting && (hint.eventId || hint.taskId)) { this.locatePosition(hint); }
      return !waiting;
    });
    this.waitingForPosition = waiting;
    if (!waiting && this.locating) { this.resetLookup(); }
    if (position !== null) {
      this.settingsLevel = 0;
      this.selectedTask = position.taskId;
      this.chatAnchor = position.panel === 'tasks' ? this.selectedRow(position.taskId)?.event_id ?? '' : position.eventId;
      this.visibleEvent = this.chatAnchor;
    }
    this.publishPosition();
  }

  private setSharing(value: boolean): void {
    this.share = value;
    if (this.native !== null) { this.native.setSharing(value); }
    if (this.work !== null) { this.work.refresh(); }
  }
  private clearSetupText(): void {
    this.enrollment = ''; this.relayConfig = ''; this.workBootstrap = '';
    this.updateConfig = ''; this.token = ''; this.challenge = '';
  }
  async importSetup(): Promise<void> {
    if (this.importing) { return; }
    this.importing = true;
    this.clearImportedRelayToken();
    this.clearSetupText();
    this.setSharing(false);
    let phase: string = '读取设备配置';
    try {
      const value: OwnerSetup | null = await (this.native as NativeServices).readOwnerSetup();
      if (value === null) { this.status = '已取消配置选择；共享保持关闭'; return; }
      if (value.phase === 'enrollment') {
        phase = '核对原入网身份';
        await (this.native as NativeServices).bindEnrollment(value.enrollment_json);
        phase = '核对原登记请求';
        this.operationId = await (this.native as NativeServices).bindRelay(value.relay_json);
        phase = '确认前台状态';
        if (!this.foreground) { throw new Error('mesh_owner_setup_foreground_required'); }
        this.importedRelayToken = value.relay_token;
        this.importedRelayReady = true;
        this.status = '入网配置已导入；连接与登记仍以原协议回执为准；未领取挑战或开启共享。凭据仅供下一次手动 relay 动作，离开前台即清除';
      } else {
        phase = '核对维护信任配置';
        // ConfigureTrusted normally honours enabled. Import may pin trust only;
        // scheduling still requires the separate local maintenance switch.
        if (value.update_trust_json.length > 0) {
          const trust: UpdateTrust = JSON.parse(value.update_trust_json) as UpdateTrust;
          validateTrust(trust, this.nodeId);
          if (trust.enabled) { throw new Error('mesh_owner_setup_maintenance_must_be_disabled'); }
        }
        phase = '绑定已登记成员';
        await (this.work as WorkClient).bindBootstrap(value.work_bootstrap_json);
        if (this.chat !== null) { this.chat.refresh(); }
        if (value.update_trust_json.length > 0) {
          phase = '保存维护信任配置';
          await (this.maintenance as MaintenanceService).configureTrusted(value.update_trust_json, this.nodeId);
          this.maintenanceEnabled = false;
          AppStorage.setOrCreate('meshUpdateStatus', JSON.stringify(await (this.maintenance as MaintenanceService).status()));
        }
        this.status = '成员配置已导入；节点凭据由原协议核验后存入Asset。实际连接见下方；共享保持关闭';
      }
    } catch (error) {
      this.clearImportedRelayToken();
      const code: string = (error as Error).message;
      const known: string[] = ['mesh_owner_setup_read_unavailable', 'mesh_owner_setup_foreground_required',
        'mesh_owner_binding_unavailable', 'mesh_original_enrollment_changed', 'mesh_contract_invalid',
        'mesh_relay_owner_config_required', 'mesh_relay_config_invalid', 'mesh_relay_original_operation_changed',
        'mesh_owner_enrollment_digest_unavailable', 'mesh_owner_enrollment_storage_unavailable',
        'mesh_work_foreground_configuration_required', 'mesh_work_bootstrap_invalid',
        'mesh_work_original_registration_required', 'mesh_work_original_enrollment_required',
        'mesh_work_original_enrollment_result_required', 'mesh_work_original_session_changed',
        'mesh_work_node_credential_invalid', 'mesh_work_node_credential_expired',
        'mesh_node_credential_invalid', 'mesh_asset_secret_too_large'];
      this.status = phase + '未确认' + (known.includes(code) ? '（' + code + '）' : '') +
        '；原身份、任务与成果保留，共享关闭';
    } finally {
      this.clearSetupText();
      this.setSharing(false);
      this.importing = false;
    }
  }
  private clearImportedRelayToken(): void {
    this.importedRelayToken = ''; this.importedRelayReady = false;
  }
  private relayToken(): string { return this.token.length > 0 ? this.token : this.importedRelayToken; }
  private relayFailure(error: Error): string {
    // Match exact locally generated codes only. Never display an arbitrary
    // exception message: transport/parser errors can contain private input.
    switch (error.message) {
      case 'mesh_operation_busy': return '前置检查未通过：mesh_operation_busy';
      case 'mesh_relay_original_operation_not_found': return '前置检查未通过：mesh_relay_original_operation_not_found';
      case 'mesh_foreground_required': return '前置检查未通过：mesh_foreground_required';
      case 'mesh_scoped_credential_required': return '前置检查未通过：mesh_scoped_credential_required';
      case 'mesh_local_owner_consent_required': return '前置检查未通过：mesh_local_owner_consent_required';
      case 'mesh_no_redirect_transport_requires_api23': return '前置检查未通过：mesh_no_redirect_transport_requires_api23';
      default: return '原请求未确认或权限不可用；本地成果保留，后续只查原状态，不换 ID 重做';
    }
  }
  async bindWork(): Promise<void> {
    try {
      await (this.work as WorkClient).bindBootstrap(this.workBootstrap);
      if (this.chat !== null) { this.chat.refresh(); }
      this.status = '持续出站连接已配置；原节点凭据存入Asset，前台按本人授权领取原分配';
    } catch (error) { this.status = '持续连接配置未确认；原身份、任务、unknown和结果均保留'; }
    finally { this.workBootstrap = ''; }
  }
  async bind(): Promise<void> {
    try { await (this.native as NativeServices).bindEnrollment(this.enrollment); this.status = '原入网身份已绑定；待路径验证与独立挑战'; }
    catch (error) { this.status = '身份/原绑定不匹配；未替换或清除旧记录'; }
  }
  async connect(): Promise<void> {
    try { await (this.native as NativeServices).connect(this.endpoint, this.token); this.status = '原 peer/authority 路径验证通过；不等于已注册/已授权'; }
    catch (error) { this.status = '连接或原 peer 验证失败；未改路、未重放旧请求'; }
    finally { this.token = ''; }
  }
  async choose(): Promise<void> {
    this.setSharing(false);
    try { await (this.native as NativeServices).chooseDocument(); this.share = false; this.status = '选择完成/取消；仍需本人允许本次文件能力'; }
    catch (error) { this.status = '文件选择不可用；不请求全盘/照片/联系人权限'; }
  }
  async execute(): Promise<void> {
    try { this.output = await (this.native as NativeServices).executeApprovedChallenge(this.challenge); this.status = '完整 provider-reported 成果已保存，等待原 Mesh 独立核验'; }
    catch (error) { this.status = '未完成；按原 operation ID 查询，禁止换 ID 自动重做'; }
  }
  async bindRelay(): Promise<void> {
    try {
      this.operationId = await (this.native as NativeServices).bindRelay(this.relayConfig);
      this.status = '原 relay/任务/epoch/nonce 已绑定；没有清除旧 unknown；凭据另填且只在内存';
    } catch (error) { this.status = '原 relay 配置不匹配；未换 URL、身份或清除旧记录'; }
  }
  async runRelay(): Promise<void> {
    try {
      this.output = await (this.native as NativeServices).runRelay(this.operationId, this.relayToken());
      this.status = '原 relay 动作完成；仅明确许可才执行，完整结果保留；状态见下方，不等于已注册';
    } catch (error) { this.status = this.relayFailure(error as Error); }
    finally { this.token = ''; this.clearImportedRelayToken(); }
  }
  async submitRelay(): Promise<void> {
    try {
      this.output = await (this.native as NativeServices).submitRelayOriginalResult(this.operationId, this.relayToken());
      this.status = '原结果首次回传/状态查回完成；结果 POST 若曾 attempted/unknown，本次只读查状态';
    } catch (error) { this.status = '回传未确认；完整本地结果仍可查，只查原状态，不自动重复上传'; }
    finally { this.token = ''; this.clearImportedRelayToken(); }
  }
  async queryRelay(): Promise<void> {
    try {
      this.output = await (this.native as NativeServices).queryRelayStatus(this.operationId, this.relayToken());
      this.status = '远端原状态已查回；哈希一致才确认接收，不将本地 unknown 重新执行';
    } catch (error) { this.status = '原状态暂不可查；未执行、重传或改投其他入口；本地结果仍可读'; }
    finally { this.token = ''; this.clearImportedRelayToken(); }
  }
  query(): void {
    try { this.output = (this.native as NativeServices).originalResult(this.operationId); }
    catch (error) { this.status = '原记录未找到，不代表未执行；没有重试'; }
  }
  inventory(): void {
    try { this.output = JSON.stringify((this.native as NativeServices).adaptationReport()); }
    catch (error) { this.status = '先导入本人已授权的原 enrollment；本机不能自签登记'; }
  }
  dynamicState(): void {
    if (this.native !== null) { this.output = JSON.stringify(this.native.dynamicState()); }
  }
  private openChat(): void {
    if (this.work === null || this.chat !== null) { return; }
    const work: WorkClient = this.work;
    const context = this.getUIContext().getHostContext() as common.UIAbilityContext;
    try {
      const client = new PhoneChatClient(context, this.nodeId, () => work.chatConfiguration(), (view: ChatView): void => {
        this.chatView = view;
      });
      const draft = client.draft();
      if (draft !== null && !this.draftSaveFailed) {
        this.chatDraft = draft.text;
        this.chatAttachments = draft.attachments;
      }
      this.chat = client;
      this.chatReady = true;
      client.setForeground(this.foreground);
    } catch (error) {
      const unavailable = initialChatView();
      unavailable.problem = (error as Error).message === 'chat_journal_size' ? 'storage_size' : 'storage_read';
      this.chatView = unavailable;
    }
  }

  private keepChatDraft(): void {
    if (this.chat === null) { return; }
    try {
      this.chat.saveDraft(this.chatDraft, this.chatAttachments);
      this.draftSaveFailed = false;
    } catch (_) { this.draftSaveFailed = true; }
  }

  private retryChat(): void {
    if (this.chat === null) { this.openChat(); }
    else {
      this.keepChatDraft();
      this.chat.refresh();
    }
  }

  private sendChat(): void {
    if (this.chat === null || this.chatPicking) { return; }
    try {
      this.chat.enqueue(this.chatDraft, this.chatAttachments);
      this.draftSaveFailed = false;
      this.chatDraft = '';
      this.chatAttachments = [];
      this.chatNotice = '';
    } catch (error) {
      const message = (error as Error).message;
      this.chatNotice = message === 'chat_queue_full' ? '本机队列已满，消息尚未入队' :
        message === 'chat_message_too_long' ? '消息超过 16 KB，请缩短后再发送' :
        '消息尚未入队，草稿和附件已保留';
      this.keepChatDraft();
    }
  }

  private async pickChatAttachments(): Promise<void> {
    if (this.chat === null || this.chatPicking) { return; }
    this.chatPicking = true;
    try {
      const client = this.chat;
      const selected: ChatAttachment[] = await client.pick(CHAT_MAX_FILES - this.chatAttachments.length);
      if (client !== this.chat) { return; }
      this.chatAttachments = this.chatAttachments.concat(selected);
      this.chatNotice = '';
      this.keepChatDraft();
    } catch (_) { this.chatNotice = '无法读取所选附件，每个附件最多 32 MB'; }
    finally { this.chatPicking = false; }
  }

  private discardChatAttachment(attachment: ChatAttachment): void {
    if (this.chat === null) { return; }
    try {
      const retained = this.chatAttachments.filter((item: ChatAttachment): boolean =>
        item.attachment_id !== attachment.attachment_id);
      if (retained.length === this.chatAttachments.length) { return; }
      this.chat.saveDraft(this.chatDraft, retained);
      this.draftSaveFailed = false;
      this.chatAttachments = retained;
      this.chat.discard(attachment);
    } catch (_) { this.chatNotice = '无法移除附件'; }
  }

  private async saveChatAttachment(attachment: ChatAttachment): Promise<void> {
    if (this.chat === null || this.chatSaving) { return; }
    this.chatSaving = true;
    try {
      const saved: boolean = await this.chat.exportAttachment(attachment);
      this.chatNotice = saved ? '附件已保存' : '';
    } catch (_) { this.chatNotice = '附件暂不可保存'; }
    finally { this.chatSaving = false; }
  }

  private async decideChat(approval: ChatApproval, decision: string): Promise<void> {
    if (this.chat === null || this.chatDeciding) { return; }
    this.chatDeciding = true;
    try {
      const outcome = await this.chat.decide(approval, decision);
      this.chatNotice = outcome === 'accept' ? '原审批已记录允许' : outcome === 'decline' ? '原审批已记录拒绝' :
        outcome === 'expired' ? '原审批已过期' : '原审批结果待核对，本次未确认';
    } catch (_) { this.chatNotice = '决定尚未确认，请核对当前请求'; }
    finally { this.chatDeciding = false; }
  }

  onBackPress(): boolean {
    if (this.waitingForPosition) { MeshContinuation.cancelPending(); this.resetLookup(); return true; }
    if (this.historyView) { this.clearHistory(); this.publishPosition(); return true; }
    if (this.settingsLevel === 0) {
      if (this.selectedTask === '') { return false; }
      this.viewTask('');
      return true;
    }
    this.settingsLevel--;
    return true;
  }

  private pushStatus(): string {
    switch (this.pushState) {
      case 'bound': return '系统推送已绑定';
      case 'provider_entitlement_required': return '原应用尚未开通华为推送权益';
      case 'permission_missing': return '系统通知权限尚未开启';
      case 'unavailable': return '暂时无法绑定系统推送';
      default: return '系统推送服务待接入';
    }
  }

  private async pushSettings(): Promise<void> {
    const context: common.UIAbilityContext = this.getUIContext().getHostContext() as common.UIAbilityContext;
    try { await notificationManager.openNotificationSettingsWithResult(context); }
    catch (_) { return; }
    this.chat?.refresh();
  }

  @Builder
  private settings() {
    Scroll() {
      Column({ space: 12 }) {
        Row({ space: 12 }) {
          Button('返回').height(40).fontColor('#185C4A').backgroundColor('#E5EEE7')
            .onClick((): void => { this.settingsLevel--; })
          Text(this.settingsLevel === 1 ? '设置' : this.settingsLevel === 2 ? '高级设置' : '接入诊断')
            .fontSize(25).fontWeight(FontWeight.Bold).fontColor('#172923').layoutWeight(1)
        }.width('100%')
        if (this.settingsLevel === 1) {
          Text(this.status).fontSize(14)
          Text(this.workStatus).fontSize(13)
          if (this.memberConfigured && this.foreground && !this.importing) {
            if (this.workOnline) {
              RescuePanel({ revision: this.rescueRevision,
                read: (): Promise<RescueSnapshot> => (this.work as WorkClient).readRescueStatus() })
            } else {
              Text('连接恢复后可查看救援设备').fontSize(13).fontColor('#536760')
            }
          }
          Button('导入设备配置').enabled(this.ready && this.foreground && !this.importing).onClick(() => { this.importSetup(); })
          Button('高级设置').onClick((): void => { this.settingsLevel = 2; })
        }
        if (this.settingsLevel === 2) {
          Text(this.workStatus).fontSize(13)
          Text(this.pushStatus()).fontSize(13)
          if (this.pushState === 'permission_missing') {
            Button('系统通知设置').onClick((): void => { this.pushSettings(); })
          }
          Row({ space: 12 }) {
            Toggle({ type: ToggleType.Switch, isOn: this.share }).enabled(this.memberConfigured && !this.importing)
              .onChange((value: boolean): void => { if (value !== this.share) { this.setSharing(value); } })
            Text('在前台分享基础能力').fontSize(13)
          }
          PhoneFeatures({ memberReady: this.memberConfigured, nodeId: this.nodeId, meshId: this.memberMeshId })
          Button('接入诊断').onClick((): void => { this.settingsLevel = 3; })
        }
        if (this.settingsLevel === 3) {
        Text(this.nodeId).fontSize(12).copyOption(CopyOptions.LocalDevice)
        Text(this.status).fontSize(14)
        Text('聊天模式 ' + this.chatView.mode + ' · 探测 ' + this.chatView.attempts +
          ' · 同步位置 ' + this.chatView.cursor + ' · 本机队列 ' + this.chatView.queued).fontSize(13)
        if (this.chatView.problem !== '') { Text(chatStatusLabel(this.chatView)).fontSize(13) }
        if (this.chatView.queueDetails !== '') {
          Text(this.chatView.queueDetails).fontSize(12).copyOption(CopyOptions.LocalDevice)
        }
        Button('重新连接聊天').enabled(this.foreground && this.ready)
          .onClick((): void => { this.retryChat(); })
        TextArea({ text: this.enrollment, placeholder: '导入原 mesh-enrollment/1（使用上方节点 ID、interactive 模式）' })
          .height(140).onChange((value: string) => {
            if (value !== this.enrollment) { this.enrollment = value; this.setSharing(false); }
          })
        Button('绑定原身份').enabled(this.ready && this.foreground && !this.importing).onClick(() => { this.bind(); })
        TextInput({ text: this.endpoint, placeholder: '本人授权的 HTTPS 加入入口（无自动公网回退）' })
          .onChange((value: string) => { this.endpoint = value; })
        TextInput({ text: this.token, placeholder: '仅本次动作的 scoped token（peer/单 operation relay 不混用），不落盘' }).type(InputType.Password)
          .onChange((value: string) => {
            if (value !== this.token) { this.clearImportedRelayToken(); this.token = value; this.setSharing(false); }
          })
        Button('核对原 peer（非注册）').enabled(this.ready && this.foreground && !this.importing).onClick(() => { this.connect(); })
        Text('持续出站任务').fontSize(18).fontWeight(FontWeight.Bold)
        Text('先完成原登记，再导入可信服务签发的手机配置。手机主动连接，不开放入站调试口。').fontSize(12)
        TextArea({ text: this.workBootstrap, placeholder: '私有 mesh-phone-bootstrap/1（含节点凭据，导入后立即清空）' })
          .height(120).onChange((value: string) => {
            if (value !== this.workBootstrap) { this.workBootstrap = value; this.setSharing(false); }
          })
        Button('保存节点配置并连接').enabled(this.ready && this.foreground && !this.importing).onClick(() => { this.bindWork(); })
        Text(this.workStatus).fontSize(12)
        Text(this.workTasks).fontSize(12)
        Text('在线状态与任务租约分别显示；unknown只核对原回执，不重做。关闭共享或离开前台立即撤回本机能力。').fontSize(12)
        Text('数据与技能维护').fontSize(18).fontWeight(FontWeight.Bold)
        TextArea({ text: this.updateConfig, placeholder: '可信维护配置：固定公钥、版本化manifest入口与本机身份' })
          .height(100).onChange((value: string) => { this.updateConfig = value; })
        Button('保存可信维护配置').enabled(this.ready && this.foreground && !this.importing).onClick(() => { this.maintain('configure'); })
        Row({ space: 10 }) {
          Toggle({ type: ToggleType.Switch, isOn: this.maintenanceEnabled }).enabled(!this.importing).onChange((value: boolean) => {
            if (value !== this.maintenanceEnabled) { this.maintenanceEnabled = value; this.maintain('schedule'); }
          })
          Text('允许系统择机同步应用数据').fontSize(12)
        }
        Row({ space: 10 }) {
          Button('同步数据与技能').enabled(this.ready && this.foreground && !this.importing).onClick(() => { this.maintain('sync'); })
          Button('回退上一数据版本').enabled(this.ready && this.foreground && !this.importing).onClick(() => { this.maintain('rollback'); })
        }
        Text(this.updateStatus).fontSize(12)
        Button('系统文件选择器：选择一个文件').enabled(this.ready && this.foreground && !this.importing).onClick(() => { this.choose(); })
        Row({ space: 12 }) {
          Toggle({ type: ToggleType.Switch, isOn: this.share }).enabled(!this.importing).onChange((value: boolean) => {
            if (value !== this.share) { this.setSharing(value); }
          })
          Text('本人允许前台 Mesh 使用字节及本人选定文件能力').fontSize(12)
        }
        TextArea({ text: this.relayConfig, placeholder: '本人提供的 mesh-enrollment-relay-client/1：原 /enrollment/node URL + 完整 binding，不含 token' })
          .height(130).onChange((value: string) => {
            if (value !== this.relayConfig) {
              this.clearImportedRelayToken(); this.relayConfig = value; this.setSharing(false);
            }
          })
        Button('绑定原远程任务（不重置记录）').enabled(this.ready && this.foreground && !this.importing).onClick(() => { this.bindRelay(); })
        TextInput({ text: this.operationId, placeholder: '原 operation ID：远程调度/只读查回/本地完整结果' })
          .onChange((value: string) => {
            if (value !== this.operationId) { this.clearImportedRelayToken(); this.operationId = value; this.setSharing(false); }
          })
        Text(this.importedRelayReady || /^[\x21-\x7e]{32,4096}$/.test(this.token) ? '单次凭据已就绪' : '单次凭据未就绪').fontSize(12)
        Button('远程领取 → 执行一次 → 完整回传').enabled(this.ready && this.foreground && this.share && !this.importing)
          .onClick(() => { this.runRelay(); })
        Text('领取/结果提交曾未确认时，上方动作只查原状态；不会重做。需要匹配原任务的可信服务端与单 operation token。').fontSize(12)
        Row({ space: 10 }) {
          Button('原结果首次回传').enabled(this.ready && this.foreground && this.share && !this.importing).onClick(() => { this.submitRelay(); })
          Button('远端原状态').enabled(this.ready && this.foreground && !this.importing).onClick(() => { this.queryRelay(); })
        }
        TextArea({ text: this.challenge, placeholder: '原 mesh-enrollment-challenge/1；仅字节 recipe 或选定文件完整只读（≤64KiB）' })
          .height(150).onChange((value: string) => {
            if (value !== this.challenge) { this.challenge = value; this.setSharing(false); }
          })
        Row({ space: 10 }) {
          Button('执行一次').enabled(this.ready && this.foreground && this.share && !this.importing).onClick(() => { this.execute(); })
          Button('声明能力').enabled(this.ready).onClick(() => { this.inventory(); })
          Button('动态状态').enabled(this.ready).onClick(() => { this.dynamicState(); })
        }
        Button('原结果查回，不重做').enabled(this.ready).onClick(() => { this.query(); })
        TextArea({ text: this.output, placeholder: '私有完整结果；不要贴公共仓库/日志' }).height(220).enabled(false)
        }
      }.padding(20).width('100%')
    }.height('100%').width('100%').backgroundColor('#F4F7F3')
  }


  build() {
    Column() {
      ComputerUsePanel()
      Stack() {
        if (this.settingsLevel === 0) {
          ChatHome({ view: this.historyView ?? this.chatView, history: this.historyView !== null,
            onLive: (): void => { this.clearHistory(); this.publishPosition(); },
            foreground: this.foreground, ready: this.chatReady,
            notice: this.draftSaveFailed ? '草稿尚未保存，请保留当前页面并检查本机存储' :
              this.waitingForPosition && this.incrementalOnlySerial === this.continuationSerial ?
                '当前服务仅支持逐页同步，操作本机可取消等待' :
                this.waitingForPosition ? '接续位置尚未同步，操作本机可取消等待' : this.chatNotice,
            taskId: this.selectedTask, anchor: this.chatAnchor,
            onTask: (taskId: string): void => { this.viewTask(taskId); },
            onAnchored: (): void => { this.chatAnchor = ''; },
            onVisible: (eventId: string): void => { this.visibleEvent = eventId; this.publishPosition(); },
            picking: this.chatPicking, saving: this.chatSaving, deciding: this.chatDeciding,
            attachments: this.chatAttachments, draft: this.chatDraft,
            onDraft: (value: string): void => { this.chatDraft = value; },
            onSettings: (): void => { this.settingsLevel = 1; },
            onRetry: (): void => { this.retryChat(); },
            onSend: (): void => { this.sendChat(); },
            onPick: (): void => { this.pickChatAttachments(); },
            onDiscard: (value: ChatAttachment): void => { this.discardChatAttachment(value); },
            onExport: (value: ChatAttachment): void => { this.saveChatAttachment(value); },
            onDecide: (value: ChatApproval, action: string): void => { this.decideChat(value, action); }
          })
        } else {
          this.settings()
        }
      }.width('100%').layoutWeight(1)
    }.width('100%').height('100%')
      .onTouch((event: TouchEvent): void => { if (event.type === TouchType.Down) { this.rememberInteraction(); } })
      .onKeyEvent((event: KeyEvent): boolean => {
        if (event.type === KeyType.Down) { this.rememberInteraction(); }
        return false;
      })
  }
}
