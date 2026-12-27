import { common } from '@kit.AbilityKit';
import { BusinessError, deviceInfo } from '@kit.BasicServicesKit';
import { http } from '@kit.NetworkKit';
import { util } from '@kit.ArkTS';
import { pushService } from '@kit.PushKit';
import { ApprovalSurface } from '../control/ApprovalSurface';
import { WorkConfig, validateWorkConfig } from '../core/WorkProtocol';
import { NodeCredential, NodeCredentialStore } from '../security/NodeCredentialStore';
import { CHAT_CHUNK_BYTES, CHAT_MAX_FILE_BYTES, CHAT_MAX_FILES, CHAT_MAX_LOCAL_MESSAGES, CHAT_MAX_TEXT_BYTES,
  ChatApproval, ChatAttachment, ChatDraft, ChatEvent, ChatEvents, ChatJournal, ChatLocation, ChatPending, ChatView,
  chatProblem, chatRows, locationId, mergeChatEvents, parseChatLocation } from './ChatState';
import { PhoneChatStore } from './PhoneChatStore';
import { ChatRequest, PhoneChatOutbox } from './PhoneChatOutbox';

const PROBE_COUNT: number = 3;
const PROBE_BUDGET_MS: number = 10000;
const SHARED_RECHECK_MS: number = 10000;

interface AttachmentRequest extends ChatRequest { attachment_id: string; offset: number; }
interface LocateRequest extends ChatRequest { event_id?: string; task_id?: string; }
interface ApprovalRequest extends ChatRequest { interaction_id: string; task_id: string; }
interface DecisionRequest extends ApprovalRequest { decision: string; }
interface OwnerPushRequest extends ChatRequest { token: string; }
interface OwnerPushReply { format: string; enabled: boolean; bound: boolean; }
interface EventsRequest extends ChatRequest { after: number; limit: number; interaction_id?: string; }
interface ChatAvailability { mode: string; available: boolean; foreground_routing?: boolean; }
interface ChatDecisionReceipt { interaction_id: string; task_id: string; decision?: string; status?: string; }
interface ChatDownloadChunk { attachment_id: string; base64: string; next_offset: number; total: number; }

export class PhoneChatClient {
  private context: common.UIAbilityContext;
  private store: PhoneChatStore;
  private journal: ChatJournal;
  private config: () => WorkConfig | null;
  private notify: (view: ChatView) => void;
  private credentials: NodeCredentialStore = new NodeCredentialStore();
  private requests: Set<http.HttpRequest> = new Set();
  private base64: util.Base64Helper = new util.Base64Helper();
  private mode: string = 'connecting';
  private problem: string = '';
  private attempts: number = 0;
  private lastProbe: number = 0;
  private reachable: boolean = false;
  private busy: boolean = false;
  private checkOutbox: boolean = true;
  private uncertain: Set<string> = new Set();
  private foreground: boolean = false;
  private generation: number = 0;
  private timer: number = -1;
  private nextSync: number = 0;
  private nextPush: number = 0;
  private pushBusy: boolean = false;
  private focusRouting: boolean = false;
  private interaction: string = '';
  private interactionAt: number = 0;
  private syncedRoute: string = '';
  private approvalsIncomplete: boolean = false;
  private approvalVersion: number = 0;
  private deciding: boolean = false;

  constructor(context: common.UIAbilityContext, nodeId: string, config: () => WorkConfig | null,
    notify: (view: ChatView) => void) {
    this.context = context;
    this.store = new PhoneChatStore(context);
    this.journal = this.store.load(nodeId);
    this.config = config;
    this.notify = notify;
    this.publish();
  }

