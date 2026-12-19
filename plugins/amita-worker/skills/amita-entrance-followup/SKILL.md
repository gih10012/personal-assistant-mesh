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
- 持久任务转交前核对当前网络、Leader 与实际执行路线。用 `handoff` 交付
  `input` 和 `governance`。评级给出 `difficulty`（D1 常规、D2 开发、D3 高级）、
  `risk`（low、medium、high）、整数 `priority`（0 到 9）和简短 `rationale`。
  需要持续自主执行且有明确停止条件的 D3 工作可选 `route_id=advanced-persistent`。
  有明确项目时沿用 `project_id`，独立新工作可省略项目名。不要传原生会话或凭据。
- 保存原任务和入口标识。确认接收后简短告知交接进度，等原入口拿到问题或
  结果再回报。发送结果未知时用原 ID 查 `status`，保留未知记录。

原生工具集以正在运行的 Worker 为准。该技能使用现有入口回执和授权。
