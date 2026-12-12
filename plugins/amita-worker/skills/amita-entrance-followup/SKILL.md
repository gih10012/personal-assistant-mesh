---
name: amita-entrance-followup
description: Read fresh Claw or phone conversation context, handle attachments, and follow an existing AMITA handoff through its original result or reply receipt.
---

# AMITA 入口跟进

用当前线程提供的 `mesh(action="entrance", arguments={action, arguments})`。
普通事件已带当条消息与原始时间。需要核对新消息、上下文或前次回复时读
`history`，需要当前入口工具与运行说明时读 `context`。

- 处理附件时按原 `attachment_id` 调 `media`，用本节点的实际图片或文件工具
  阅读取得的文件。回报以实际读到的内容为准。
- 回复前用 `history` 拿最新 `latest_inbound_event_id`，交给 `reply` 的
  `observed_latest_message_id`。回复沿原入口发送。无需发送时可以用 `silent`。
- 长期任务用 `handoff` 交给当前 Leader，保存任务和入口标识。原入口能读到
  任务问题或结果后再回复。发送结果未知时用原 ID 查 `status`，保留未知记录。

原生工具集以正在运行的 Worker 为准。该技能使用现有入口回执和授权。