  setForeground(foreground: boolean): void {
    if (this.foreground === foreground) { return; }
    this.foreground = foreground;
    this.generation++;
    this.busy = false;
    this.reachable = false;
    this.syncedRoute = '';
    if (this.timer !== -1) { clearInterval(this.timer); this.timer = -1; }
    if (foreground) {
      this.checkOutbox = true;
      this.interaction = util.generateRandomUUID();
      this.interactionAt = AppStorage.get<number>('amitaInteractionAt') ?? 0;
      this.focusRouting = false;
      this.lastProbe = 0;
      this.nextSync = 0;
      this.nextPush = 0;
      this.timer = setInterval((): void => { this.tick(); }, 750);
      this.tick();
    } else {
      this.mode = 'paused';
      this.requests.forEach((request: http.HttpRequest): void => { request.destroy(); });
      this.requests.clear();
      this.publish();
    }
  }

  refresh(): void {
    this.checkOutbox = true;
    this.lastProbe = 0;
    this.nextSync = 0;
    this.nextPush = 0;
    this.tick();
  }

  draft(): ChatDraft | null {
    const draft = this.journal.draft;
    if (draft === undefined) { return null; }
    return { text: draft.text, attachments: draft.attachments.slice() };
  }

  saveDraft(text: string, attachments: ChatAttachment[]): void {
    const current = this.journal.draft;
    if ((current?.text ?? '') === text &&
        JSON.stringify(current?.attachments ?? []) === JSON.stringify(attachments)) { return; }
    const next = this.copyJournal();
    if (text === '' && attachments.length === 0) { next.draft = undefined; }
    else { next.draft = { text: text, attachments: attachments.slice() }; }
    this.save(next);
  }

  enqueue(text: string, attachments: ChatAttachment[]): void {
    const content: string = text.trim();
    if (!this.foreground || (content.length === 0 && attachments.length === 0) || attachments.length > CHAT_MAX_FILES) {
      throw new Error('chat_message_not_queued');
    }
    if (this.journal.queue.length >= CHAT_MAX_LOCAL_MESSAGES) { throw new Error('chat_queue_full'); }
    if (new util.TextEncoder().encodeInto(content).length > CHAT_MAX_TEXT_BYTES) { throw new Error('chat_message_too_long'); }
    const event: ChatPending = { event_id: 'phone-' + util.generateRandomUUID(), created_at_ms: Date.now(),
      text: content, attachments: attachments.slice() };
    const next: ChatJournal = this.copyJournal();
    // One atomic journal replace moves the draft into the outbox. On failure
    // the caller retains the editable text and all original attachment IDs.
    next.draft = undefined;
    next.queue.push(event);
    this.save(next);
    this.publish();
    this.nextSync = 0;
    this.tick();
  }

  async pick(count: number): Promise<ChatAttachment[]> {
    if (!this.foreground || count <= 0 || count > CHAT_MAX_FILES) { return []; }
    return this.store.pick(count);
  }

  discard(attachment: ChatAttachment): void {
    const matches = (item: ChatAttachment): boolean => item.attachment_id === attachment.attachment_id;
    if (this.journal.draft?.attachments.some(matches) ||
        this.journal.queue.some((item: ChatPending): boolean => item.attachments.some(matches)) ||
        this.journal.events.some((item: ChatEvent): boolean => item.attachments.some(matches))) {
      throw new Error('chat_attachment_in_use');
    }
    this.store.remove(attachment.attachment_id);
  }

  async exportAttachment(attachment: ChatAttachment): Promise<boolean> {
    if (!this.foreground || attachment.bytes <= 0 || attachment.bytes > CHAT_MAX_FILE_BYTES) {
      throw new Error('chat_attachment_unavailable');
    }
    if (!this.store.hasAttachment(attachment)) {
      const expected: number = this.generation;
      const bytes: Uint8Array = new Uint8Array(attachment.bytes);
      let offset: number = 0;
      while (offset < bytes.length) {
        const payload: AttachmentRequest = { session_id: this.sessionId(), attachment_id: attachment.attachment_id, offset: offset };
        const raw: string = await this.exchange('mesh_chat_attachment', payload, 8000, expected);
        const chunk: ChatDownloadChunk = JSON.parse(raw) as ChatDownloadChunk;
        const block: Uint8Array = this.base64.decodeSync(chunk.base64);
        if (chunk.attachment_id !== attachment.attachment_id || chunk.total !== bytes.length ||
            block.length <= 0 || block.length > CHAT_CHUNK_BYTES || chunk.next_offset !== offset + block.length ||
            chunk.next_offset > bytes.length) { throw new Error('chat_attachment_incomplete'); }
        bytes.set(block, offset);
        offset = chunk.next_offset;
      }
      this.assertForeground(expected);
      this.store.cacheAttachment(attachment, bytes);
    }
    return this.store.exportAttachment(attachment);
  }

