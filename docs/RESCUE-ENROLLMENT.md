# PAM-005 救援设备发现和登记

[便携入网](PORTABLE-ENROLLMENT.md)的本地 Python 接口。入口 Agent 先确定
观察节点和允许的范围，例如手机已获准观察的 USB 设备。每个会话单独创建
`RescueEnrollment`。控制面安装回调并提供原 `EnrollmentJournal`，不能让
聊天内容、设备报文或 HTTP 参数配置适配器、授权者、校验结果或凭据。

## 接入已有服务

以下示例使用受信宿主注入的成员管理器 `members`、观察函数 `read_usb`
和已核验的原 `journal`。只读取指定观察者已获准使用的记录，不扫描地址，
不安装目标 Worker，也不要求目标运行模型。

```python
from assistant_mesh.rescue_enrollment import RescueEnrollment

rescue = RescueEnrollment(
    members=members.identities, observers={('phone', 'usb'): read_usb},
    authorize=members.authorize, can_refresh=members.authorize,
    registrar=members.register, clock=members.store.clock,
)
view = rescue.discover('我手机 USB 连着的电脑', 'phone', ['usb'])
```

观察函数返回列表，每个元素按以下格式提供脱敏信息。时间为本地控制面核实的
Unix 秒。示例标识和时间仅用于隔离测试。

```python
dict(device_id='device', path_id='usb-1', label='工作电脑', device_type='computer',
     system='Linux', has_desktop=False, observed_at=1000, expires_at=1060,
     connected=True, authenticated=True, permissions=['shell'], capabilities=['device.query'])
```

- `device_id` 和 `path_id` 是受信适配器核实的稳定标识。每个观察者内同一
  连接类型的路径标识必须唯一。已认证表示确认了该路径的设备身份。
  硬件可见但未认证时使用临时候选标识，`authenticated=False`。
- 系统未安装或未知时填 `not_installed` 或 `unknown`。桌面未知时填
  `has_desktop=None`，明确没有桌面时 Computer Use 为 `not_applicable`。
  权限和候选能力分列，均不产生执行授权。不要在字段中放地址、凭据或私有正文。
- `discover` 先查原身份，再用设备名称、类型和常见连接词在安装范围内筛选。
  返回的 `member` 表示目录已有身份，仍需查原成员状态。通常直接复用。
  `select` 需要本人选定目标，不能默认取第一项。`unavailable` 列出不可用的
  观察来源。未知系统、过期观察或仅发现设备均不足以证明某项能力可执行。

## 按原操作号登记

本人或负责的获授权 Agent 明确决定后，成员管理器为原设备、节点、用途、
操作号和单项能力建立邀请。可信控制面沿[原入网工具](ENROLLMENT-BOOTSTRAP.md)
完成独立全字节校验。直连要求观察者与 `join.peer_id` 一致，路径与
`join.route_ref` 一致，节点与设备的原绑定一致。代理还要核对
`source_device`、`proxy_binding` 和未到期的真实连接挑战。

```python
status = rescue.enroll(chosen_candidate_id, original_operation_id, purpose, journal)
if status['registration_state'] in ('attempted', 'unknown'):
    status = journal.reconcile_registration(original_operation_id, members.registration_receipt)
```

登记前重新检查候选和原身份。已有绑定默认拒绝再次登记，只有原身份的新邀请
通过 `can_refresh` 才接受补充验证。登记回调须在成员写入事务中重核当前授权。
登记仅保留本次验证范围，不授予业务能力、网络出口或生产写入权。回执读取失败时
保留原操作和未知结果。独立样例及夹具见 [隔离测试](../tests/test_rescue_enrollment.py)。

## 从 CLI 和受限 Agent 进入

在[成员管理](RESCUE-MEMBERS.md)的私有服务配置里安装观察来源和原挑战清单。
以下名称均为示例，文件在仓库外，归本机服务所有且权限 0600。

```json
{
  "rescue_observers": {"phone": {"usb": "/private/observed.json"}},
  "rescue_enrollments": {
    "check-1": {"node_id": "peer", "device_id": "device", "bootstrap": "/private/owner.json"}
  }
}
```

