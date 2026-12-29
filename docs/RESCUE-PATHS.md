# 救援成员的链路切换与恢复

`RescuePaths(store, members.guard)` 供节点本地受信适配器使用。成员状态与代次由
`guard(db, node_id, generation)` 在同一 SQLite 事务里校验。路径保存在本机
`meta` 的 `rescue_paths:` 键下，沿用现有 Store，不增加业务复制表。普通
`Network.links()`、A2A 权限和 SSH 执行授权互相独立。

## 发现、验证与选择

1. 先按成员身份选择已授权的本地适配器。对每条线索调用
   `paths.discover(node_id, generation, path_id, kind)`。路径 ID 是私有适配器
   的短别名，不能包含地址、凭据和命令。类型支持 `usb`、`wifi`、`ethernet`、
   `lan`、`ble`、`public`、`vps`、`relay`、`ssh`、`paired` 和 `other`。
   类型只表示传输方式，声明一种类型不会安装驱动或授予设备权限。
2. 适配器核实对端后调用 `observe`。例如，现有 `near_link.exchange` 在验证
   原成员证书和返回帧后可提供 `authenticated_node=reply['source_node_id']`。
   单独的 `pong` 只证明身份及连通。只有经本地验证的能力才可放入
   `capabilities`，不能从入口请求或对端自述复制。观察有效期 `ttl` 以本机秒
   计，每次观察替换以前的能力。链路断开时调用 `failed`。
3. `select(node_id, generation, capability, bytes_to_send=0)` 只在有效路径中选择，
   依据实测时延、指定字节数的传输耗时和历次成功率排序。执行前仍需检查
   当前授权，并在预留原操作的事务中调用
   `require(db, node_id, generation, path_id, capability)`。选择路径不产生任务。

## 用现有监督循环恢复连接

每轮调用一次 `paths.probe_once(node_id, generation, probe)`，最多领取一条到期路径。
本地 `probe(path)` 从私有绑定解析路径，执行有超时的只读验证，返回 `observe`
关键字参数。网络往返不持有 SQLite 写锁。过期、已被新观察取代或与新入网代次
不符的回调不生效。无需另开守护进程。未绑定适配器时不发起探测。

全部路径失联起，默认主动探测 7200 秒。可调用
`set_probe_window(node_id, generation, seconds)` 修改时长，零表示仅等主动返回。
重启、发现新线索和探测失败均不重置失联时间。`status` 返回 `lost_at`、
`probe_until`、各路径状态和重试时间。到期只停主动探测，成员记录继续保留。
已验证的原设备可经新地址或另一条已授权连接主动回来。撤权或主动退网由成员
校验拦截，不能按被动失联自动恢复。

## 地址或认证资料变化

使用[受管查询](RESCUE-OPERATIONS.md)的宿主应在私有 `rescue_routes` 中更新地址，
保持原成员、代次和路径别名，然后按原方式重新载入服务配置。入口和返回通知
均不能提供地址。NearLink 检查同一 Mesh、本机节点、目标证书指纹及双向 TLS。
配置的地址或端口、对端指纹、客户端凭据文件等变化后，旧验证、尚未完成的探测
和拔线依据失效。路径记录仅保存本地绑定摘要，接口不返回地址、凭据或摘要。
升级前缺少绑定摘要的受管路径也需重新探测。

下一次到期的 `probe` 只核对原身份和查询能力。两小时窗口到期后，由原设备
通过已授权的 `reconnect` 通知请求一次核对。变更地址不会延长窗口或恢复过期授权。
发送前若任务任期、成员代次、动作授权或路径发生变化，阻止本次发送。已经预留的
操作保留原编号。另一条路径可用时，用 `status_only` 查原结果，无需提交新动作。

## 拔线前核实替代路径