  async locate(eventId: string, taskId: string): Promise<ChatLocation> {
    const identity = locationId(eventId, taskId);
    const route = this.syncedRoute;
    const expected = this.generation;
    if (!this.reachable || !route) { throw new Error('chat_network_unavailable'); }
    this.assertRoute(expected, route);
    const payload: LocateRequest = { session_id: this.sessionId() };
    if (eventId) { payload.event_id = identity; }
    else { payload.task_id = identity; }
    const raw = await this.exchange('mesh_chat_locate', payload, 4000, expected);
    this.assertRoute(expected, route);
    if (!this.reachable || this.syncedRoute !== route) { throw new Error('chat_original_session_required'); }
    return parseChatLocation(raw, eventId, taskId);
  }

  private originalApproval(approval: ChatApproval): ChatApproval {
    const current = this.journal.approvals.find((item: ChatApproval): boolean =>
      item.interaction_id === approval.interaction_id && item.task_id === approval.task_id && item.prompt === approval.prompt);
    if (current === undefined) { throw new Error('chat_original_approval_required'); }
    return current;
  }

  private async approvalStatus(payload: ApprovalRequest, expected: number): Promise<string> {
    const raw = await this.exchange('mesh_chat_approval_status', payload, 4000, expected);
    const receipt: ChatDecisionReceipt = JSON.parse(raw) as ChatDecisionReceipt;
    if (receipt.interaction_id === payload.interaction_id && receipt.task_id === payload.task_id) {
      if (receipt.status === 'resolved' && (receipt.decision === 'accept' || receipt.decision === 'decline')) {
        return receipt.decision;
      }
      if (receipt.decision === undefined && (receipt.status === 'pending' || receipt.status === 'expired')) {
        return receipt.status;
      }
    }
    throw new Error('chat_decision_unconfirmed');
  }

  async decide(approval: ChatApproval, decision: string): Promise<string> {
    if (this.deciding || !this.reachable || !this.syncedRoute ||
        (decision !== 'accept' && decision !== 'decline' && decision !== 'check')) {
      throw new Error('chat_original_approval_required');
    }
    const expected = this.generation;
    const route = this.syncedRoute;
    this.assertRoute(expected, route);
    const original = this.originalApproval(approval);
    const lookup: ApprovalRequest = { session_id: this.sessionId(), interaction_id: original.interaction_id,
      task_id: original.task_id };
    this.deciding = true;
    try {
      // Another device may already have answered. An unknown outcome only
      // authorizes the read path, including after process or session restore.
      let outcome = await this.approvalStatus(lookup, expected);
      this.assertRoute(expected, route);
      if (outcome === 'pending') {
        const current = this.originalApproval(original);
        if (decision === 'check' || current.stale || current.attempted) { return 'pending'; }
        const attempted = this.copyJournal();
        attempted.approvals = attempted.approvals.map((item: ChatApproval): ChatApproval =>
          item.interaction_id === original.interaction_id ? { interaction_id: original.interaction_id,
            task_id: original.task_id, prompt: original.prompt, attempted: true } : item);
        this.save(attempted);
        this.approvalVersion++;
        this.publish();
        const payload: DecisionRequest = { session_id: lookup.session_id, interaction_id: lookup.interaction_id,
          task_id: lookup.task_id, decision: decision };
        try {
          const raw = await this.exchange('mesh_chat_approve', payload, 8000, expected);
          const receipt = JSON.parse(raw) as ChatDecisionReceipt;
          if (receipt.interaction_id !== payload.interaction_id || receipt.task_id !== payload.task_id ||
              receipt.decision !== decision) { throw new Error('chat_decision_unconfirmed'); }
          outcome = decision;
        } catch (_) {
          this.assertRoute(expected, route);
          outcome = await this.approvalStatus(lookup, expected);
        }
        this.assertRoute(expected, route);
        if (outcome === 'pending') { return outcome; }
      }
      const next = this.copyJournal();
      next.approvals = next.approvals.filter((item: ChatApproval): boolean => item.interaction_id !== original.interaction_id);
      this.save(next);
      this.approvalVersion++;
      this.publish();
      return outcome;
    } finally { this.deciding = false; this.nextSync = 0; }
  }

