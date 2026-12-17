# HarmonyOS native Mesh node

当前集成状态（2026-11-01）：官方商业CLT26/API26/arm64构建已实际通过；
复用原Huawei调试证书与密钥，真实设备Profile已生效，签名工具已成功生成
同密钥HAP。独立验签被Click工具识别审核拒绝，未执行。手机尚未安装、
登记或发生后台回调，完整状态见[当前进度](../../docs/STATUS-2026-11-01.md)。
以下2026-10-15首片记录保留为历史，不覆盖后续构建、Asset凭据、出站任务
和维护模块的集成结果。

2026-10-15：原生 Stage/ArkTS/HAP 工程源码，**尚未通过 Harmony SDK 编译或
真机验证**。宿主没有全局 Hvigor、ohpm、hdc、Harmony SDK；首片之后仅在
私有临时目录核验官方构建工具/公开 OpenHarmony SDK，见
[隔离构建记录](BUILD-VALIDATION.md)。没有改装全局工具链、配对手机、
创建证书、签名、安装 HAP、使用真实凭据或生产网络。
这不是 WebView/手机遥控面板，也不是重新实现一套 Mesh。

## 现有源码

- UIAbility + ArkUI 原生界面；应用沙箱 Preferences 保存随机 node_id、
  原 enrollment、operation/nonce/request SHA、完整结果与 unknown。
  node_id 不取 IMEI、serial、MAC；卸载/清数据不被当成安全恢复途径。
- 同 `mesh-enrollment/1` / `mesh-enrollment-challenge/1` /
  `mesh-enrollment-result/1` / `mesh-adaptation-report/1`，复用原
  [入网合同](../../docs/ENVIRONMENT-ADAPTIVE-ENROLLMENT.md)与
  [bootstrap](../../docs/ENROLLMENT-BOOTSTRAP.md)。手机当前选 interactive，
  不是缺后台就伪装 persistent。
- 本人导入原 owner/enrollment/continuation；已有绑定变化拒绝，不清旧
  journal。HTTPS 加入入口只核原 `/v1/mesh/hello` peer/authority/协议，
  **路径可用≠登记或执行授权**。token 仅本次内存，不写 Preferences/日志。
  导入 repo pin 仅保留原合同绑定，不等于当前HAP的独立源码/二进制证明。
  认证请求要求设备 API23+，使用 maxRedirects=0 和64KiB响应上限，
  不跟随 redirect/自动换公网出口或关闭TLS校验。
- `challenge.bytes.repeat` 原生字节 recipe；`file.read.selected` 只读本人
  用系统 DocumentViewPicker 选择的一份文件，≤64KiB，完整读回/base64/
  SHA256，不截断。没有请求全盘、照片、联系人、定位、录音或系统权限。
  URI临时授权不落盘；选择文件与允许 Mesh 使用是两个明确步骤。
- 执行前持久化 attempted/原ID，完成后保存完整 provider-reported
  envelope。进程中断 cold-resume attempted→unknown；同ID只能读回，
  不重新读文件/执行、换nonce或换ID自动重试。旧unknown不挡无关新请求。
- ACTIVE/SUSPENDED、foreground/本地开关/文件临时grant动态能力状态；
  capability class/instance、source、scope、共享 app-runtime pool、故障域
  单独表达。后台撤销本片 Mesh 新调用开关，**不拦截手机任何原生功能**。
- 小艺/端A2A/GUI/外围蓝牙设备仅有独立适配研究边界，未注册extension，
  不凭发现耳机授予控制权。未内置模型，报告 harness.available=false。

首片手工导入/读回仍保留。本片另增[原 relay 薄客户端](RELAY.md)：
原 owner config → `/enrollment/node` 一次领取 → 本地 intent flush → 原能力
执行 → 完整原结果首次回传；未知 POST 后只查原状态/结果 hash，不重做或
重传。复用已实现的受限 authority relay 与原 nonce/continuation，不另造
Node Membership。**源码/协议可测不等于手机已入网**：正式路由、真实 task
validator、单 op token 与真机网络尚需 Root 独立接线验收。

