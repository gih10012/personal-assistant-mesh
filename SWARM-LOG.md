# AMITA 开发登记簿

**本人已明确恢复，原 Astra 接续协调。** 真实工作台接线优先；平板已独立入网，双机接续待验。
两仓共用本文件。时区为北京时间。只记录公开的开发进度，工作树填短名或分支名，私有路径、账号、业务内容和运行回执留在原节点。

## 先登记，再动手

- **建工作树前**，在最新版本查相同任务、范围和负责人。已有记录就接续；没有才加一行预登记，写明准备做什么、交付标准、仓库、基线和拟用分支。推送并回读确认后再建 worktree。
- **状态一变就更新同一行**。开工、交接、受阻、产生提交、推送、开 PR、合并、部署、验收或停止均立即写回。保留原编号和开始时间，更新最近时间、证据与下一步。没有变化不刷时间。
- **写入冲突时**读最新文件，仅合并自己那一行，禁止强推。子代理无写权限时由原 Astra 代登记并回读，再下发任务。结果不明先查原提交。文件所在分支只做协调，不合进产品主干。
- **合入不等于交付**。保留终态与证据，已结事项移入下方历史。无人运行但仍写着进行中时，先查原分支、PR 和执行状态，查不清标为待核对。

## 当前记录

| 编号和原任务 | 负责人 | 仓库 · 基线 · 分支 / 工作树 | 开始 / 最近更新 | 状态 | 结果或验收条件 | 下一步或恢复条件 |
|---|---|---|---|---|---|---|
| 1227-A · PAM-005 | Cloud Codex · 观察 | Mesh · `c4258a3` · `cloud/rescue-observation-adapters` | 12-27 17:43 / 12-27 22:09 | 已推送回读 · R2A | 受限 Linux USB、网络接口及 NearLink 生成可供 discover 使用的本地观察，区分硬件和认证。 首轮 8 项通过，含临时证书 mTLS 回环与快照读取。 `64e8cf9` 观察、入网、运行时及网卡 54 项通过，含观察者换证、配置变更和过期。 | 与 B 在 G 验证受信观察入网。 |
| 1227-B · PAM-005 | Cloud Codex · 入网 | Mesh · `c4258a3` · `cloud/rescue-guided-entry` | 12-27 17:43 / 12-27 17:49 | 已推送回读 · R2B | 沿原授权和观察串联发现及入网，提供成员、路径、权限与缺项汇总。 `a032fd6` 隔离 64 项通过，含明确入网、原挑战和路径复核、跨任期拒绝及只读汇总。 | 与 A、C、D 在 G 做跨模块回归。 |
| 1227-C · PAM-002/003 | Cloud Codex · 路径 | Mesh · `c4258a3` · `cloud/rescue-route-continuity` | 12-27 17:43 / 12-27 22:16 | 已推送回读 · R2C | 认证近缘链路切换、地址更新与代次撤销，原回执不重放。 28 项既有回归和 3 项近缘回环通过，含改址、跨链路对账、7200 秒后原身份返回。 `13a6f12` 101 项通过，含临发撤权和原任务失效。 | G 联合回归，实际链路未部署。 |
| 1227-D · PAM-004d | Cloud Codex · 本地操作 | Mesh · `c4258a3` · `cloud/rescue-local-actions` | 12-27 17:43 / 12-27 22:14 | 已推送回读 · R2D | 仅本地受信 SSH 别名与固定动作入口，模拟丢回执并查原记录。 原网络与操作 44 项、新增本地入口 9 项通过，含 SSH 模拟中断、丢回执及退网。 `b02f2d5` 82 项回归通过，含 11 项入口用例。终态输出留在本机。 | G 验证联合回归，真实宿主适配器未接入。 |
| 1227-E · PAM-005/006/009 | Cloud Codex · 历史接续 | Mesh · `c4258a3` · `cloud/harmony-chat-locate` | 12-27 17:43 / 12-27 22:16 | 已推送回读 · R2E | 只读原会话定位，超过千条仍能跨端找回，增量游标保持独立。 只读定位端点首轮 25 项通过，双身份、千条以上历史和中途撤权。 35 项 Python 与 29 项 Node 通过，含旧版本回退和千条以上记录的定点读取。 `2b01fbb` 35 项 Python、31 项 Node 及临时账本与真实客户端方法跨语言回环通过。 | G 联合回归，鸿蒙系统与真机待验。 |
| 1227-F · PAM-005/006 | Cloud Codex · 系统恢复 | Mesh · `c4258a3` · `cloud/harmony-continuation-retry` | 12-27 17:43 / 12-27 22:13 | 验证中 · R2F | 系统接续设置失败可恢复，处理后台中断与维护身份变化。 系统接续 8 项通过，复现并修复两类失败。 | 补后台中断与维护身份切换验证。 |
| 1227-G · PAM-005/004d/009 | Cloud Codex · 协调 | Mesh · `c4258a3` · `cloud/rescue-device-integration` | 12-27 17:43 / 12-27 22:16 | 集成中 · R2G | 串行集成六路，回环联调与回归，CI 通过后合入主干并回读。 已合入本地 A、B，B 分支 CI 通过。 `4ca31d4` 临时凭据、真实 mTLS 和 CLI 回环通过，从受信观察到授权查询、退网与原回执读取。 | 本地已集成 A 至 E，核验合并结果并准备 F。 |
| 1226-A · PAM-005 | Cloud Codex · 发现 | Mesh · `49d8f31` · `cloud/rescue-enrollment` | 12-26 14:07 / 12-27 16:54 | 已合主干 · 树 A | 受限设备发现、复用原身份、明确决定后登记轻量成员与已验证能力 `89bb7cf` 15 项通过，另与 B 做隔离 SQLite 代理入网回读。 已核对提交包含于 Mesh main `c4258a3`。 | 未部署，待受信设备与实际链路验收。 |
| 1226-B · PAM-005 | Cloud Codex · 协调 | Mesh · `49d8f31` · `cloud/member-lifecycle` | 12-26 14:07 / 12-27 16:54 | 已合主干 · 树 B | 临时成员持久化、暂停排空、退网撤权、原身份转正，保留回执 `b610b19` 65 项通过，含隔离 CLI/API、到期、任期与撤销。 已核对提交包含于 Mesh main `c4258a3`。 | 未部署，待受信设备与实际链路验收。 |
| 1226-C · PAM-002/003 | Cloud Codex · 网络 | Mesh · `49d8f31` · `cloud/multipath-recovery` | 12-26 14:07 / 12-27 16:54 | 已合主干 · 树 C | 多条认证路径独立验证，断链切换、两小时探测与原身份恢复 `c533a02` 10 项通过，含原 RPC、并发退避及撤权。 已核对提交包含于 Mesh main `c4258a3`。 | 未部署，待受信设备与实际链路验收。 |
| 1226-D · PAM-004d | Cloud Codex · 协调 | Mesh · `49d8f31` · `cloud/operation-continuity` | 12-26 14:07 / 12-27 16:54 | 已合主干 · 树 D | 受管执行与设备查询跨路径按原操作对账，撤权后不再执行 B 依赖 `b610b19`。 `a5cb0fd` 仅汇合 B 与 C 依赖，待实现。 隔离测试 62 项通过，原操作跨路径对账、排空、撤权和独立替代路径确认。 `54992ac` 含 B、C 与受管操作，复核退出后只读原账本。 已核对提交包含于 Mesh main `c4258a3`。 | 未部署，待受信设备与实际链路验收。 |
| 1226-E1 · PAM-005/009 | Cloud Codex · 服务端 | Mesh · `49d8f31` · `cloud/phone-chat-feed-recovery` | 12-26 14:07 / 12-27 16:54 | 已合主干 · 树 E1 | 对话增量、回执同会话过滤及大响应分页，续读不漏不重 `9e36909` 定向 18 项及双身份回环 HTTP 通过，含 33 条有序续读、1 MiB 上限、撤权和原请求去重。 已核对提交包含于 Mesh main `c4258a3`。 | 未部署，待原设备系统与双端验收。 |
| 1226-E2 · PAM-005/009 | Cloud Codex · 鸿蒙 | Mesh · `49d8f31` · `cloud/harmony-chat-offline-recovery` | 12-26 14:07 / 12-27 16:54 | 已合主干 · 树 E2 | 鸿蒙离线队列及存储错误恢复，保留原消息与草稿 `8dc1c67` 11 项 Node 隔离用例通过，存储、草稿、附件、原回执及迟到响应。 已核对提交包含于 Mesh main `c4258a3`。 | 未部署，待原设备系统与双端验收。 |
| 1226-F · PAM-005/006 | Cloud Codex · 双端 | Mesh · `49d8f31` · `cloud/harmony-device-continuity` | 12-26 14:07 / 12-27 16:54 | 已合主干 · 树 F | 双端同任务、审批、焦点路由与近缘证据接续，保留独立身份 引入客户端依赖 `8dc1c67`。 `3ac7c79` 24 项 Node 和 7 项 Python 通过，双端定位、原审批回读、路由与近缘证据。 已核对提交包含于 Mesh main `c4258a3`。 | 未部署，待原设备系统与双端验收。 |
| 1226-G · PAM-005 | Cloud Codex · 维护 | Mesh · `49d8f31` · `cloud/harmony-maintenance-recovery` | 12-26 14:07 / 12-27 16:54 | 已合主干 · 树 G | 复用 b7a248d5 增量，调度恢复不重建登记，核对已有原型边界 协调者接续本地改动。28 项 Node 通过，含重启调度与原回执。 `423d8ae` 恢复原登记、核对身份与任期，保留独立原型。 已核对提交包含于 Mesh main `c4258a3`。 | 未部署，待原设备系统与双端验收。 |
| 1226-I · PAM-006/009 | Cloud Codex · 回执 | Mesh · `49d8f31` · `cloud/chat-origin-followup` | 12-26 14:07 / 12-27 16:54 | 已合主干 · 树 I | 对照 f175913d 与 f5ff84e3，原请求只读查询与传输证据分离 `1011e04` 复用两项增量，Chat 按原请求查询、Claw 上传及传输证据分离。固定 SDK 隔离 82 项通过。 已核对提交包含于 Mesh main `c4258a3`。 | 原入口真实回执待验；未发送真实消息。 |
| 1226-J · PAM-005/004d/009 | Cloud Codex · 协调 | Mesh · `49d8f31` · `cloud/rescue-harmony-integration` | 12-26 14:07 / 12-27 16:54 | 已合主干 · 树 J | 集成各路源码和脱敏说明，跨模块隔离验证，不合主干、不部署 本地 `c14dd50` 引入 A 和 D（含 B、C）。 本地 CLI 原挑战到退网贯通，58 项救援测试通过，含两小时后原设备主动返回。 本轮已授权合入两仓主干，不含部署。 `01f72b5` 原挑战与主动返回，`51a92dc` 汇合 E1、F、G、I，保留同会话审批过滤。 `c4258a3` 合并后定向 Python 249 项通过，鸿蒙 Node 93 项通过，缺原生 SDK 头文件跳过 1 项。 Mesh main `49d8f31` 快进至 `c4258a3`，10 条 cloud 分支均确认包含于远端主干。 | 本轮源码收尾，未部署；受信宿主及实机验收待后续。 |
| WS-INTEGRATE · PAM-008 | Astra 检查点接续者（原会话不可达），网内 Leader 负责产品 → Cloud Codex · 工作台 | Workspace · `8472a07` 后端 / `23076aa` 面板 · 两条独立树，接续 `9d038ed` · `cloud/ws-authorized-read-contract` | 12-20 12:34 / 12-27 16:53 | 已合主干 · 树 H | `b34273f` 后端适配与 `6b22df3` 接线文档，前端 `9d038ed` 固定同源读取及 401/403 清空；各自定向验证通过；前端 `astra/ws-integrate-host-reader` 已回读 `9d038ed`，私有后端未外传。尚未部署，未完成真实授权验收 12-23 远端主干 `23076aa`、分支 `9d038ed` 回读相符，两仓无开放 PR；Mesh 发现未确认，本机离线，未抢占集成权。 本轮：同源宿主隔离数据读链、撤销与测试入口。 `81b7bf1` 沿用原宿主读取，Node 18、Python 3、构建及隔离 Chromium 通过，验证合成项目投影、降权、退出及迟到响应。 Workspace main `23076aa` 快进至 `81b7bf1`，已回读，包含 `9d038ed`。 | 受信宿主及单项目真实授权未联调，未部署。 |
| PAM-005 · 平板 | 设备接入负责人 / 本机 Codex | Mesh · 运行配置 · 无新树 | 原记录 / 12-21 16:31 | 已独立入网 | 原执行中断已核对，获授权后完成配对。补齐入网转发路径并按节点绑定字节能力，真机验证、登记及重启上线通过，手机身份未变。 | 只读共享策略已对齐。系统辅助服务未启用，远程操作和双机接续待验，不重复配对。 |