  private async tick(): Promise<void> {
    if (!this.foreground || this.busy || Date.now() < this.nextSync) { return; }
    this.busy = true;
    const expected: number = this.generation;
    try {
      const configuration: WorkConfig | null = this.config();
      if (configuration === null) {
        this.problem = '';
        this.mode = 'unconfigured';
        this.reachable = false;
        this.syncedRoute = '';
        return;
      }
      if (this.journal.session_id.length === 0) {
        const next: ChatJournal = this.copyJournal();
        next.session_id = configuration.session_id;
        this.save(next);
      }
      if (configuration.session_id !== this.sessionId() || configuration.node_id !== this.journal.node_id) {
        throw new Error('chat_original_session_required');
      }
      if (this.checkOutbox) {
        await this.restoreReceipts(expected);
        this.assertForeground(expected);
        this.checkOutbox = false;
      }
      if (this.lastProbe === 0 || (this.mode === 'independent' && Date.now() - this.lastProbe >= SHARED_RECHECK_MS)) {
        await this.probe(expected);
      }
      this.assertForeground(expected);
      await this.syncEvents(expected);
      this.assertForeground(expected);
      const pending: ChatPending | undefined = this.journal.queue.find((event: ChatPending): boolean => event.accepted !== true);
      if (pending !== undefined) {
        await this.send(pending, expected);
        this.assertForeground(expected);
        await this.syncEvents(expected);
        this.assertForeground(expected);
      }
      this.problem = '';
      this.nextSync = Date.now() + (this.journal.queue.length === 0 ? 1250 : 250);
      if (!this.pushBusy && Date.now() >= this.nextPush) { this.syncOwnerPush(expected); }
    } catch (error) {
      if (expected === this.generation) {
        this.problem = chatProblem((error as Error).message);
        if (this.problem.startsWith('storage')) { this.checkOutbox = true; }
        this.reachable = false;
        this.syncedRoute = '';
        this.nextSync = Date.now() + 2500;
        if (this.mode === 'shared') { this.lastProbe = 0; }
      }
    } finally {
      if (expected === this.generation) {
        this.busy = false;
        this.publish();
      }
    }
  }

