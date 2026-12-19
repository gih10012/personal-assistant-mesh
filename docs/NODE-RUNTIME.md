# Node-owned agent runtime

每台获授权的终端都可以有自己的 agent、账本和原生会话。在线时它作为 Leader 能调用的并行 agent；找不到 Leader 时仍接受本人本地工作、记录故障、运行已有且可用的模型，并按持久退避重新寻找**已配置**的 peer。脱网不是自动成为全局 Leader，也不意味着未安装的离线模型突然可用。

`assistant_mesh.node.Node` 是实际监督器，`run(config, config_path)` 是 CLI 入口：

```bash
python3 -m assistant_mesh --config /absolute/private/node.json node
```

它可以拥有本节点的 loopback `serve` 和 `Worker`，也可以作为既有 authority 的 companion，只监督组网，不启动第二个 server/worker。ClawBot、ChatGPT Live 等属于用户通信入口，**不是此节点的工作区**；节点网络不依赖任何入口持续在线。

## 两种终端间沟通

| 路径 | 含义 | 本节点监督器如何处理 |
| --- | --- | --- |
| A2A：`mesh-a2a/1` | 已认证 agent 消息、持久任务回执和结果 | 固定 sender/destination、稳定消息 ID、同内容幂等接收、原生连续会话；这是项目自有协议，不冒充 A2A 标准 |
| agent → SSH/其他执行通道 → 机器 | 在目标机执行本人授权范围内的命令 | 独立执行账本和权限；不能据 SSH 可达性声称远端 agent/Leader 已上线，未知执行结果不自动重放 |

监督器使用 A2A 的私有 RPC，跨机必须是 TLS 或预先建立的 SSH loopback 隧道。它不会扫描主机、新增 ssh alias、跳过 host key、擅自安装模型、提升权限或购买算力。SSH 通道见 [NETWORK](NETWORK.md)。

