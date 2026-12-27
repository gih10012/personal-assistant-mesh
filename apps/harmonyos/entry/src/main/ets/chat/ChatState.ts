export const CHAT_MAX_FILE_BYTES: number = 32 * 1024 * 1024;
export const CHAT_CHUNK_BYTES: number = 48 * 1024;
export const CHAT_MAX_FILES: number = 4;
export const CHAT_MAX_TEXT_BYTES: number = 16 * 1024;
export const CHAT_MAX_LOCAL_MESSAGES: number = 256;

export interface ChatAttachment {
  attachment_id: string;
  name: string;
  mime: string;
  bytes: number;
}

export interface ChatEvent {
  sequence: number;
  event_id: string;
  kind: string;
  role: string;
  text: string;
  created_at_ms: number | null;
  task_id?: string | null;
  reply_to?: string | null;
  item_id?: string | null;
  state?: string | null;
  attachments: ChatAttachment[];
}

export interface ChatDraft {
  text: string;
  attachments: ChatAttachment[];
}

export interface ChatPending extends ChatDraft {
  event_id: string;
  created_at_ms: number;
  branch_id?: string;
  accepted?: boolean;
}

export interface ChatApproval {
  interaction_id: string;
  task_id: string;
  prompt: string;
  // Local journal state. Neither flag can be supplied by the feed.
  attempted?: boolean;
  stale?: boolean;
}

export interface ChatEvents {
  events: ChatEvent[];
  next_cursor: number;
  approvals: ChatApproval[];
  approvals_incomplete?: boolean;
  mode: string;
}

export interface ChatJournal {
  node_id: string;
  session_id: string;
  cursor: number;
  events: ChatEvent[];
  queue: ChatPending[];
  draft?: ChatDraft;
  branch_id: string;
  approvals: ChatApproval[];
}

export interface ChatRow {
  event_id: string;
  task_id?: string;
  role: string;
  text: string;
  created_at_ms: number | null;
  attachments: ChatAttachment[];
  source: string;
  sending: boolean;
  progress: string;
  locationTarget?: boolean;
  historyAttachments?: number;
}

export interface ChatView {
  rows: ChatRow[];
  approvals: ChatApproval[];
  queued: number;
  attempts: number;
  cursor: number;
  mode: string;
  problem: string;
  queueDetails: string;
  reachable: boolean;
  syncedMeshId: string;
  approvalsIncomplete: boolean;
}

export function navigableRow(row: ChatRow): boolean {
  return row.source === 'message' || row.source === 'reply' || row.source === 'history';
}

export function chatProblem(message: string): string {
  switch (message) {
    case 'chat_journal_full': return 'storage_full';
    case 'chat_journal_size': return 'storage_size';
    case 'chat_journal_write': return 'storage_write';
    case 'chat_outbox_storage': return 'storage_outbox';
    case 'chat_attachment_read': return 'storage_attachment';
    case 'chat_original_session_required':
    case 'chat_original_credential_required':
    case 'chat_original_route_changed':
    case 'chat_original_receipt_changed': return 'session';
    case 'chat_network_unavailable':
    case 'chat_request_timeout': return 'offline';
    default: return 'sync';
  }
}

export function chatStatusLabel(view: ChatView): string {
  switch (view.problem) {
    case 'storage_read': return '无法读取本机聊天记录，已保留原文件';
    case 'storage_size': return '本机聊天记录大小异常，已保留原文件';
    case 'storage_full': return '本机聊天记录已达容量上限，无法保存';
    case 'storage_write': return '无法写入聊天记录，请检查本机存储';
    case 'storage_outbox': return '无法读写本机发件箱，原消息已保留';
    case 'storage_attachment': return '无法读取本机附件，原消息已保留';
    case 'session': return '请核对原设备身份、会话与授权';
    case 'sync': return '同步未完成，稍后按原记录重试';
    case 'offline': return '离线 · 已入队的消息保存在本机';
  }
  if (view.mode === 'unconfigured') { return '在设置中导入设备配置后连接'; }
  if (view.mode === 'paused') { return '已暂停'; }
  if (view.mode === 'connecting' || !view.reachable) { return '正在连接 AMITA'; }
  if (view.mode === 'independent') { return '独立对话 · 恢复连接后同步'; }
  return '已连接 · 与 Claw 共用对话';
}

// Display only the authority's known receipt states, never arbitrary wire text.
export function chatReceiptLabel(state: string): string {
  switch (state) {
    case 'queued':
    case 'ready':
    case 'pending': return '等待处理';
    case 'active':
    case 'running':
    case 'continuing':
    case 'in_progress': return '正在处理';
    case 'waiting': return '等待后续处理';
    case 'waiting_auth': return '等待授权';
    case 'waiting_backend': return '等待后台服务';
    case 'waiting_children': return '等待子任务';
    case 'waiting_remote': return '等待远端任务';
    case 'paused': return '任务已暂停';
    case 'needs_review': return '待核对原任务结果';
    case 'unknown': return '状态未确认';
    case 'blocked': return '处理受阻';
    case 'approval_required': return '等待确认';
    case 'done':
    case 'completed': return '已完成';
    case 'failed': return '处理失败';
    case 'cancelled': return '已取消';
    case 'sent': return '已发送';
    case 'awaiting_receipt': return '待核对原回执';
    case 'accepted': return '已接收，待同步';
    default: return '';
  }
}