  private async syncOwnerPush(expected: number): Promise<void> {
    this.pushBusy = true;
    this.nextPush = Date.now() + 60000;
    try {
      const session: ChatRequest = { session_id: this.sessionId() };
      const raw: string = await this.exchange('mesh_phone_push_status', session, 5000, expected);
      const route: OwnerPushReply = JSON.parse(raw) as OwnerPushReply;
      if (route.format !== 'amita-harmony-owner-push/1' || route.enabled !== true) {
        AppStorage.setOrCreate<string>('meshPushState', 'unconfigured');
        return;
      }
      const assigned: string = await pushService.getToken();
      this.assertForeground(expected);
      if (assigned.length === 0) { throw new Error('phone_push_token_unavailable'); }
      const authorized: boolean = await ApprovalSurface.notificationEnabled((): boolean =>
        expected === this.generation && this.foreground);
      this.assertForeground(expected);
      if (authorized || route.bound === true) {
        const binding: OwnerPushRequest = { session_id: session.session_id, token: authorized ? assigned : '' };
        const reply: OwnerPushReply = JSON.parse(await this.exchange('mesh_phone_push_bind', binding, 5000, expected)) as OwnerPushReply;
        if (reply.format !== route.format || reply.enabled !== true || reply.bound !== authorized) {
          throw new Error('phone_push_binding_unconfirmed');
        }
      }
      AppStorage.setOrCreate<string>('meshPushState', authorized ? 'bound' : 'permission_missing');
      if (authorized) { this.nextPush = Date.now() + 300000; }
    } catch (error) {
      if (this.foreground && expected === this.generation) {
        AppStorage.setOrCreate<string>('meshPushState', (error as BusinessError).code === 1000900012 ?
          'provider_entitlement_required' : 'unavailable');
      }
    }
    finally { this.pushBusy = false; }
  }

  private async probe(expected: number): Promise<void> {
    const deadline: number = Date.now() + PROBE_BUDGET_MS;
    const previousMode: string = this.mode;
    if (previousMode !== 'independent') { this.mode = 'connecting'; }
    this.attempts = 0;
    for (let attempt: number = 0; attempt < PROBE_COUNT; attempt++) {
      this.assertForeground(expected);
      const timeout: number = Math.min(3000, deadline - Date.now());
      if (timeout <= 0) { break; }
      this.attempts++;
      this.publish();
      try {
        const payload: ChatRequest = { session_id: this.sessionId() };
        const raw: string = await this.exchange('mesh_chat_status', payload, timeout, expected);
        this.assertForeground(expected);
        const status: ChatAvailability = JSON.parse(raw) as ChatAvailability;
        this.focusRouting = status.foreground_routing === true;
        this.reachable = true;
        if (status.available === true && status.mode === 'shared') {
          this.mode = 'shared';
          this.lastProbe = Date.now();
          this.publish();
          return;
        }
      } catch (error) {
        this.assertForeground(expected);
        if (chatProblem((error as Error).message) === 'session') { throw error as Error; }
        this.reachable = false;
      }
    }
    this.assertForeground(expected);
    if (this.journal.branch_id === '') {
      const next: ChatJournal = this.copyJournal();
      next.branch_id = 'phone-branch-' + this.journal.node_id;
      this.save(next);
    }
    this.mode = 'independent';
    this.lastProbe = Date.now();
    this.publish();
  }

  private async syncEvents(expected: number): Promise<void> {
    const configuration = this.config();
    if (configuration === null) { throw new Error('chat_original_session_required'); }
    const route = this.routeIdentity(configuration);
    if (this.syncedRoute && this.syncedRoute !== route) {
      // Drop a history preview from the previous endpoint before a new
      // successful sync can publish the same mesh ID under a different route.
      this.syncedRoute = '';
      this.publish();
    }
    const payload: EventsRequest = { session_id: this.sessionId(), after: this.journal.cursor, limit: 32 };
    const approvalVersion = this.approvalVersion;
    if (this.focusRouting) {
      const touched = AppStorage.get<number>('amitaInteractionAt') ?? 0;
      if (touched !== this.interactionAt) {
        this.interaction = util.generateRandomUUID();
        this.interactionAt = touched;
      }
      payload.interaction_id = this.interaction;
    }
    const raw: string = await this.exchange('mesh_chat_events', payload, 4000, expected);
    this.assertRoute(expected, route);
    const page: ChatEvents = JSON.parse(raw) as ChatEvents;
    const next: ChatJournal = this.copyJournal();
    mergeChatEvents(next, page);
    // An older in-flight page cannot undo a decision or its attempted marker.
    if (approvalVersion !== this.approvalVersion) { next.approvals = this.journal.approvals.slice(); }
    if (next.cursor !== this.journal.cursor || next.queue.length !== this.journal.queue.length ||
        JSON.stringify(next.approvals) !== JSON.stringify(this.journal.approvals)) { this.save(next); }
    this.syncedRoute = route;
    this.approvalsIncomplete = page.approvals_incomplete === true;
    this.problem = '';
    this.reachable = true;
    this.publish();
  }