短查询可在当前对话里调用 `mesh(action="device_query", arguments={peer, query})`。
`disk` 返回目标设备用户主目录所在文件系统的总量、已用和可用字节，`battery`
读取 Linux 电源状态。结果包含实际设备和观测时间。目标 `/v1/mesh/device-query`
要求现有认证与 `device.query` 权限，调用方的 `device_query_peers` 由机主将
节点映射到原私有 TLS 或 Unix 客户端配置。需要跨链路核对原回执时，改用带
`near` 和 `control` 的节点配置。当前对话直接返回结果。配置和选路见
[近缘设备查询](NEAR-LINK.md#设备查询)。

## 私有配置合同

以下是结构示例，不包含真实凭据。配置和 token 放在仓库外的本人 `0700` 目录，普通文件 `0600`、不可是 symlink。参数中的路径需改成部署环境的**绝对路径**。`node.json`：

```json
{
  "node_id": "laptop",
  "local_server_config": "/absolute/private/laptop-server.json",
  "local_worker_config": "/absolute/private/laptop-worker.json",
  "start_server": true,
  "start_worker": true,
  "poll_interval": 1,
  "auto_maintenance": true,
  "reconcile_remote_children": true,
  "peers": [
    {
      "node": "cloud",
      "authority": "cloud",
      "client_config": "/absolute/private/laptop-to-cloud.json",
      "report_results": true
    }
  ]
}
```

`laptop-server.json`：

```json
{
  "node_id": "laptop",
  "database": "/absolute/private/laptop-ledger.sqlite",
  "port": 17681,
  "peers": [
    {"role": "operator", "token_file": "/absolute/private/local-owner.token"},
    {
      "role": "worker",
      "node": "laptop",
      "token_file": "/absolute/private/local-worker.token",
      "capabilities": ["agent", "mesh.node:laptop", "a2a.send"]
    },
    {
      "role": "agent_peer",
      "node": "cloud",
      "token_file": "/absolute/private/cloud-to-laptop.token",
      "capabilities": ["a2a.delegate", "a2a.report"]
    }
  ],
  "network_peers": {"cloud": {"send_allowed": true}}
}
```

`laptop-worker.json` 复用现有 Codex/Pi worker 配置，仅让其 `control_url` 指向本节点 authority：

```json
{
  "node_id": "laptop",
  "control_url": "http://127.0.0.1:17681",
  "token_file": "/absolute/private/local-worker.token",
  "capabilities": ["agent", "mesh.node:laptop", "a2a.send"],
  "codex": {
    "executable": "/absolute/path/to/authorized/codex",
    "workspace": "/absolute/authorized/workspace",
    "auth_home": "/absolute/authorized/codex-home",
    "model_policy": "catalog-first",
    "sandbox": "danger-full-access"
  }
}
```

原生 Shell、联网和其他 runtime 功能保留；Mesh 是额外提供的全网受管能力入口，不是限制本机工具的门禁。意外脱网后 agent 仍能自主联网、排障、尝试其他路径重并网；新路线核验后可以登记成推荐/调优的 Mesh 能力。远端 Mesh 调用检查认证和授权，不阻断原生功能。见 [核心合同](MESH-PRINCIPLES.md)。Codex 的实际启动命令和认证目录要沿用本人已授权部署，不能只把示例路径原样填进去；默认不接新收费 API。`laptop-to-cloud.json`：

```json
{
  "control_url": "http://127.0.0.1:17680",
  "token_file": "/absolute/private/laptop-to-cloud.token"
}
```

这里 `17680` 是已配置的 **SSH 隧道本地端口**，不是明文跨网地址。cloud authority 必须把该 token 绑定到 `role=agent_peer,node=laptop`，并明确授予 `a2a.delegate`/需要时 `a2a.report`。token 是文件引用，不进入模型提示词、命令行或公仓。

### 云端访问 laptop：私有 Unix reverse endpoint

2026-12-03，`assistant-mesh-reverse-tunnel.service` 已迁到 `amita-tokyo`。
东京原受信调用身份通过用户私有目录中的 `laptop-client.json` 访问此套接字。
实测东京发出的磁盘查询返回原 `laptop` 节点数据，原 A2A 鉴权握手也通过。
电脑上运行的 Leader 和 Claw 用相同的设备权限直连本机。它们处理磁盘和电池
查询时可直接返回结果。

原 `cloud` 对端可以通过独立的 `report_client_config` 接收设备任务结果。
电脑仍用原任务 ID 和报告 ID，通过东京的私有转发验证逻辑节点身份与回报协议，
再提交同一回报。该资格只提供 A2A 回报和对应握手。原委派、结果查询和通知路径
继续根据各自的原始身份运行。旧主路径故障时，报告端独立退避，原未确认回执会保留。

反向入口不开放 TCP。cloud `laptop-client.json` 结构如下，替换为 cloud 本人绝对路径：

```json
{
  "control_url": "http://127.0.0.1:17681",
  "token_file": "/absolute/private/cloud-to-laptop.token",
  "unix_socket": "/absolute/private/laptop-a2a.sock"
}
```

`unix_socket` 存在时只有 AF_UNIX 通道；`control_url` 仅作 loopback 协议元数据，不连接它的 TCP 端口。socket 每次请求核验本人所有、0600、直接父目录0700、所有祖先无 symlink；缺失或权限不正确直接拒绝，不使用环境代理、重定向或 TCP 兜底。响应读取上限8MiB。

先部署新的 Client 和 `check_reverse_socket.py`，再安装 [reverse service](../deploy/assistant-mesh-reverse-tunnel.service)。云端实际 `StreamLocalBindMask` 须产生0600 socket，客户端选项不是远端验证替代。启动前 guard 只删除此精确路径下本人私有且连接明确返回 ECONNREFUSED 的 stale socket；活连接、普通文件、symlink 或任何不确定错误保留并拒绝启动。不能用 `rm -f` 或 ssh 全局 `StreamLocalBindUnlink` 绕过保护。云端 `GatewayPorts=yes` 时 `-R 127.0.0.1:端口` 也不能保证私有，因此不得启动旧 TCP reverse unit。

中央服务器 companion 使用自身 `node_id`、既有 `local_server_config`/`local_worker_config`，并设置 `start_server=false,start_worker=false`。此时可以引用中央既有 Leader worker 的配置；监督器不会启停它，不复制 ClawBot receiver。既有 worker 和 server peer 仍须包含自身 `mesh.node:<node_id>` routing capability。

嵌入模式的 Worker/授权 peer 禁止 `leader` capability，只有本人固定 `node` 和本机 routing capability；配置中的 local-worker token 必须只匹配 server 中一个正确的 worker peer。**`mesh.node:*` 是任务目的机器的 fence，不是模型工具白名单，也不是性能等级**。性能、模型、资源和可达路径在动态能力目录表达，而不靠硬编码角色排代。

## 连续记忆、自治和恢复

### AMITA 独立 Codex 环境

每个计算节点给 AMITA 指定独立的 `auth_home`，启用
`strict_auth_home` 和原生记忆。授权由本人在该配置内完成。安装
`amita-worker@amita-workers` 时，在该节点的 AMITA 配置内用原生 Codex CLI
登记仓库的本地 marketplace，再安装插件。插件提供设备查询和入口跟进 Skill。
设备专属插件只在可使用原设备能力的节点启用。

核对当前实际配置中的账号类型，用 `skills/list` 验证 Skill 发现。迁移会话时
用原任务保存的选定 Codex artifact 恢复同一 thread，沿原回执核对。owner 通用
记忆可先存入 AMITA 工作区独立文档，由本工作区的 `AGENTS.md` 按需引用。通过
受信渠道同步这个选定版本。Codex 继续在各节点自己的环境维护生成的记忆。

2026-12-12 使用各自专用配置运行 [原生能力检查](../deploy/NATIVE-PROFILE-PROBE.md)。
东京读到 19 个已启用插件、32 个已启用 Skill，笔记本读到 20 个插件和 9 个
Skill。两端的记忆、记忆使用和生成设置全部启用。数量包含账户可见的插件，
具体工具权限需分别核对。笔记本的 niri 插件留在原设备。Claw 原 thread
可在独立配置中读回。两端已启用通用偏好的增量同步。

### 通用偏好同步

把选定条目写进专用私有仓库的 `OWNER-PREFERENCES.md`。工作区同名文件
指向这份文档，使用编辑器原子替换时应先解析其真实路径。原生 Codex
会话、自动生成的记忆、凭据和本机插件各自独立。当前节点由
`amita-shared-preferences.service` 记录本机修订。笔记本使用原 SSH
身份与东京交换修订，东京从本地待合并分支接收。两端每两分钟检查一次。

在私有仓库上设置 `amita.memoryNode` 和节点专属的 Git 署名，主分支为
`shared`，两端共用已审阅的初始版本。发起连接的一端用私有环境文件
`~/.config/amita/shared-preferences.env` 指定 `AMITA_MEMORY_PEER_ARGS="--peer tokyo"`。
通过 `git log --all --oneline` 追踪来源。撤销偏好时从文档移除对应条目。
独立修订可自动合并。同一处修改冲突时，服务输出 `needs_merge` 和双方
版本号。负责的 Agent 核对两边内容后合并原分支，保留两个父版本。

Codex 部署不能只检查 `--version`。维护工具支持同一官方完整 artifact 的
保留布局安装，要求明确版本、target 和整个 artifact 的 SHA256：

```sh
python3 -m scripts.upgrade_runtime --artifact /private/codex-package.tar.gz \
  --sha256 VERIFIED_WHOLE_ARTIFACT_SHA256 --version VERIFIED_VERSION \
  --target VERIFIED_TARGET --install-dir /private/owned-runtime
python3 -m scripts.runtime_admin --config /private/worker.json set-cloud-runtime \
  --package-dir VERIFIED_INSTALL_RESULT_PACKAGE_DIR \
  --sha256 VERIFIED_WHOLE_ARTIFACT_SHA256
python3 -m scripts.probe_native_shell --config /private/worker.json
```

安装器验证主程序、同树 code-mode-host 和资源目录，对整个已保留 artifact
和提取文件复核后才能切配置；不混装 helper，不覆盖已发布版本。此检查
只在显式部署维护时运行，不是原生 turn/Shell 的额外门禁。版本配对不固定
模型选择，也不是“不许 agent 安装别的工具”。probe 使用未知文件的哈希
挑战与原生工具输出核验执行，不能仅凭模型说“执行成功”算通过。

`mesh(action="runtime_diagnose", arguments={})` 是 Worker 绑定的本节点只读
布局观察，不接受调用者选择其它 config/path，且不依赖 Mesh heartbeat。
旧线程未注入新 dynamicTools 时，可用
`python3 -m scripts.runtime_doctor --config /private/worker.json`。它只读取
canonical package manifest 和组件元数据，不读 auth/token/历史、不联网、
不推理或修改文件；wrapper/Pi/不可发现布局标 unknown，不判为禁止使用。
`layout=complete` **不是**来源/完整性、活跃进程、模型、Shell 或网络验证。
agent 参考数据同时提供 install/switch/probe 的推荐句柄，未自动执行。

Node 每 30 秒作一次同样的可选布局观察，包括由独立 systemd unit 管理
Worker 的 companion。只发现可信 canonical 布局明确缺件时，登记一个
`@local-runtime` 内部故障 episode，并按 `auto_maintenance` 配置安排本节点
独立维护任务；wrapper/Pi/未知布局不判坏。观测或其可选记账失败不会停止
原生 Worker，错误正文不外泄，状态明确标记是否持久化；canonical 包组件故障
使用独立表、类型化事件和独立维护任务 ID，不限制合法 peer 命名，
也不与同名 peer 重连混淆。可选故障查询失败标 unknown/需要关注，不是假健康。布局恢复或
heartbeat 都不能清除这个执行故障提示；目前尚无自动执行验收/故障关闭
闭环，不能把维护任务完成或 `runtime_execution_verified=false` 改报为
Shell 已恢复。观测不自动切包、联网、消耗模型额度或重放业务任务。
从旧版升级时，仅核对固定组件故障事件及旧任务身份来保留 attention；
证据含糊则标 unknown，不将合法同名 peer 改作内部组件、不删历史或
重放任务。可选 schema/migration 失败也不停止原生 Worker。

自有 Worker 的启动失败/意外退出同样使用独立组件记录（`local-worker`），
不与合法同名 A2A peer 共用故障、维护任务或恢复事件。节点状态分别报告
`worker_incident_status` / `worker_attention_required` 和运行包组件的
`runtime_incident_status` / `runtime_attention_required`。监督器拥有的同一代
Worker 存活至少 30 秒，并且收到本次启动后、最近 60 秒内且不在未来的
本节点认证心跳，才可清其启动故障。故障与恢复串行登记，失败 generation
防止旧健康检查抹掉新失败；这个恢复**不证明 Shell、模型或网络已验证**，
不清运行包故障或 peer 故障。外部 Worker companion 不冒称拥有该进程。

旧 Worker 故障只凭固定事件链、episode 和原维护任务身份保守迁移；不改
旧 peer 行、不创建/重放旧任务，含糊证据保持 unknown。可选记账失败时，
即使旧组件行是已恢复也不能掩盖新失败；状态查询/恢复记账错误不关闭
健康原生 Worker。核心 authority/任务租约和启动退避错误不被这些
可选观察的异常处理吞掉。

常驻 Worker 的真实执行验收使用已有 authority，不创建独立 Codex：

```sh
python3 -m scripts.probe_worker_shell \
  --operator-config /private/operator.json --worker-config /private/worker.json \
  --server-config /private/server.json --state /private/probe-state.json \
  --submit --timeout 180
```

在该 Worker 所在节点运行，state 放在已存在的本人 0700、git 之外目录。
仅显式 `--submit` 提交一个固定 ID/body、独立 scope、固定目的节点的任务；
默认只查同一 state。超时不新建 ID、不重放模型，不修改 Global Leader
线程或工作区。完成还须核对同节点/授权 profile/指定原生 turn 的实际
挑战命令、匹配 call_id 的未知哈希输出与最终答案。`--server-config` 只读
交叉核对该任务账本，原生会话读取仅选这条探针。探针不自动证明 systemd
或 /proc 进程身份，部署者须另行核对；requested read-only 不是原生沙箱。

官方 [0.159.2 install-context](https://github.com/openai/codex/blob/rust-v0.159.2/codex-rs/install-context/src/lib.rs)
从 canonical `bin/codex` 发现 sibling resources/PATH；维护安装器据此校验
布局，并保留/复核归档目录权限。不会为模型另造资源路径或限制其原生 PATH。

已有授权推理 profile 可在 turn **开始前**通过原生
`account/rateLimits/read` 查询；明确耗尽才跳到下一已有 profile，未知或旧
协议不构成禁止推理。它不购买 credits、消耗 resets 或更换 Chat/Live 主账号。
启动后的 quota/网络失败仍保留任务和原生会话，不假设没有外部效果、也不
用新 ID 自动重做；有确定零效果证据才可单独核对后续接。

明确 quota 失败的独立维护审计默认只读：

```sh
python3 -m scripts.reconcile_native_quota \
  --worker-config /private/worker.json --server-config /private/server.json \
  --task-id ORIGINAL_TASK_ID --rollout-path ORIGINAL_NATIVE_ROLLOUT
```

只有原任务 `needs_review`、授权 profile/节点/scope/thread/turn 一致、指定
turn 终态明确 quota 失败且无执行记录才 eligible。审核通过后显式追加
`--apply --expected-epoch AUDITED_EPOCH`；脚本再次核验完整前态/日志，保存
审计备份与完整历史，以 CAS 释放**同一任务**。任何执行或未知记录都拒绝，
不能用于网络超时、结果未知的工具或泛化业务重试；不会清空其它任务的
side-effect marker，也不删失败轮或已有 session chunks。

公共 artifact 的可选并行下载单独提供：

```sh
python3 -m scripts.fetch_artifact --url PUBLIC_HTTPS_RELEASE_URL \
  --size VERIFIED_WHOLE_ARTIFACT_SIZE --sha256 VERIFIED_WHOLE_ARTIFACT_SHA256 \
  --output /private/owned-directory/package.tar.gz --workers 4
```

要求调用者事先核对官方大小和完整 SHA256、各段返回准确的 206 Range，
全部组装校验后才 0600 原子发布；既有错误内容不覆盖。它不接受账号凭据，
不继承环境代理，也不修改原生网络/代理环境。原生 curl、fish、SSH 或其它
下载方式仍可使用；此额外能力的失败不表示这些原生能力不可用。

可显式加 `--resume-parts-directory /private/parts-snapshot` 复用本人所有的
0700 分段快照，维持原 size/SHA256/workers。严格检查全部分段及权限，
只下载每段缺失后缀；快照不修改，整包仍需同一官方 SHA256 才发布。需要
已授权代理时可显式加 `--proxy-url http://127.0.0.1:PORT`；只作用本次下载，
无凭据、query、fragment 或 SOCKS 支持，不读环境 proxy/bypass 或改全局
网络配置。其它原生下载工具和代理路线不受这些额外接口限制。

当下载完成但另一节点的直连下载不可用，可在本人选定的原生传输之外
使用纯本地分段工具。它不执行 SSH、不选择网络路线、不接触认证：

```sh
python3 -m scripts.artifact_parts split --source /private/package.tar.gz \
  --parts-directory /private/new-upload-parts --size VERIFIED_SIZE \
  --sha256 VERIFIED_WHOLE_ARTIFACT_SHA256 --workers 8
# 用本人已授权的原生方式传递全部 part-000 … part-007，保持 0600/0700。
python3 -m scripts.artifact_parts join --parts-directory /private/upload-parts \
  --output /private/new-package.tar.gz --size VERIFIED_SIZE \
  --sha256 VERIFIED_WHOLE_ARTIFACT_SHA256 --workers 8
```

分段数量/长度必须相符，join 再验证同一个完整官方 SHA256、传输前后
文件身份和内容；缺段、部分数据、额外文件、变化或错误 digest 都不发布。
既有文件不覆盖。并行只是可选传输方式，不保证物理带宽会增加；随后仍须
调用完整包安装器，不能拿每段校验代替整体来源与实际执行验收。

模型 runtime 的服务模板不额外设置 `NoNewPrivileges` 或 `PrivateTmp`，不会把 Mesh API 策略变成原生工具的进程权限/临时目录隔离。它仍以本人账户运行并受该账户既有 OS 权限约束，不新增 sudo 授权。只运行控制面或 SSH transport 的服务与模型 worker 分离。

- 本地/A2A 任务的 native scope 由目的节点、认证主体、项目和 agent 身份组合哈希，支持同类项目连续 native thread，不与 `leader:owner` 或其他 peer 的记忆混用；Codex 原生 compaction 仍负责压缩。
- 维护任务使用本节点独立 scope/memory scope、固定目的机器 routing capability。每个故障 episode 只创建一个任务，重试不会每轮新建“修复”任务。一次完整健康轮次才结束 episode；只收到 `hello=200` 不足以证明 delegation/report 权限正常。
- 每次连接必须核对 `node`、`authority`、`protocol` 和 `a2a_idempotent_receive=true`。Leader epoch 与相对剩余租约在本地时钟检查；旧、冲突或不匹配公告进入退避，绝不自行改全球租约。
- 连接失败、认证拒绝、协议失败、操作失败都有持久指数退避和确定性 jitter，进程重启也不能绕过退避。hello 成功不会重置尚未解决的操作失败计数。
- 回执丢失可恢复**相同 ID 和相同内容**的 A2A 消息，因为目标接收合同已验证；这不意味着 native 模型执行 exactly-once，更不能套用到 SSH 命令。
- 首次明确 `403` 或首次发送前本人撤回发送授权，持久标记 `denied`，停止自动发送；如果之前已尝试且结果未知，后来的 `403`/撤权仍是 `unknown`，不能声称先前没执行或发新 ID 重跑。
- 开启 `reconcile_remote_children` 时，只有监督器的已认证、owner-bound `/mesh/task` 读取匹配持久 acceptance receipt，才把既有账本代理子任务结算并唤醒等待父任务；未经验证的 report 只是证据。确定初次未交付会变 `needs_review` 而不是“远端完成”，结算前崩溃可重启恢复。
- 节点只汇报源自该 peer 的 A2A 任务，不把本人本地自主任务广播给任意 Leader。report 被明确拒绝后不会不停重发；未知报告用同 ID 恢复。
- Worker 构造失败/异常或意外正常退出也持久退避；稳定运行至少 30 秒且权威账本看到本机 heartbeat 后才清掉 runtime failure。owned authority 死亡会使监督器失败并由 systemd 重新拉起，不假报在线。

`node_runtime.model_availability=not_verified_by_transport` 是刻意保留的边界。没有可用 backend 时，实际 Worker 将任务保持 `waiting_backend`/`waiting_auth`，而不是返回虚构结果；本地记账、诊断任务准备、确定性连接检查仍可进行。有预配置且可用的离线模型，才可能继续模型推理。安装离线模型、收费 provider、自动选最佳调度和技能发布回滚仍需各自实现/实测。

`mode` 表示有无可达的远端 Global Leader 租约，不是物理断网判断。
`a2a_reachable` 和 `leader_reachable` 单独表达近期认证连接与 Leader
可用性；本节点可与无 Global Leader 的 peer 正常通信，同时保持
`mode=autonomous`。是否断链要看具体 link 的可达/期限/错误证据，不能
据这个 mode 禁用原生网络或 Shell。

已知待迁移边界：旧 `local-worker` 启动故障仍复用旧 peer incident
命名空间，尚未套用上述 canonical 包组件的独立表迁移。现部署 peer 为
cloud/laptop，不受该名字碰撞影响；该旧路径的任意 peer 名隔离仍需
单独实现与回归验收，不能声称已统一解决。

## 服务与验收

参考 [node service 模板](../deploy/assistant-mesh-node.service.example)，先改部署路径再安装为新的本人 user service，不覆盖既有服务。它不 `Requires` tunnel/global authority，因此脱网照样启动；退出只关闭自身 child/server，并释放私有 supervisor flock，不能按名字杀掉别人的进程。

```bash
python3 -m unittest discover -s tests -p test_node.py -v
```

测试在临时本人私有目录启动真实 loopback HTTP authority，覆盖：断网/重连和本地租约、跨节点目的机器 fence、身份/协议/幂等接收合同、真实回执丢失防重复、操作退避/故障 episode 防风暴、权限撤销、remote proxy receipt-bound 结算和父任务唤醒、未知拒绝不能假结算、私有配置与 token、owned supervisor 锁、runtime failure，以及实际 Worker 无 backend 时 `waiting_backend`。模型结果处的 ledger fixture **不是离线模型推理的验收**，也不能据 loopback 测试声称云端双向组网已部署或手机已收到消息。真实部署/跨机证据另外记录在 [ACCEPTANCE](ACCEPTANCE.md)。
