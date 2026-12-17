import assert from 'node:assert/strict';
import test from 'node:test';

import { chatReceiptLabel, chatRows, freshChatJournal, mergeChatEvents }
  from '../entry/src/main/ets/chat/ChatState.ts';

test('the chat shows the original task receipt state without fabricating an outcome', () => {
  const journal = freshChatJournal('synthetic-phone', 'synthetic-session');
  const original = { sequence: 1, event_id: 'synthetic-original', kind: 'message',
    role: 'user', text: 'synthetic question', created_at_ms: 1, attachments: [] };
  mergeChatEvents(journal, { events: [original], next_cursor: 1, approvals: [] });
  const states = [
    ['waiting_auth', '等待授权'], ['waiting_backend', '等待后台服务'],
    ['waiting_children', '等待子任务'], ['waiting_remote', '等待远端任务'],
    ['continuing', '正在处理'], ['paused', '任务已暂停'],
    ['needs_review', '待核对原任务结果'], ['unknown', '状态未确认'],
    ['unrecognized-wire-state', ''], ['completed', '已完成']
  ];
  for (const [state, label] of states) {
    const sequence = journal.cursor + 1;
    const receipt = { sequence, event_id: 'synthetic-receipt-' + sequence, kind: 'receipt',
      role: 'system', text: '', created_at_ms: sequence, reply_to: original.event_id,
      state, attachments: [] };
    mergeChatEvents(journal, { events: [receipt], next_cursor: sequence, approvals: [] });
    const rows = chatRows(journal);
    assert.equal(rows.length, 1);
    assert.equal(rows[0].event_id, original.event_id);
    assert.equal(rows[0].progress, state);
    assert.equal(chatReceiptLabel(rows[0].progress), label);
  }
});
