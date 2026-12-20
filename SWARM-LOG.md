# AMITA 开发登记簿

**本人已明确恢复，原 Astra 接续协调。** 真实工作台接线优先；原设备操作继续等待新回执。
两仓共用本文件。时区为北京时间。只记录公开的开发进度，工作树填短名或分支名，私有路径、账号、业务内容和运行回执留在原节点。

## 先登记，再动手

- **建工作树前**，在最新版本查相同任务、范围和负责人。已有记录就接续；没有才加一行预登记，写明准备做什么、交付标准、仓库、基线和拟用分支。推送并回读确认后再建 worktree。
- **状态一变就更新同一行**。开工、交接、受阻、产生提交、推送、开 PR、合并、部署、验收或停止均立即写回。保留原编号和开始时间，更新最近时间、证据与下一步。没有变化不刷时间。
- **写入冲突时**读最新文件，仅合并自己那一行，禁止强推。子代理无写权限时由原 Astra 代登记并回读，再下发任务。结果不明先查原提交。文件所在分支只做协调，不合进产品主干。
- **合入不等于交付**。保留终态与证据，已结事项移入下方历史。无人运行但仍写着进行中时，先查原分支、PR 和执行状态，查不清标为待核对。

## 当前记录

| 编号和原任务 | 负责人 | 仓库 · 基线 · 分支 / 工作树 | 开始 / 最近更新 | 状态 | 结果或验收条件 | 下一步或恢复条件 |
|---|---|---|---|---|---|---|
| WS-INTEGRATE · PAM-008 | 原 Astra 协调，网内 Leader 负责产品 | Workspace · `8472a07` 后端 / `23076aa` 面板 · `astra/ws-integrate-authorized-host` 独立树；`23076aa` `astra/ws-integrate-host-reader` 独立树 | 12-20 12:34 / 12-20 15:56 | 本地后端已实现；前端宿主读接线进行中 | 私有 `b34273f`（接线与验收文档 `6b22df3`） 实现可选同源只读投影适配器；隔离验证授权字段读取、拒绝客户端项目/Bearer 和在途撤权，独立复核前端清空契约；未推送、未部署、未验收 | 核对可复用受信会话和项目授权后挂接；不公开私有历史，不自行扩大生产权限；前端接线仅与可信宿主生命周期及同源读取交互，验收拒绝旧代响应 |
| PAM-005 · 平板 | 设备接入负责人 | Mesh · 沿用原操作 · 无新树 | 原记录 / 12-19 22:22 | 等原回执 | 独立成员可见，手机身份不变 | 有新证据再核对，禁止重新提交 |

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
