import { common } from '@kit.AbilityKit';
import { preferences } from '@kit.ArkData';
import { ChatJournal } from '../chat/ChatState';
import { ChatRequest, PhoneChatOutbox } from '../chat/PhoneChatOutbox';
import { PhoneChatStore } from '../chat/PhoneChatStore';
import { WorkConfig, WorkSnapshot, validateWorkConfig } from '../core/WorkProtocol';
import { PhoneWorkTransport } from '../platform/PhoneWorkTransport';
import { NodeCredentialStore } from '../security/NodeCredentialStore';
import { TrustedRuntimeConfig } from '../update/TrustedRuntimeConfig';

interface ChatAvailability { mode: string; available: boolean; }
const PASS_MS = 18000;
const STATUS_MS = 10000;
const STATUS_ATTEMPTS = 3;

export class BackgroundChatDelivery {
  private context: common.Context;
  private deadline: number = 0;
  private stopped: boolean = false;
  private transport: PhoneWorkTransport = new PhoneWorkTransport(new NodeCredentialStore());

  constructor(context: common.Context) { this.context = context; }
  stop(): void { this.stopped = true; this.transport.stop(); }

  private async selectBranch(journal: ChatJournal, config: WorkConfig): Promise<string> {
    const deadline = Math.min(this.deadline, Date.now() + STATUS_MS);
    const args: ChatRequest = { session_id: config.session_id };
    for (let attempt = 0; !this.stopped && attempt < STATUS_ATTEMPTS; attempt++) {
      const timeout = Math.min(3000, deadline - Date.now());
      if (timeout <= 0) { break; }
      try {
        const status = JSON.parse(await this.transport.requestText(config, journal.node_id,
          'mesh_chat_status', args, timeout)) as ChatAvailability;
        if (status.available === true && status.mode === 'shared') { return ''; }
      } catch (_) { /* Prefer the original independent branch after the bounded probe. */ }
    }
    return journal.branch_id || 'phone-branch-' + journal.node_id;
  }

  async drain(): Promise<number> {
    this.deadline = Date.now() + PASS_MS;
    const timer = setTimeout((): void => this.stop(), PASS_MS);
    let outbox: PhoneChatOutbox | null = null;
    let delivered = 0;
    try {
      const name = 'mesh_work_v1';
      preferences.removePreferencesFromCacheSync(this.context, name);
      const settings = preferences.getPreferencesSync(this.context, { name: name });
      const raw = settings.getSync('snapshot', '') as string;
      if (raw.length === 0) { return delivered; }
      const member = JSON.parse(raw) as WorkSnapshot;
      if (member.config === null) { return delivered; }
      const files = new PhoneChatStore(this.context);
      const journal = files.load(member.node_id);
      const queued = journal.queue.filter(item => item.accepted !== true);
      if (queued.length === 0) { return delivered; }
      validateWorkConfig(member.config, member.node_id);
      const signed = await new TrustedRuntimeConfig(this.context).load(member.config);
      const config = signed === null ? member.config : signed.work;
      if (journal.session_id !== '' && journal.session_id !== config.session_id) {
        throw new Error('chat_original_session_required');
      }
      outbox = await PhoneChatOutbox.open(this.context, files);
      let choice: string | null = null;
      for (const message of queued) {
        if (this.stopped || delivered >= 2) { break; }
        try {
          const sent = await outbox.deliver(journal.node_id, config.session_id, message, async (): Promise<string> => {
            if (choice === null) { choice = await this.selectBranch(journal, config); }
            return choice as string;
          }, async (action: string, args: ChatRequest, timeout: number): Promise<string> => {
            const available = Math.min(timeout, this.deadline - Date.now());
            if (this.stopped || available <= 0) { throw new Error('chat_scheduled_window_ended'); }
            return this.transport.requestText(config, journal.node_id, action, args, available);
          });
          if (sent) { delivered++; }
        } catch (_) { break; } // Keep the original queue order and retry the same intent on reunion.
      }
      return delivered;
    } finally {
      clearTimeout(timer);
      if (outbox !== null) { await outbox.close(); }
    }
  }
}
