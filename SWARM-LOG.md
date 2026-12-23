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
| WS-INTEGRATE · PAM-008 | Astra 检查点接续者（原会话不可达），网内 Leader 负责产品 | Workspace · `8472a07` 后端 / `23076aa` 面板 · 两条独立树 | 12-20 12:34 / 12-23 20:52 | 原前端已推送；接续核对；真实宿主待接 | `b34273f` 后端适配与 `6b22df3` 接线文档，前端 `9d038ed` 固定同源读取及 401/403 清空；各自定向验证通过；前端 `astra/ws-integrate-host-reader` 已回读 `9d038ed`，私有后端未外传。尚未部署，未完成真实授权验收 12-23 远端主干 `23076aa`、分支 `9d038ed` 回读相符，两仓无开放 PR；Mesh 发现未确认，本机离线，未抢占集成权。 | 核对专用受信宿主及单项目只读授权后，同源联合验证；不公开私有历史、不自行创建或扩大线上访问 |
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