export function initialChatView(): ChatView {
  return { rows: [], approvals: [], queued: 0, attempts: 0, cursor: 0, mode: 'connecting', problem: '',
    queueDetails: '', reachable: false, syncedMeshId: '', approvalsIncomplete: false };
}

export function freshChatJournal(nodeId: string, sessionId: string): ChatJournal {
  return { node_id: nodeId, session_id: sessionId, cursor: 0, events: [], queue: [], branch_id: '', approvals: [] };
}

function eventRow(event: ChatEvent): ChatRow {
  return { event_id: event.event_id, role: event.role, text: event.text, created_at_ms: event.created_at_ms,
    task_id: event.kind === 'message' && event.role === 'user' ? event.task_id ?? '' : '',
    attachments: event.attachments, source: event.kind, sending: event.kind === 'delta', progress: '' };
}

export function chatRows(journal: ChatJournal, uncertain?: Set<string>): ChatRow[] {
  const rows: ChatRow[] = [];
  const partials: Map<string, ChatRow> = new Map();
  const originalEvents: Set<string> = new Set();
  const answered: Set<string> = new Set();
  const progress: Map<string, string> = new Map();
  const taskProgress: Map<string, ChatEvent> = new Map();
  for (const event of journal.events) {
    const group: string = event.reply_to || event.task_id || event.event_id;
    if (event.kind === 'receipt') {
      if (event.state) { progress.set(group, event.state); }
      if (event.task_id && event.state) { taskProgress.set(event.task_id, event); }
      continue;
    }
    if (event.kind === 'delta') {
      if (!answered.has(group)) { partials.set(group + '|' + (event.item_id || ''), eventRow(event)); }
      continue;
    }
    if (event.kind === 'reply') { answered.add(group); }
    rows.push(eventRow(event));
    originalEvents.add(event.event_id);
  }
  for (const pending of journal.queue) {
    if (!originalEvents.has(pending.event_id)) {
      const progress = pending.accepted === true ? 'accepted' :
        uncertain?.has(pending.event_id) === true ? 'awaiting_receipt' : '';
      rows.push({ event_id: pending.event_id, role: 'user', text: pending.text,
        created_at_ms: pending.created_at_ms, attachments: pending.attachments, source: 'local',
        sending: progress === '', progress: progress });
    }
  }
  for (const row of rows) {
    if (row.task_id) {
      const receipt = taskProgress.get(row.task_id);
      if (receipt?.reply_to === row.event_id) { row.progress = receipt.state ?? ''; }
    } else if (row.role === 'user' && progress.has(row.event_id)) { row.progress = progress.get(row.event_id) as string; }
  }
  partials.forEach((row: ChatRow, key: string): void => {
    if (!answered.has(key.slice(0, key.indexOf('|')))) { rows.push(row); }
  });
  return rows.sort((left: ChatRow, right: ChatRow): number => (left.created_at_ms ?? 0) - (right.created_at_ms ?? 0));
}

function mergeApprovals(previous: ChatApproval[], page: ChatEvents): ChatApproval[] {
  const items: Map<string, ChatApproval> = new Map();
  for (const item of page.approvals) {
    if (typeof item.interaction_id !== 'string' || !item.interaction_id || typeof item.task_id !== 'string' ||
        !item.task_id || typeof item.prompt !== 'string' || items.has(item.interaction_id)) {
      throw new Error('chat_invalid_approval');
    }
    items.set(item.interaction_id, { interaction_id: item.interaction_id, task_id: item.task_id, prompt: item.prompt });
  }
  for (const old of previous) {
    const current = items.get(old.interaction_id);
    if (current !== undefined && (current.task_id !== old.task_id || current.prompt !== old.prompt)) {
      throw new Error('chat_original_receipt_changed');
    }
    // A missing row can mean a partial page, another device's decision or an
    // ended lease. A write attempt stays read-only until its own receipt.
    if (old.attempted === true) { items.set(old.interaction_id, old); }
    else if (current === undefined && page.approvals_incomplete === true) {
      items.set(old.interaction_id, { interaction_id: old.interaction_id, task_id: old.task_id,
        prompt: old.prompt, stale: true });
    }
  }
  return Array.from(items.values());
}