观察文件由已有受信设备服务写入，字段为 `mesh_id`、`authority_id`、
`owner_binding`、`observer_id`、`transport`、`observations`。前五项必须匹配
私有配置，最后一项是上文的观察列表。此入口不会扫描 USB，也不会运行清单里的程序。
bootstrap 指向原有 owner 类型的[入网清单](ENROLLMENT-BOOTSTRAP.md)，本地原挑战应已核验。

使用 `python3 -m assistant_mesh --config "$CLIENT" mesh-rescue --action discover --payload-file "$INPUT"`。
私有参数文件可用以下格式。

```json
{"action":"discover","arguments":{"observer_id":"phone","description":"我手机 USB 连着的电脑","transports":["usb"]}}
```

1. 已有身份用 `inspect` 核对。候选不唯一时由本人选定。观察来源不可用或过期时先更新原观察。
2. 明确决定后用 `invite` 绑定选中设备、用途、挑战和能力。邀请本身不会登记身份。
3. 将上例 action 改成 `enroll`，arguments 增加 `node_id`、`operation_id` 和
   原候选 `candidate_id`，同时修改命令的 action。服务重新读当前观察和原挑战。
   `attempted` 或 `unknown` 只用 `registration` 加原节点和操作编号核对，不重试登记。
4. 执行仍须本人单独授予具体动作和时限，见[受管操作](RESCUE-OPERATIONS.md)。
   受限 Worker 还须在有效任务中具备 `rescue.manage`，目标和观察者分别列于
   该 Worker 的 `rescue_nodes` 和 `rescue_observers` 名单，发现时也须填 `node_id`。
   只能读取对应设备。入口不接受自报权限或凭据。

可用 `python3 -m unittest tests.test_rescue_runtime` 在临时目录与回环服务重现上述流程。

## 从一句描述到一次明确的入网决定

已有私有观察和已核验的 owner 挑战时，使用 `mesh-rescue` 的三个动作。
原来的 `discover`、`invite`、`enroll` 和 `registration` 仍可单独使用。

1. 用 `--action prepare` 和私有参数文件只读查看候选。只给出已登记的节点或设备 ID
   作为 `description` 时，先查原成员，即使没有观察者也可核对。本人只有一个观察来源时，
   文件可只含 `{"description":"我手机 USB 连着的电脑"}`。若有多个观察者，
   根据 `observers` 选定 `observer_id`。Worker 另填已授权的 `node_id`。
   返回 `select` 时不得默认选择第一项，身份不明需本人明确选定 `candidate_id`。
   一台设备有多条路径或多项挑战时，按 `needs` 指定路径候选或原 `operation_id`。
2. 已登记设备返回 `member` 及 `overview`，复用原成员。未登记设备须有新鲜的
   认证观察、同一路径和已完成的原挑战。缺项见 `needs`。只有 `ready` 才会提供
   `invitation` 与 `join_arguments`。核对实际节点、能力、动作和到期时间。
3. 本人或原任务授权 Agent 明确决定入网后，把 `join_arguments` 对象复制到新的
   私有参数文件，增加唯一的 `request_id` 和 `purpose`，使用 `--action join`。
   服务重新核对候选、原挑战、任期和版本，先发邀请再按原操作登记。
   `offer_id` 只用于检测变化，不提供权限。候选或证据变化时需重新准备。
4. 应答不明先用 `registration` 按 `node_id` 和原 `operation_id` 查证。
   重传完全相同的 join 也只查原登记，不会重新邀请或执行。
   若邀请已写入但登记从未开始，核对原 `receipt` 后可使用原 `enroll` 步骤。
5. 用 `--action overview` 和 `{"node_id":"peer"}` 查看当下的成员状态、链路、
   已核验能力、单独授予的动作、在途记录与缺项。此查询不触发探测。
   登记成功后仍需本人 `grant`。退出后历史登记回执仍然可查，当前状态以
   overview 为准。重新入网需由本人沿原身份明确邀请。
   对[本机固定 SSH 动作](RESCUE-LOCAL.md)，`local_binding` 表示当前服务配置无法
   匹配该设备的原验证，`verified_path` 表示缺少当前动作已核实的路径。调整服务配置后
   需按原方式重新载入。