## 验证与构建

```sh
# 在仓库根目录；仅同一TS逻辑实际执行，不是ArkTS类型检查或HAP编译
node --test apps/harmonyos/test/protocol.test.mjs apps/harmonyos/test/relay.test.mjs
python3 -m unittest tests.test_harmonyos_node tests.test_harmonyos_relay -q

# 只检查当前工具/项目配置，不安装、下载或签名；缺SDK时exit2
node apps/harmonyos/tools/build-preflight.mjs
```

本机 Node26.8.2：12项 Node protocol cases、4项 Python项目/协议检查均
通过；后者覆盖同一 TS 与 Python 原 schema/hash Unicode字节精确一致。
同原 Python enrollment 30项相关回归合跑34项通过，0跳过。Node组含原生
适配实际共享的exactByteView：在带前后哨兵的Buffer slab里只哈希UTF-8
byteOffset/byteLength范围。平台源码检查另核同应用互斥/intent-before-effect，
不是实际设备并发测试。这几组有包含关系，不相加冒充独立系统验收。
Node23+/22.18+才能
直接strip TS；较旧CI明确skip该运行层，绝不算ArkCompiler通过。

未配置隔离工具路径的宿主 build-preflight 仍实际 exit2：hvigor=false、
ohpm=false、hdc=false、sdk_configured=false；其 compile_attempted=false、
hap_compiled=false 表示该只读脚本从不执行编译，不是抹去之后的隔离
OpenHarmony HAP构建证据。所有 `.json5` 使用合法JSON子集方便schema
检查；schema测试本身不能证明SDK类型、资源打包或手机生命周期。

本工程 default product 配置 compile/target `26.0.0`，compatible
`5.0.0(12)`；网络认证适配另有API23 runtime guard。API26来自当前
官方 HarmonyOS7 开发资料；依据[官方工具版本表](https://developer.huawei.com/consumer/en/doc/harmonyos-releases/deveco-studio-new-features-2600)
同步 modelVersion=`26.0.0`，对应 release CLT26.0.0.821/Hvigor6.26.4。
**项目配置更正不等于真实 Harmony SDK 构建成功**。`signingConfigs`
为空，无本机路径/证书/设备ID入仓。

后续拥有匹配 SDK 的环境先导入 `apps/harmonyos` 到 DevEco Studio，按
实际 SDK/配套 Hvigor 版本核对 product/modelVersion。用该环境已提供
的 ohpm/hvigorw 完成依赖解析、CompileArkTS/资源检查、unsigned
assembleHap；保留完整编译日志与产物SHA。构建缺失不要自动下载不明
SDK或全局改 npm。签名/真机安装另由 Root 在本人明确设备授权后处理。
本片不提供假 `hvigorw`、SDK类型stub或“编译成功”空产物。

## 权限与真机验收

本片仅声明 `ohos.permission.INTERNET`；FilePicker调用必须在UIAbility，
需要系统能力且其URI授权是临时的。权限UI管理本片共享接口，而非
限制其他App/原生agent。Preferences不是加密凭据库，本片不把token
放进去；本机私有成果仍含文件内容，用户主动分享前不自动上传。

真机下一验收：原授权enrollment及scoped join→原peer身份→一个原nonce
字节挑战→独立oracle/原registration→原Leader获取完整结果，再由本人
选择一份非敏感文件并运行受限能力；切后台/锁屏/网络切换/强杀恢复
保留unknown与原continuation，同项目第二任务不重建身份。当前均未做。
不是靠无障碍、shell、系统小艺权限绕开手机安全机制。

详见 [官方接口核对与适配边界](RESEARCH.md)。


## 默认版与 Owner 产品

`default` 仅打包 `portableentry`，只声明 INTERNET。该基础版保留已授权
入网导入、路径验证和用户主动选择的只读共享，不包含聊天、输入法、后台常驻
或小艺控制。`ownerIme` 单独打包原有 `entry` 和 `phoneime`；原有权限和
同意流程不变。基础版是独立验证候选，不是现有已签名安装的升级或替代：
在独立测试环境验证，不要直接覆盖现有安装。
