# 本机执行已安装的 SSH 动作

入口位于原 authority 的受信宿主。沿用同一个 SQLite 账本、成员代次、单动作授权和
原编号。没有新增 HTTP 执行接口，不向 Worker 提供命令、地址或认证参数。
本机入口要求现有受信 SSH 适配器已验证目标，不能用 USB 可见、近缘 ping 或入网替代。

## 安装方的私有绑定

在原服务配置中增加下列字段，示例均为占位符。服务配置、现有数据库与 SSH 配置使用
仓库外的绝对路径，文件权限 0600，所在目录权限 0700，均归服务账户所有。
只支持普通单权威 Store，拒绝已激活的迁移写入账本。配置留在受信宿主，不传给入口。

```json
{
  "rescue_shell": {
    "sample-device": {
      "device_id": "sample-device",
      "generation": 1,
      "enabled": true,
      "ssh_alias": "sample-approved",
      "ssh_config": "/private/ssh-config",
      "commands": {
        "space": {"verification_id": "original-check", "argv": ["df", "-h"]}
      }
    }
  }
}
```

- 由安装方核对已有 SSH 别名、固定命令、目标主机密钥及其配置引用的所有文件。
  `verification_id` 是该设备登记 `shell` 能力下 `space` 动作的原挑战编号。
  业务授权需本人另行 `grant`，作用域和有效期按[成员管理](RESCUE-MEMBERS.md)核对。
- 已有受信适配器通过 `assistant_mesh.rescue_local.shell_binding(server_config, node_id, action)`
  取得本机绑定。返回内容只供宿主使用。把其中的 `node_id`、`generation`、`path_id`
  作为[路径管理](RESCUE-PATHS.md)的参数，传输类型为 `ssh`。适配器先 `discover`，
  在独立认证原设备并核实该动作可用后，才可对同一绑定调用 `observe`，传入实际核对的
  `authenticated_node`、`capabilities=['shell']` 和短有效期。中断时调用 `failed`。
  本入口不会代签观察结果、自动发起探测或换用设备查询通道。
- 变更设备、代次、原验证编号、命令、别名或 SSH 配置内容会换用独立的路径标识，
  原观察不能沿用。禁止与 `rescue_routes` 共用该路径。外部引用变更由原适配器负责
  使旧观察失效。配置文件的所有者和同一账户下的宿主代码属于可信边界。

## 执行与中断恢复

为**新动作**保留一个 32 位小写十六进制操作编号。下例中 `SERVER` 指向原服务端
私有配置，`OP` 为已保存的编号。两个命令必须使用相同的值。

```sh
python3 -m assistant_mesh.rescue_local --config "$SERVER" run --node-id sample-device --operation-id "$OP" --action space
python3 -m assistant_mesh.rescue_local --config "$SERVER" status --node-id sample-device --operation-id "$OP"
```

`run` 在同一写事务核对授权和路径并预留原编号。只使用固定参数、批处理模式和严格
主机密钥检查。丢回执、超时、进程被信号终止或 SSH 返回 255 均保留 `unknown`。
只用 `status` 读取原记录，不得换编号重发。它不需要 SSH 配置，停用动作或主动退网后
也可查。查不到记录不能证明远端从未执行。完整输出只存放在本地原操作账本，
命令行与 operator 的 `operation` 只给出状态、退出码及是否截断等信息。

命令退出码 0 表示执行成功或成功读取终态，1 表示未获准、配置错误、读取失败或动作
返回非零，2 表示参数错误，3 表示结果未知，4 表示没有本地记录。先核对原编号和
`overview` 中的成员、动作、链路与在途状态，再由受信宿主决定如何核实真实结果。

`python3 -m unittest tests.test_rescue_local` 使用模拟 SSH 和临时账本。
测试不连接设备，不证明真实 SSH 别名或权限已可用。
