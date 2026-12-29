# 本机执行已安装的 SSH 动作

入口位于原 authority 的受信宿主。沿用同一个 SQLite 账本、成员代次、单动作授权和
原编号。没有新增 HTTP 执行接口，不向 Worker 提供命令、地址或认证参数。
宿主可使用已有的受信 SSH 适配器，也可启用下文的内置核验。两种方式都要求独立验证
当前 SSH 路径和动作。USB 可见、近缘 ping 和入网记录各自只证明原来的事实。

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

## 本机预检

```sh
python3 -m assistant_mesh.rescue_local --config "$SERVER" check --node-id sample-device --action space
```

`check` 使用原 authority 的只读快照。已有成员直接核对设备、代次、动作、验证期限、
当前路径及授权。新设备按安装方绑定的原挑战和观察者复用 [prepare](RESCUE-ENROLLMENT.md)
检查已有证据。预检不会刷新观察、连接设备、登记或授予权限。查看返回的 `needs`。

| 缺项 | 下一步 |
|---|---|
| `local_binding`、`original_device_binding` | 核对私有文件、节点、原设备和当前成员代次 |
| `observer`、`fresh_observation`、`device_authentication` | 在已授权的[观察者](RESCUE-OBSERVE.md)刷新原设备的认证观察 |
| `owner_challenge`、`original_challenge_binding`、`renew_verification` | 核对原挑战编号、设备、动作和期限，按原登记流程获取有效证据 |
| `explicit_invitation`、`owner_rejoin` | 分别按原入网流程明确邀请、由本人决定重新加入 |
| `trusted_adapter` | 使用原受信适配器核实路径，或准备下述内置核验的私有绑定 |
| `ssh_pin`、`approved_executable` | 检查下述专用 SSH 配置、主机公钥及已批准程序的绝对路径和摘要 |
| `verify`、`owner_grant` | 分别核实当前 SSH 路径、在原成员管理入口授予所需动作 |
| `peer_return` | 已停止主动探测，等待原设备通过已配置的受信路径返回 |

## 可选的内置路径核验

适用于已有 SSH、POSIX shell 和 `sha256sum` 的受信目标。安装方先从独立可信来源
取得目标主机公钥和批准程序的 SHA-256，再把上文 `space` 的值替换为下列结构。
示例中的说明文本要换成真实摘要。程序首项使用绝对路径，只允许英文字母、数字、
下划线、点、斜线、加号和减号，不允许上级目录。执行参数仍由安装方固定。

```json
{
  "verification_id": "original-check",
  "argv": ["/usr/bin/df", "-h"],
  "executable_sha256": "<64 位小写十六进制摘要>"
}
```

`ssh_config` 必须是专用配置。只允许一个小写别名。以下每项独占一行，`Port` 可省略。
主机公钥文件仅含一条原始 OpenSSH 记录，格式为 `sample-approved 密钥类型 公钥`，
用单个空格分隔，无通配符、注释或其他主机。主机公钥文件和身份文件沿用 0600 文件、
0700 父目录约束。Mesh 仅检查身份文件元数据，认证交给 OpenSSH。

```text
Host sample-approved
  HostName device.invalid
  Port 22
  User sample
  HostKeyAlias sample-approved
  UserKnownHostsFile /private/pinned-host
  GlobalKnownHostsFile none
  IdentityFile /private/device-identity
  IdentitiesOnly yes
  UpdateHostKeys no
```

```sh
python3 -m assistant_mesh.rescue_local --config "$SERVER" verify --node-id sample-device --action space
```

`verify` 仅在原成员活跃且原动作验证仍有效时尝试一次。它使用批处理、严格主机密钥
检查和单独的随机挑战。目标核对程序文件可读、可执行，返回挑战与程序摘要的组合摘要。
业务参数和预期答案不发给目标，探测不会调用业务程序。回执有效时，宿主再次检查配置、
成员版本、原代次和探测预约，再给该路径写入最长 30 秒的观察。挑战失败会撤下该次探测
对应的旧观察。身份文件、主机公钥文件或配置变更后须重新核验。

`verified` 仅说明当时的路径和程序核对成功。它不会授予权限，也无法保证两次连接之间
目标文件保持不变或实际执行必定成功。用 `check` 确认 `ready`，再按下文执行。
`not_due` 表示尚不可探测，`retry_at` 为原重试时间，值为空表示在等待原设备返回。
`check` 与 `verify` 的退出码 0 分别表示 `ready` 和 `verified`，其余状态为 1，
参数错误为 2。两个入口均不接受业务操作编号、自报身份、路径或观察结果。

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

`python3 -m unittest tests.test_rescue_local tests.test_rescue_ssh` 使用临时账本、
模拟 SSH 进程和本地合成文件，涵盖预检、挑战、权限分离、并发探测、撤销及回执。
测试不连接设备，不证明真实 SSH 别名或权限已可用。