在替代路径独立完成获准的原能力操作后，由执行适配器调用
`record_receipt(node_id, generation, replacement, capability, operation_id, receipt)`。
此处只登记真实执行，不能把跨路径查询到的旧结果当成新路径执行。
每个能力保留最近一次完成的操作编号和内容摘要，完整结果留在原操作账本。

调用 `release(node_id, generation, original, replacement, capability, operation_id,
read_receipt=reader)` 时，`reader(path, capability, operation_id)` 必须通过替代路径
只读查询同一操作。例如 `device_query_rpc` 使用原 `query_request` 的
`status_only=True`。未知、失败、回执内容不一致、切换中途失权或链路变化时
保留原连接。确认后仅将原路径标记退出，不直接操作硬件。不得重放未知动作。

隔离验证使用 `python3 -m unittest tests.test_rescue_paths tests.test_rescue_near`。覆盖实际设备查询 RPC
与原回执、临时证书双向 TLS 回环、地址切换、模拟时钟、并发领取和撤权。真机拔线与网络切换仍需单独验收。

## 取回文件时选路和切换

本机文件入口只在已安装的同一份清单内选路。每条路线先单独验证目标和文件，
路径编号绑定原设备、代次、文件、验证编号、端点和认证配置。设备查询回执和
其他文件的授权均不能复用。更换凭据后，`overview` 不再把旧路径列为可用。
主机别名指向同一端点时拒绝作为两条路径使用。地址比较不发起 DNS 查询，
其他域名是否实际指向同一网络仍由宿主确认。

每次选择都考虑剩余字节数，`file-status` 的 `selection_reason` 说明依据。

| 值 | 依据 |
|---|---|
| `verified_path` | 仅有一条经过验证的可用路径。 |
| `measured_latency` | 尚无有效吞吐或无需传输，用探测时延和成功率选择。 |
| `measured_transfer` | 按实测时延加剩余字节的预计传输时间，再除以历史成功率。吞吐按每块读取得到的有效速率平滑更新。 |
| `path_changed` | 原操作内发生过换路。 |

传输中断后只换用仍符合条件的路径，从已提交偏移继续读取原文件。备用路径
过期时可以按原绑定重新核实一次。一次调用中不会重试已经失联的路径。
设备拒绝访问、验证失败、暂停或退网时停止读取。所有可用链路中断后，
用原编号 `resume`，接收端先核对已保存的数据。授权只覆盖当前成员代次。

### 本机确认退出一条文件路径

先用 `overview` 核对同一文件的两条有效路径。替代路径必须独立完成一次
非空文件取回，在 `file-status` 中确认其 `path_id` 和原 `operation_id`。
混合路径完成、已取消、过期或尚未校验的传输不能作为退出依据。
如果此前没有替代路径的完整传输，可以按本次授权指定一条已安装的路径读取。
用新的文件操作编号保存单独的结果，原编号仍用于查原回执。指定路径失联时，
本次取回和后续 `resume` 仅等原路径恢复，避免用其他路径完成独立验证。

```sh
python3 -m assistant_mesh.rescue_files --config "$SERVER" fetch \
  --node-id "$NODE" --operation-id "$OP" --file-id "$FILE" --path-id "$NEW"
```

用上述替代路径的完整回执申请退出旧路径。

```sh
python3 -m assistant_mesh.rescue_files --config "$SERVER" release \
  --node-id "$NODE" --operation-id "$OP" --path-id "$OLD" --replacement "$NEW"
```

命令按原编号从替代路径独立复读整份文件，逐块校验权限，最后核对原摘要。
这会额外读取一次文件。复读不写接收目录，也不退回旧路径。只有原授权、安装绑定、
路径修订号和回执全部仍有效时，才将旧路径标记为 `released`。命令不会断开
SSH 服务或物理连接。回执丢失时通过 `overview` 查看旧路径的 `released_to`。

云端隔离验证使用 `python3 -m unittest tests.test_rescue_file_routes`。通过两条
回环连接模拟响应丢失、恢复和拒绝访问，配合临时账本核对换代与退出。
