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