  private async restoreReceipts(expected: number): Promise<void> {
    const pending = this.journal.queue.filter((item: ChatPending): boolean => item.accepted !== true);
    if (pending.length === 0) { return; }
    const accepted: Set<string> = new Set();
    const outbox = await PhoneChatOutbox.open(this.context, this.store);
    try {
      for (const item of pending) {
        this.assertForeground(expected);
        const receipt = await outbox.receipt(this.journal.node_id, this.sessionId(), item);
        this.assertForeground(expected);
        if (receipt === null) { continue; }
        this.uncertain.add(item.event_id);
        if (receipt.task !== '') { accepted.add(item.event_id); }
      }
    } finally { await outbox.close(); }
    this.assertForeground(expected);
    if (accepted.size > 0) {
      // Preserve edits made while the scheduled sender's receipts were read.
      const next = this.copyJournal();
      for (const item of next.queue) {
        if (accepted.has(item.event_id)) { item.accepted = true; }
      }
      this.save(next);
    }
  }

  private async send(event: ChatPending, expected: number): Promise<void> {
    const outbox = await PhoneChatOutbox.open(this.context, this.store);
    try {
      this.assertForeground(expected);
      await outbox.deliver(this.journal.node_id, this.sessionId(), event, async (): Promise<string> => {
        this.assertForeground(expected);
        return this.mode === 'independent' ? this.journal.branch_id : '';
      }, (action: string, args: ChatRequest, timeout: number): Promise<string> => {
        this.assertForeground(expected);
        if (action === 'mesh_chat_send') { this.uncertain.add(event.event_id); }
        return this.exchange(action, args, timeout, expected);
      });
    } finally { await outbox.close(); }
    this.assertForeground(expected);
    const next: ChatJournal = this.copyJournal();
    const original: ChatPending | undefined = next.queue.find((item: ChatPending): boolean => item.event_id === event.event_id);
    if (original !== undefined) {
      original.accepted = true;
      this.save(next);
      this.publish();
    }
  }

  private sessionId(): string {
    if (this.journal.session_id === '') { throw new Error('chat_original_session_required'); }
    return this.journal.session_id;
  }

  private assertForeground(expected: number): void {
    if (expected !== this.generation || !this.foreground) { throw new Error('chat_foreground_required'); }
  }

  private routeIdentity(config: WorkConfig): string {
    return JSON.stringify([config.node_id, config.session_id, config.mesh_id, config.authority_id, config.resource_url]);
  }

  private assertRoute(expected: number, original: string): void {
    this.assertForeground(expected);
    const current = this.config();
    if (current === null || this.routeIdentity(current) !== original) { throw new Error('chat_original_session_required'); }
  }

