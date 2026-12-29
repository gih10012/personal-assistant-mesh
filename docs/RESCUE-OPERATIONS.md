# 救援成员的受管操作

先按[成员管理](RESCUE-MEMBERS.md)核对本地 authority、成员代次和动作授权。
成员记录、[认证链路](RESCUE-PATHS.md)、执行授权分别检查。
只为已经配置好的原设备开启此功能。未启用时沿用原来的设备查询、A2A 和 SSH。

## 安装查询路径

服务端私有配置可加入以下结构。示例名称均为占位符，路径指向宿主已有的私有客户端配置。
每个认证身份使用独立凭据。路径别名在这一代成员内固定，不能换绑另一台设备。

```json
{
  "rescue_routes": {
    "sample-device": {
      "generation": 1,
      "paths": {
        "cable": {"kind": "usb", "control": "/private/sample-cable-client.json"},
        "local": {
          "kind": "wifi",
          "near": {"config": "/private/sample-near.json", "address": "192.0.2.10"}
        }
      }
    }
  }
}
```

- `control` 走已有 HTTPS 或本地隧道客户端。USB 标签要求宿主已建好对应隧道。
  `near` 走已有的双向 TLS 和对端证书绑定。使用真实的获准局域网地址，可另填 `port`。
  目标服务须允许原来源身份的 `device.query`，Near 还需配置目标的查询桥。
- 配置了路径的 Node 每轮为每个活跃成员最多领取一条到期探测。
  探测只读一个随机编号，确认原目标返回 `missing`，不取设备样本、不新建任务。
  单独启动 API 时可由 operator 调用 `probe`。其他适配器的路径由其自行维护。
  全部失联后主动重试默认持续两小时。被动等待保留成员身份与历史。
- `paths`、`probe` 传 `node_id` 和 `generation`。用 `probe_window` 另加 `seconds`
  调整失联窗口。暂停、排空、退网和撤权均停主动探测。

## 执行一次，按原编号核对结果

使用 `python3 -m assistant_mesh --config "$CLIENT" mesh-rescue --action query --payload-file "$QUERY"`。
以下为仓库外权限 0600 的参数文件示意。新查询生成独立的 32 位小写十六进制编号。

```json
{
  "action": "query",
  "arguments": {
    "node_id": "sample-device", "generation": 1,
    "operation_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "query": "disk"
  }
}
```

查询限于 `disk`、`battery`。可指定 `path_id`。入口工具使用
`mesh(action="rescue", arguments=上述对象)`。Worker 需有 `rescue.use`、
目标在 `rescue_nodes` 且原任务任期有效。任务身份由运行时注入。
工具不能提供端点、命令、角色、凭据或可达性证明。

- `not_submitted` 表示没有可用路径或同一查询仍待对账，本次未预留执行。已预留的操作沿用原 SQLite
  `mesh_executions` 和成员在途记录，同一编号再调用仅返回原记录。
- `unknown` 时保留原编号、目标、代次与动作，加入 `status_only: true`。
  可选择另一条已认证路径查询原结果。对端缺记录、拒绝或超时都不能证明原操作没有发生。
  排空期间仅允许在授权仍有效时核对此前在途的查询。最后一条结算后转为暂停。
- operator 用 `operation` 加 `node_id`、`operation_id` 读取本地记录，退网后也可查。
  迟到回执可结算原操作，无法恢复已撤授权。
- 安全撤下路径前，需在替代路径上独立完成另一次获准查询。
  operator 用 `release` 传 `node_id`、`generation`、原 `path_id`、
  `replacement` 和替代路径的 `operation_id`。服务拒绝相同配置端点，
  通过替代路径复读结果，复核授权和路径修订号后才标记退出。
  不同地址仍可能共享物理网络，实际拔线前需由宿主确认物理独立性。此操作不会拔线。
- 受管 SSH 使用[本地固定动作入口](RESCUE-LOCAL.md)。宿主核验过的命令表、原别名、
  主机密钥检查及单动作授权同时生效。HTTP 与 Agent 不能传入 SSH 策略或直接执行命令。
  SSH 未知结果保留待查，不能将设备查询回执当成 SSH 的执行证明。

隔离验证使用 `python3 -m unittest tests.test_rescue_operations`。
覆盖回环 RPC、原始 Worker 工具入口、模拟 SSH、链路中断和授权变化。真实网络切换另验。

## 接手同一任务的设备查询

Worker 换机或重新领取原任务后，先通过原入口调用
`mesh(action="rescue", arguments={"action":"handoff","arguments":{"node_id":"sample-device","generation":1,"query":"disk"}})`。
运行时携带当前任务编号和新任期。调用者需有 `rescue.use`、原设备范围、有效租约和对应查询授权。
该操作只读本地账本。原任务若已进入 `needs_review`，仍须按原流程核对。

- `pending` 列出本任务在该成员代次、该查询下未结的原操作编号。
  逐项调用上文的 `query` 并指定原编号和 `status_only: true`。可换用已核实的另一条路径。
  即使对端返回 `missing`，原操作仍为 `unknown`。另起编号将得到 `not_submitted`。
- `latest_finished` 提供本版本保存的最近一条已结编号。按该编号只读原结果，不会再次采样。
  空值或空列表不能证明从未执行。升级前已结的查询仍可按已知原编号读取。
- 对账保留原发起者和原路径。旧任期或已撤权的调用者无法取得迟到的样本。
  通过认证的迟到回执仍可结算原记录。排空只允许核对本任务的在途查询。
  退网后只由 operator 本地查原记录。重新入网不继承旧代次的读取权限。
  同任务同设备同查询若仍有旧代次未结操作，将返回 `rescue_previous_generation_pending`，
  其他任务可独立执行。

## 被动等待期间原设备返回

原有受信 agent_peer 可通过 `mesh-rescue --action reconnect` 发送空参数通知。
仅适用于已授权 `rescue.return`、在本机私有 peer 配置中固定了原 `node`、
`rescue_generation` 和 `rescue_path` 的身份。通知只能触发这条预配置路径的
一次只读核验，仍受退避限制。成功后恢复路径，业务授权单独复核。失败不会
重置两小时窗口。退网、暂停和撤销会阻止核验。再次入网后，上一代未结算的
操作列入 `previous_in_flight`，保留原记录，不阻塞新代次的排空。
