# Mesh 远端分支归并清单 · 2026-12-19

本表记录 2026-12-19 21:01（北京时间）、[PR #11](https://github.com/gih10012/personal-assistant-mesh/pull/11) 提交前的远端快照。后续 #11 已合入 `9d62f63`。实时进度见[共用开发登记簿](https://github.com/gih10012/personal-assistant-mesh/blob/coordination/amita/SWARM-LOG.md)。

GitHub 远端共 65 个分支头。除主干、集成候选和旧研究分支外，62 个以 `astra/` 开头，按 1217、1218、1219 分别为 51、9、2 个。未见 `dot/*`。分支名不能证明具体执行者。下表省略 `astra/`，SHA 取前八位。处置均为文档建议，保留原分支。

**46 个分支头已进入主干历史，5 个由其他提交覆盖，剩余 11 个归为 7 项独立工作。** 9 个已合并 PR 中，#2 一次纳入 32 个分支头，包含 13 个 `1217-ci-*`。CI 修复、集成节点和状态提示有代码成果，分支数量不能用来计算交付次数。这里只确认源代码和 PR 状态，未核验部署或运行效果。

两条 `ci-paired-py38` 修复分别修改同一测试文件的第 226 和 357 行附近，属于同一兼容性问题的分次修正。建议合记一次。#3、#4、#5、#8、#9 都涉及状态表达，各自有差异，但其中的提示或排序变化不能计作新路由已可用。

## 优先处理

| 分支 | SHA | 分类与决定 |
|---|---|---|
| `main` | `77394bbd` | 已合 #2–#10，无开放 PR。以此为本次快照基线。 |
| `merge/amita-main-20261219` | `f92cbd85` | 快照时领先 77 个提交，净改 231 个文件。后续修复在 `e8d061da`，已随 #11 合入，停止重复集成。 |
| `1219-shared-preference-item-projection` | `c36db3c5` | P1 · 父提交为 `f92cbd85`。仅新增一项离线偏好版本、分叉和撤销判断。保留供偏好同步工作引用，跨节点同步仍待验收。 |
| `1219-schedule-readback-tail` | `b7a248d5` | P1 · 同一父提交，仅新增 13 行模拟读回失败后恢复的测试。随调度工作归并，不能证明真机恢复。 |
| `research/free-quorum-portability-20261101` | `9ed4aa82` | 旧研究 · 保留为独立来源，6 个历史提交不纳入本轮。 |

两个 1219 分支各自相对主干多出的 78 个提交中，前 77 个相同。后续只比较各自相对父提交的增量，避免把集成候选重复算两次。

## 其余待取舍工作

| 分支 | SHA | 分类与决定 |
|---|---|---|
| `1217-xiaoyi-api26-verified` | `5abbb709` | P1 · 小艺实验唯一候选。保留 API 26 暂存布局，未进两个产品。分支 README 仍称没有 writer，后文及源码已有 writer，归档时注明。无实机验收结论。 |
| `1217-harmony-xiaoyi-generation-guard` | `bb64dd6c` | 前序 · 已是小艺候选祖先，保留过期保护记录。 |
| `1217-harmony-xiaoyi-staged-journal` | `0ec76b63` | 前序 · 已是小艺候选祖先，保留写入时机记录。 |
| `1217-harmony-xiaoyi-readonly-seam` | `20c95ac9` | 前序 · 已是小艺候选祖先，保留只读接口记录。 |
| `1217-harmony-xiaoyi-private-summary` | `656375df` | 前序 · 两个投影与测试文件和小艺候选逐字一致，无需单独合入。 |
| `1217-chat-origin-followup` | `f175913d` | P2 · 独立的原请求后续读取提示。与 Chat 状态说明一起评估，不能证明结果获得发布批准。 |
| `1217-claw-delivery-evidence-view` | `f5ff84e3` | P2 · 独立的 CLI 传输回执说明。保留给原请求核对流程，不能证明送达。 |
| `1217-federation-operator-reason-summary` | `a8ee7443` | P2 · 独立的联邦能力当前页原因计数。仅在运维需要时纳入 CLI。 |
| `1217-pi-catalog-operator` | `80b0a068` | P2 · 独立的离线 Pi 目录 CLI。与已合入的运行时目录说明有区别，按使用需求保留。 |

## 其他提交已覆盖，停止重复集成

| 分支 | SHA | 等价依据与决定 |
|---|---|---|
| `1217-harmony-hap-permission-gate` | `13524645` | #7 包含后继分支的模块权限校验，保留原默认值并允许明确指定模块名。 |
| `1218-harmony-default-app-pack-gate` | `af5949b3` | #7 的四个校验与测试文件均与该头一致，#8 后续补充 PAC 兼容。 |
| `1217-model-live-route-notice` | `6185530f` | #8 中 `5145e521` 的稳定 patch-id 与此提交相同，两个改动文件也一致。 |
| `1217-native-prefix-witness` | `07ec7195` | 后继 CLI 分支已包含该提交，比较函数随 #10 进入主干。 |
| `1217-native-prefix-evidence-cli` | `4087d049` | #10 及当前主干的实现、文档和测试三个文件均与该头一致。 |

## 已进入主干历史

按主干首次包含该分支头的 PR 分组。各组只登记一次合并结果。标为“随同”的分支已随 PR 进入主干，不另行合并。

| PR | 合并提交 | 首次纳入分支头数 | 主要内容 |
|---|---|---:|---|
| [#2](https://github.com/gih10012/personal-assistant-mesh/pull/2) | `5848a639` | 32 | 鸿蒙产品拆分、CI 与多项只读状态检查 |
| [#3](https://github.com/gih10012/personal-assistant-mesh/pull/3) | `3afd845a` | 3 | 鸿蒙聊天回执与 Pi 目录状态 |
| [#4](https://github.com/gih10012/personal-assistant-mesh/pull/4) | `20d91bf0` | 1 | 配额证据缺失或过期提示 |
| [#5](https://github.com/gih10012/personal-assistant-mesh/pull/5) | `9cdf1164` | 3 | 目录协议与 Chat 发现失败说明 |
| [#6](https://github.com/gih10012/personal-assistant-mesh/pull/6) | `6ff46275` | 1 | Pi 目录整数精度 |
| [#7](https://github.com/gih10012/personal-assistant-mesh/pull/7) | `d546c1bd` | 1 | 默认 App Pack 离线校验 |
| [#8](https://github.com/gih10012/personal-assistant-mesh/pull/8) | `32528e89` | 3 | 空 PAC 兼容与路由状态说明 |
| [#9](https://github.com/gih10012/personal-assistant-mesh/pull/9) | `e416bd11` | 1 | 建议摘要排序 |
| [#10](https://github.com/gih10012/personal-assistant-mesh/pull/10) | `77394bbd` | 1 | 原生历史前缀元数据比较 |

| 分支 | SHA | 归档依据 |
|---|---|---|
| `1217-harmony-product-separation-public` | `45f741ce` | #2 PR 来源 |
| `1217-chat-discovery-encoding` | `d57eca63` | #2 随同 |
| `1217-ci-event-feed-public-pin` | `26c9cb46` | #2 随同 |
| `1217-ci-frozen-cloud-closure` | `98e2cc78` | #2 随同 |
| `1217-ci-frozen-receiver-inputs` | `5a238918` | #2 随同 |
| `1217-ci-legacy-peer-socket-race` | `b4778fa0` | #2 随同 |
| `1217-ci-mcp-contract` | `aedf8bba` | #2 随同 |
| `1217-ci-native-builder-contract` | `4b4e7688` | #2 随同 |
| `1217-ci-native-overlay-inputs` | `6bd60874` | #2 随同 |
| `1217-ci-package-allowlist` | `10743ea2` | #2 随同 |
| `1217-ci-paired-py38` | `b76c65a4` | #2 随同 |
| `1217-ci-paired-py38-whole-file` | `04e42eef` | #2 随同 |
| `1217-ci-python38-runner` | `be55c97b` | #2 随同 |
| `1217-ci-renewal-test-evidence` | `3c4ae696` | #2 随同 |
| `1217-ci-retain-inherited-effects` | `23459089` | #2 随同 |
| `1217-claw-checkpoint-preflight` | `3d2c5d9c` | #2 随同 |
| `1217-cloud-node-evidence` | `fee41695` | #2 随同 |
| `1217-entrance-optional-contract` | `99fef3cf` | #2 随同 |
| `1217-existing-capability-install-integrity` | `8a2ed721` | #2 随同 |
| `1217-integration-candidate` | `2490cbdf` | #2 随同 |
| `1217-ledger-witness-view` | `c70bedbe` | #2 随同 |
| `1217-mesh-release-fixture-boundaries` | `bb8d95aa` | #2 随同 |
| `1217-mesh-release-readiness` | `dbe93380` | #2 随同 |
| `1217-native-goal-fixture-isolation` | `533886c1` | #2 随同 |
| `1217-native-goal-observer-fixture` | `3134b2ae` | #2 随同 |
| `1217-native-overlay-quiescence-fixture` | `f73fa262` | #2 随同 |
| `1217-native-release-preflight` | `d77366d7` | #2 随同 |
| `1217-pi-catalog-evidence` | `c620261d` | #2 随同 |
| `1217-private-feed-optional-ci` | `9f9b248d` | #2 随同 |
| `1217-shared-pool-evidence` | `e6773dbd` | #2 随同 |
| `1217-swarm-workflow` | `deed4dc2` | #2 随同 |
| `1217-test-trusted-python-runtime` | `c352d46b` | #2 随同 |
| `1217-chat-pi-status-integration` | `8a3dbdea` | #3 PR 来源 |
| `1217-harmony-chat-receipt-status` | `d5c21496` | #3 随同 |
| `1217-model-pi-catalog-availability` | `6b1d4cd4` | #3 随同 |
| `1217-model-quota-reason` | `48047d8a` | #4 PR 来源 |
| `1218-catalog-discovery-integration` | `198c885d` | #5 PR 来源 |
| `1217-chat-discovery-failure-guidance` | `be175f90` | #5 随同 |
| `1217-model-catalog-protocol-token` | `5cf4963a` | #5 随同 |
| `1218-pi-catalog-safe-integers` | `c506466c` | #6 PR 来源 |
| `1218-harmony-pack-gate-main-candidate` | `8dbcf97b` | #7 PR 来源 |
| `1218-pack-route-integration` | `f987bf28` | #8 PR 来源 |
| `1218-harmony-default-pack-pac` | `6abb453c` | #8 随同 |
| `1218-route-evidence-current` | `5145e521` | #8 随同 |
| `1218-offline-advice-summary-rank` | `6b875052` | #9 PR 来源 |
| `1218-native-prefix-metadata-current` | `a8659b89` | #10 PR 来源 |
