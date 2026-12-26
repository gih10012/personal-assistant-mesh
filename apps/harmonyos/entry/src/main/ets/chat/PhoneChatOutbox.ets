import { common } from '@kit.AbilityKit';
import { relationalStore } from '@kit.ArkData';
import { util } from '@kit.ArkTS';
import { CHAT_CHUNK_BYTES, ChatAttachment, ChatPending } from './ChatState';
import { PhoneChatStore } from './PhoneChatStore';

export interface ChatRequest { session_id: string; }
interface MessageRequest extends ChatRequest {
  event_id: string;
  created_at_ms: number;
  text: string;
  attachment_ids: string[];
  branch_id?: string;
}
interface UploadRequest extends ChatRequest {
  attachment_id: string;
  offset: number;
  name: string;
  mime: string;
  total: number;
  base64: string;
}
interface RouteReceipt { branch: string; task: string; }
interface MessageReceipt { event_id: string; task_id: string; mode: string; }
interface UploadReceipt { attachment_id: string; next_offset: number; complete: boolean; }

export type ChatExchange = (action: string, argumentsValue: ChatRequest, timeout: number) => Promise<string>;

// Both processes use the same immutable route and receipt. The UI alone owns
// the conversation file and incorporates authoritative events on its next sync.
export class PhoneChatOutbox {
  private codec: util.Base64Helper = new util.Base64Helper();
  private db: relationalStore.RdbStore;
  private files: PhoneChatStore;

  private constructor(db: relationalStore.RdbStore, files: PhoneChatStore) { this.db = db; this.files = files; }

  static async open(context: common.Context, files: PhoneChatStore): Promise<PhoneChatOutbox> {
    let db: relationalStore.RdbStore | null = null;
    try {
      db = await relationalStore.getRdbStore(context, {
        name: 'amita_chat_outbox_v1.db', securityLevel: relationalStore.SecurityLevel.S2
      });
      await db.executeSql('CREATE TABLE IF NOT EXISTS routes (event_id TEXT PRIMARY KEY, node_id TEXT NOT NULL, session_id TEXT NOT NULL, branch TEXT NOT NULL, task TEXT NOT NULL DEFAULT \'\')');
      return new PhoneChatOutbox(db, files);
    } catch (_) {
      if (db !== null) { try { await db.close(); } catch (_) {} }
      throw new Error('chat_outbox_storage');
    }
  }

  // A scheduled delivery can finish while the UI is suspended. Reuse only
  // receipts that still belong to this exact node, session, route and event.
  async receipt(nodeId: string, sessionId: string, message: ChatPending): Promise<RouteReceipt | null> {
    let node: string;
    let session: string;
    let branch: string;
    let task: string;
    try {
      const rows = await this.db.querySql('SELECT node_id,session_id,branch,task FROM routes WHERE event_id=?', [message.event_id]);
      try {
        if (!rows.goToFirstRow()) { return null; }
        node = rows.getString(0);
        session = rows.getString(1);
        branch = rows.getString(2);
        task = rows.getString(3);
      } finally { rows.close(); }
    } catch (_) { throw new Error('chat_outbox_storage'); }
    if (node !== nodeId || session !== sessionId || (message.branch_id !== undefined && message.branch_id !== branch)) {
      throw new Error('chat_original_route_changed');
    }
    if (task !== '' && task !== 'entrance-' + message.event_id) { throw new Error('chat_original_receipt_changed'); }
    return { branch: branch, task: task };
  }

  private async write(sql: string, values: string[]): Promise<void> {
    try { await this.db.executeSql(sql, values); }
    catch (_) { throw new Error('chat_outbox_storage'); }
  }

  async deliver(nodeId: string, sessionId: string, message: ChatPending,
    route: () => Promise<string>, exchange: ChatExchange): Promise<boolean> {
    let original = await this.receipt(nodeId, sessionId, message);
    if (original === null) {
      const branch = message.branch_id === undefined ? await route() : message.branch_id;
      await this.write('INSERT OR IGNORE INTO routes(event_id,node_id,session_id,branch) VALUES(?,?,?,?)',
        [message.event_id, nodeId, sessionId, branch]);
      original = await this.receipt(nodeId, sessionId, message);
      if (original === null) { throw new Error('chat_send_route_unconfirmed'); }
    }
    if (original.task.length > 0) { return false; }
    for (const attachment of message.attachments) { await this.upload(sessionId, attachment, exchange); }
    const routes = original as RouteReceipt;
    const payload: MessageRequest = { session_id: sessionId, event_id: message.event_id,
      created_at_ms: message.created_at_ms, text: message.text,
      attachment_ids: message.attachments.map((value: ChatAttachment): string => value.attachment_id) };
    if (routes.branch !== '') { payload.branch_id = routes.branch; }
    const reply = JSON.parse(await exchange('mesh_chat_send', payload, 8000)) as MessageReceipt;
    if (reply.event_id !== message.event_id || reply.task_id !== 'entrance-' + message.event_id ||
        reply.mode !== (routes.branch.length > 0 ? 'independent' : 'shared')) {
      throw new Error('chat_send_unconfirmed');
    }
    await this.write('UPDATE routes SET task=? WHERE event_id=? AND (task=\'\' OR task=?)',
      [reply.task_id, message.event_id, reply.task_id]);
    if ((await this.receipt(nodeId, sessionId, message))?.task !== reply.task_id) {
      throw new Error('chat_original_receipt_changed');
    }
    return true;
  }

  private async upload(sessionId: string, attachment: ChatAttachment, exchange: ChatExchange): Promise<void> {
    let offset = 0;
    while (offset < attachment.bytes) {
      const size = Math.min(CHAT_CHUNK_BYTES, attachment.bytes - offset);
      let bytes: Uint8Array;
      try { bytes = this.files.readAttachment(attachment, offset, size); }
      catch (_) { throw new Error('chat_attachment_read'); }
      const payload: UploadRequest = { session_id: sessionId, attachment_id: attachment.attachment_id,
        name: attachment.name, mime: attachment.mime, offset: offset, total: attachment.bytes,
        base64: this.codec.encodeToStringSync(bytes) };
      const reply = JSON.parse(await exchange('mesh_chat_upload', payload, 8000)) as UploadReceipt;
      if (reply.attachment_id !== attachment.attachment_id || !Number.isSafeInteger(reply.next_offset) ||
          reply.next_offset < offset + size || reply.next_offset > attachment.bytes ||
          reply.complete !== (reply.next_offset === attachment.bytes)) { throw new Error('chat_upload_unconfirmed'); }
      offset = reply.next_offset;
    }
  }

  async close(): Promise<void> {
    try { await this.db.close(); }
    catch (_) { throw new Error('chat_outbox_storage'); }
  }
}