| HOS-LOCAL-INFERENCE · PAM-010 | Astra 检查点接续者（原会话不可达） | Mesh · `astra/harmony-offline-inference-preflight`；`888cc42` → `astra/harmony-offline-inference-hap` 独立树 | 12-20 21:16 / 12-23 20:52 | 原未签 HAP 验证保留；接续核对，尚待官方登录 | `72ba932` 推送回读：空 HOME/隔离网络/JDK21/官方 CLT 实编 34 项，未签 HAP 288,507,403 B，摘要 `6aad2c5a…`；已核手机独立包名、零权限、五模型哈希与三库。无生成资产上传；原 USB 126 保留未重试 12-23 回读 `72ba932` 仍为远端分支头；本机离线，未恢复本地构建物或开发者会话。 | 先确认原合法浏览器会话及本机构建物可用；必要时本人完成官方登录。未创建、未签；不安装、不发布、不动 Pad 或正式包。 |

| HOS-XIAOYI-COMPARE · PAM-006 | 原 Astra | Mesh · 既有小艺只读实验 · 无新树 | 12-20 21:34 / 12-20 21:35 | 对照完成，不改平台接入 | AMITA 是 InsightIntent，只回状态/计数，不等于 A2A。第三方源码记录真机回包及未收尾，后来改 Task → Artifact → Completed，最终打通未证实 | 先核现有 InsightIntent 的正式发现和一次只读前后台验收；仅若确需 A2A 且应用具备官方权限，再用无业务内容的答复验证同一请求、三帧及客户端完成态 |

