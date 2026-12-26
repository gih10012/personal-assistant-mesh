# 管理救援成员

在节点受信服务的私有配置中显式启用 `rescue`，其字段为原有 `mesh_id` 和
`owner_binding`，`node_id` 为本地 authority。仅首次启用时绑定身份。现有节点不必
开启此功能。成员、权限和操作索引存入原 SQLite Store 的本地 meta 区域，不改
业务副本表清单，不导出系统凭据。状态仅由该节点裁定。

使用已有 operator 客户端。写入参数文件放在仓库外，权限 0600。调用示例：

```sh
python3 -m assistant_mesh --config "$CLIENT" mesh-rescue --action list
python3 -m assistant_mesh --config "$CLIENT" mesh-rescue --action invite --payload-file "$INVITE"
```

本地工具和 Agent 走同一个 POST /v1/mesh/rescue，参数文件也是该请求正文。
下例使用合成身份和示例过期秒数，按实际授权填写。过期时间由本地 authority 复核。

```json
{
  "action": "invite",
  "arguments": {
    "request_id": "invite-sample", "version": 0, "node_id": "sample-device",
    "device_id": "sample-device", "operation_id": "sample-enrollment-challenge",
    "purpose": "读取磁盘用量", "capability_id": "device.query", "action": "disk",
    "expires_at": 1800000000
  }
}
```

1. `list` 查看成员，`inspect` 的参数为 node_id。已登记设备复用原 ID。新设备版本为 0，
   后续采用刚查到的 version。每次变更带 node_id、version 和稳定的 request_id。
   回执不明时用 `receipt` 和原 node_id、request_id 只读查证。重用同请求得到原决定，
   当下状态以 inspect 为准。
2. `invite` 明确绑定用途、设备及原挑战 operation_id。授权观察者必须独立识别设备。
   入网挑战在可信端完成，注册回调 `RescueMembers.register(publication, decision)`
   只接收经核实的 EnrollmentJournal 出版记录和本次决定；网络 API 不接受自报证明。
   回执丢失使用 `journal.reconcile_registration(operation_id, members.registration_receipt)`。
3. 受信登记后成员为 active。执行前由 operator 单独 `grant`，除通用变更字段外
   填 capability_id、action、expires_at，须与验证动作匹配且不超过验证有效期。
   成员无闲置过期时间，证据过期或原系统权限缺失时对应能力不可用。
   再验证使用新授权、新挑战与原身份。转正 `promote` 保留历史、能力和身份，
   Worker、入口、自维护或业务出口仍需按设备实况另行配置。
4. `pause` 暂停接单，`drain` 不再接单并等在途回执，排空转为 paused。
   `resume` 恢复接单时仍检查当前授权。明确 `leave` 或 `revoke` 后停止受管接单和重连，
   代次前移、临时授权清空；仅 operator 能再次邀请同一设备。
   未知效果仍列为在途，原始回执可以结算。系统自身账号与原生工具不由该 API 管理。

配置了 `rescue.manage` 能力且 `rescue_nodes` 明确列出该目标的 worker，可在原有效任务
任期内进行限定的 invite、inspect、pause、drain、leave、receipt。使用 CLI 的
`--task-id` 和 `--epoch`，或由调用方将 task_id 和 epoch 放在 action 同级。多候选
必须由本人选定。worker 不能自授执行权限或转正。其他角色无管理权限。