export function mergeChatEvents(journal: ChatJournal, page: ChatEvents): void {
  if (!Number.isSafeInteger(page.next_cursor) || page.next_cursor < journal.cursor ||
      !Array.isArray(page.events) || !Array.isArray(page.approvals) ||
      (page.approvals_incomplete !== undefined && typeof page.approvals_incomplete !== 'boolean')) {
    throw new Error('chat_invalid_event_page');
  }
  const approvals = mergeApprovals(journal.approvals, page);
  const identities: Set<string> = new Set(journal.events.map((event: ChatEvent): string => event.event_id));
  let sequence: number = journal.cursor;
  for (const event of page.events) {
    if (!Number.isSafeInteger(event.sequence) || event.sequence <= sequence || event.sequence > page.next_cursor ||
        typeof event.event_id !== 'string' || typeof event.text !== 'string' || !Array.isArray(event.attachments) ||
        (event.task_id !== undefined && event.task_id !== null && typeof event.task_id !== 'string') ||
        (event.created_at_ms !== null && !Number.isSafeInteger(event.created_at_ms))) {
      throw new Error('chat_invalid_event');
    }
    sequence = event.sequence;
  }
  for (const event of page.events) {
    if (identities.has(event.event_id)) { continue; }
    if (event.kind === 'delta') {
      journal.events = journal.events.filter((old: ChatEvent): boolean => old.kind !== 'delta' ||
        old.reply_to !== event.reply_to || old.item_id !== event.item_id);
    }
    if (event.kind === 'reply') {
      journal.events = journal.events.filter((old: ChatEvent): boolean => old.kind !== 'delta' || old.reply_to !== event.reply_to);
    }
    journal.events.push(event);
    identities.add(event.event_id);
  }
  journal.queue = journal.queue.filter((pending: ChatPending): boolean => !identities.has(pending.event_id));
  if (journal.events.length > 1000) { journal.events = journal.events.slice(-1000); }
  journal.cursor = page.next_cursor;
  journal.approvals = approvals;
}

// A located window is a transient display projection. It cannot be merged as a
// ChatEvents page or acknowledge local pending messages, approvals or receipts.
interface LocatedEvent {
  sequence: number;
  event_id: string;
  task_id: string | null;
  kind: string;
  role: string;
  text: string;
  created_at_ms: number | null;
  attachment_count: number;
  state: string | null;
}

interface LocatedWindow {
  status: string;
  anchor_event_id: string;
  events: LocatedEvent[];
}

export interface ChatLocation {
  anchor: string;
  rows: ChatRow[];
}

export function locationId(eventId: string, taskId: string): string {
  if (typeof eventId !== 'string' || typeof taskId !== 'string' || (eventId === '') === (taskId === '') ||
      !/^[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,255}$/.test(eventId || taskId)) {
    throw new Error('chat_location_invalid');
  }
  return eventId || taskId;
}

export function parseChatLocation(raw: string, eventId: string, taskId: string): ChatLocation {
  const requested = locationId(eventId, taskId);
  if (raw.length > 1048576) { throw new Error('chat_location_oversized'); }
  const page = JSON.parse(raw) as LocatedWindow;
  if (page.status === 'oversized') { throw new Error('chat_location_oversized'); }
  if (page.status !== 'found' || !Array.isArray(page.events) ||
      page.events.length < 1 || page.events.length > 17 || Object.keys(page).length !== 3) {
    throw new Error('chat_location_unavailable');
  }
  const rows: ChatRow[] = [];
  const ids: Set<string> = new Set();
  let anchor = -1;
  let previous = 0;
  for (const event of page.events) {
    const target = event.event_id === page.anchor_event_id;
    if (!Number.isSafeInteger(event.sequence) || event.sequence <= previous ||
        typeof event.event_id !== 'string' || !event.event_id || ids.has(event.event_id) ||
        (event.task_id !== null && (typeof event.task_id !== 'string' || !event.task_id || event.kind !== 'message')) ||
        (event.kind !== 'message' && event.kind !== 'history' && event.kind !== 'reply') ||
        (event.kind === 'message' && event.role !== 'user') || (event.kind === 'reply' && event.role !== 'assistant') ||
        (event.role !== 'user' && event.role !== 'assistant' && event.role !== 'system') ||
        typeof event.text !== 'string' || (event.created_at_ms !== null && !Number.isSafeInteger(event.created_at_ms)) ||
        !Number.isSafeInteger(event.attachment_count) || event.attachment_count < 0 ||
        (event.state !== null && (!target || !event.task_id || typeof event.state !== 'string')) ||
        Object.keys(event).length !== 9) {
      throw new Error('chat_location_invalid');
    }
    if (target) {
      if ((taskId ? event.task_id : event.event_id) !== requested) { throw new Error('chat_location_invalid'); }
      anchor = rows.length;
    } else if (taskId && event.task_id === taskId) { throw new Error('chat_location_invalid'); }
    ids.add(event.event_id);
    previous = event.sequence;
    rows.push({ event_id: event.event_id, task_id: event.task_id ?? '', source: event.kind, role: event.role,
      text: event.text, created_at_ms: event.created_at_ms, attachments: [], sending: false,
      progress: event.state ?? '', locationTarget: target, historyAttachments: event.attachment_count });
  }
  if (anchor < 0 || anchor > 8 || rows.length - anchor > 9) { throw new Error('chat_location_invalid'); }
  return { anchor: page.anchor_event_id, rows: rows };
}