## 已结开发记录

| 编号和原任务 | 负责人 | 仓库 · 基线 · 分支 / 工作树 | 开始 / 最近更新 | 状态 | 结果或验收条件 | 下一步或恢复条件 |
|---|---|---|---|---|---|---|
| 1219-M · PAM-007 | 本地 Codex | Mesh · 9d62f63 · `docs/amita-swarm-handoff-20261219` | 12-19 21:05 / 12-19 22:31 | 已合并 | [Mesh #12](https://github.com/gih10012/personal-assistant-mesh/pull/12) · `97d8021` → `49d8f31` · CI 通过，主干回读完成 | Dot 已读回并复述规则，等待本人恢复 |
| 1219-W · PAM-008 | 本地 Codex | Workspace · 3b0347f · `docs/swarm-workspace-20261219` | 12-19 21:02 / 12-19 22:26 | 已合并 | [Workspace #18](https://github.com/gih10012/personal-assistant-workspace/pull/18) · `3e82d36` → `23076aa` · 已核对主干文档 | 文档交接完成，无应用部署 |
| 1219-I · PAM-007 | 本地 Codex | Mesh · 77394bb · `merge/amita-main-20261219` | 12-19 16:01 / 12-19 22:22 | 已合并 | [Mesh #11](https://github.com/gih10012/personal-assistant-mesh/pull/11) · `e8d061d` → `9d62f63` | 源码合入，未部署。不重复合并。 |

## 新行模板

`编号 · PAM/WS | 负责人 | 仓库 · 基线 SHA · 拟用分支 / 工作树 | 开始 / 最近更新时间 | 预登记 | 完成时用户能做什么 | 下一步或阻塞解除条件`

[Mesh 目标](https://github.com/gih10012/personal-assistant-mesh/blob/main/docs/GOAL.md) · [任务与依赖](https://github.com/gih10012/personal-assistant-mesh/blob/main/docs/TASKS.json) · [工作台计划](https://github.com/gih10012/personal-assistant-workspace/blob/main/PLAN.md)

[Dot 接手卡](https://github.com/gih10012/personal-assistant-mesh/blob/main/docs/SWARM.md) · [Mesh 历史分支核对](https://github.com/gih10012/personal-assistant-mesh/blob/main/docs/SWARM-BRANCHES-2026-12-19.md) · [Workspace 历史分支核对](https://github.com/gih10012/personal-assistant-workspace/blob/main/docs/BRANCHES-2026-12-19.md)