  private async exchange(action: string, argumentsValue: ChatRequest, timeout: number, expected: number): Promise<string> {
    this.assertForeground(expected);
    const config: WorkConfig | null = this.config();
    if (config === null || config.session_id !== this.sessionId() || deviceInfo.sdkApiVersion < 23) {
      throw new Error('chat_original_session_required');
    }
    validateWorkConfig(config, this.journal.node_id);
    const route = this.routeIdentity(config);
    const credential: NodeCredential | null = await this.credentials.load();
    this.assertRoute(expected, route);
    if (credential === null || credential.nodeId !== config.node_id || !credential.scope?.includes('phone:node')) {
      throw new Error('chat_original_credential_required');
    }
    const request: http.HttpRequest = http.createHttp();
    this.requests.add(request);
    let timer: number = -1;
    try {
      const response: http.HttpResponse = await new Promise<http.HttpResponse>((resolve, reject): void => {
        timer = setTimeout((): void => { reject(new Error('chat_request_timeout')); }, timeout);
        request.request(config.resource_url, {
          method: http.RequestMethod.POST, header: { 'Authorization': 'Bearer ' + credential.token,
            'Accept': 'application/json', 'Content-Type': 'application/json' },
          extraData: JSON.stringify({ action: action, arguments: argumentsValue }),
          expectDataType: http.HttpDataType.STRING, connectTimeout: timeout, readTimeout: timeout,
          usingCache: false, maxLimit: 1048576, maxRedirects: 0
        }).then(resolve, (): void => { reject(new Error('chat_network_unavailable')); });
      });
      this.assertRoute(expected, route);
      if (action === 'mesh_chat_locate') {
        // Older authorities reject unknown actions. Keep the ordinary feed
        // catching up, without retrying the unsupported request each poll.
        if (response.responseCode === 400 || response.responseCode === 404 || response.responseCode === 405 ||
            response.responseCode === 409 || response.responseCode === 501) { throw new Error('chat_location_unsupported'); }
        if (response.responseCode === 408 || response.responseCode === 429 || response.responseCode >= 500) {
          throw new Error('chat_network_unavailable');
        }
        const current = await this.credentials.load();
        this.assertRoute(expected, route);
        if (current === null || current.nodeId !== credential.nodeId || current.token !== credential.token ||
            current.expiresAt !== credential.expiresAt || JSON.stringify(current.scope) !== JSON.stringify(credential.scope)) {
          throw new Error('chat_original_credential_required');
        }
      }
      if (response.responseCode !== 200 || typeof response.result !== 'string') { throw new Error('chat_request_unconfirmed'); }
      return response.result;
    } finally {
      if (timer !== -1) { clearTimeout(timer); }
      if (this.requests.delete(request)) { request.destroy(); }
    }
  }

  private copyJournal(): ChatJournal {
    return { node_id: this.journal.node_id, session_id: this.journal.session_id, cursor: this.journal.cursor,
      events: this.journal.events.slice(), queue: this.journal.queue.map((item: ChatPending): ChatPending =>
        ({ event_id: item.event_id, created_at_ms: item.created_at_ms, text: item.text,
          attachments: item.attachments, branch_id: item.branch_id, accepted: item.accepted })),
      branch_id: this.journal.branch_id, draft: this.journal.draft, approvals: this.journal.approvals.slice() };
  }

  private save(next: ChatJournal): void {
    try { this.store.save(next); }
    catch (error) {
      const message = (error as Error).message;
      const reason = message === 'chat_journal_full' || message === 'chat_journal_size' ? message : 'chat_journal_write';
      this.problem = chatProblem(reason);
      this.reachable = false;
      this.publish();
      throw new Error(reason);
    }
    this.journal = next;
    this.uncertain = new Set(next.queue.filter((item: ChatPending): boolean =>
      item.accepted !== true && this.uncertain.has(item.event_id)).map((item: ChatPending): string => item.event_id));
  }

  private publish(): void {
    const pending: ChatPending[] = this.journal.queue.filter((item: ChatPending): boolean => item.accepted !== true);
    const configuration = this.config();
    this.notify({ rows: chatRows(this.journal, this.uncertain), approvals: this.journal.approvals.slice(),
      syncedMeshId: this.foreground && this.reachable && configuration !== null &&
        this.routeIdentity(configuration) === this.syncedRoute ? configuration.mesh_id : '',
      approvalsIncomplete: this.approvalsIncomplete,
      queued: pending.length, attempts: this.attempts, cursor: this.journal.cursor, mode: this.mode, problem: this.problem,
      reachable: this.reachable, queueDetails: pending.map((item: ChatPending): string =>
        item.event_id + ' · ' + new Date(item.created_at_ms).toLocaleString()).join('\n') });
  }
}
