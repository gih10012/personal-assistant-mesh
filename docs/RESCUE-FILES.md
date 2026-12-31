# 按授权编号取回救援文件

在原 authority 所在的受信宿主执行 `python3 -m assistant_mesh.rescue_files`。
它复用原 SQLite 成员、代次、操作和在途记录。提供文件的设备只需已有的
SFTP 服务或轻量 Mesh 控制服务，无需 Worker、模型或远程命令权限。
调用者只能选已安装的文件编号，不能传入主机、文件路径、接收目录或命令。

## 准备一个文件

1. 本人先确认原设备和唯一文件，独立取得可信的字节数和 SHA-256。
   按[引导入网](RESCUE-ENROLLMENT.md)完成该设备的原挑战，能力取 `file.read`，
   动作取文件编号，例如 `notes`。再按[成员管理](RESCUE-MEMBERS.md)单独授权，
   设定有效期。Shell、设备查询或同一设备的其他文件授权均不能代替这项授权。
2. 受信宿主沿用[本机入口](RESCUE-LOCAL.md)的原服务配置和数据库。在仓库外
   安装私有配置。文件权限 0600，直属目录 0700，均归服务账户所有。
   预先创建专用的 0700 接收目录。一次只允许一个进程写入同一个接收目录。
3. 在原服务配置中增加下列字段。示例采用空文件摘要，替换成实际设备、原验证编号和
   可信清单。文件编号以英文字母或数字开头，只允许英文字母、数字、点、下划线
   和短横线，最长 96 个字符。单文件最多 24 MiB。每个文件安装一至八条路径，
   保留实际可用的路径即可。

```json
{
  "rescue_files": {
    "sample-node": {
      "notes": {
        "manifest": {
          "mesh_id": "sample-mesh",
          "authority_id": "sample-authority",
          "node_id": "sample-node",
          "device_id": "sample-device",
          "generation": 1,
          "verification_id": "sample-original-check",
          "file_id": "notes",
          "size": 0,
          "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        },
        "directory": "/private/inbox",
        "routes": {
          "installed-ssh": {
            "kind": "ssh",
            "sftp": {
              "ssh_config": "/private/ssh-config",
              "ssh_alias": "sample-approved",
              "path": "/export/notes.txt"
            }
          },
          "installed-lan": {
            "kind": "wifi",
            "control": "/private/file-client.json"
          }
        }
      }
    }
  }
}
```

### 使用已有 SSH/SFTP

沿用[SSH 专用配置和单主机公钥绑定](RESCUE-LOCAL.md)。此处只使用该配置、
主机身份和凭据绑定，无需启用 `rescue_shell`。安装方核实固定主机和原设备的对应关系。
在远端使用只读、仅可见获准文件的 SFTP 账户。文件路径必须是该账户可见的绝对
POSIX 路径，不含空段、上级或当前目录段、控制字符或符号链接。

接收端仅请求 OpenSSH 的 `sftp` 子系统。它核对 SFTP v3 文件类型、权限、
所属用户和组、大小、修改时间及已打开句柄。SFTP v3 没有原子禁止跟随符号链接的
打开方式，也不提供远端文件的完整内容证明。安装方须保护源文件和上级目录，
防止未受信人员在检查期间置换目标。最终交付仍需接收端验证完整摘要。

### 使用轻量 Mesh 服务

接收端的 `/private/file-client.json` 绑定控制地址、原发起者和目标。使用受信 HTTPS
或原有本机隧道。例中域名仅作说明。

```json
{
  "control_url": "https://mesh-node.invalid",
  "token_file": "/private/file-peer-token",
  "mesh_id": "sample-mesh",
  "node_id": "sample-authority",
  "target_node_id": "sample-node"
}
```

提供文件的节点配置 `node_id` 为 `sample-node`，并在其私有 `peers` 列表中绑定专用
对端。令牌只用于这一对端，不与其他角色复用。

```json
{
  "role": "agent_peer",
  "node": "sample-authority",
  "token_file": "/private/file-peer-token",
  "capabilities": ["file.read"],
  "rescue_file_exports": "/private/exports.json"
}
```

该节点的 `/private/exports.json` 按文件编号绑定普通文件的绝对路径、完整原清单和
过期时间。将示例中已失效的 `expires_at` 改成授权截止的 Unix 秒数。清单各字段与
接收端完全一致。源文件也须为仓库外的私有 0600 文件，拒绝符号链接和硬链接。

```json
{
  "notes": {
    "path": "/private/notes.txt",
    "expires_at": 0,
    "manifest": {
      "mesh_id": "sample-mesh",
      "authority_id": "sample-authority",
      "node_id": "sample-node",
      "device_id": "sample-device",
      "generation": 1,
      "verification_id": "sample-original-check",
      "file_id": "notes",
      "size": 0,
      "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    }
  }
}
```

`POST /v1/mesh/rescue-file` 只接受已绑定的对端。每次最多取 64 KiB。
服务端在读取前后核对本机发布清单，移除对应条目会拒绝后续读取。
原 authority 退网或撤权会阻止本入口继续取回，源服务自身的访问配置和系统凭据
由安装方独立管理。临时访问结束时也要关闭对应发布或系统授权。

## 取回、查进度和中断处理

`SERVER` 指向接收端原服务配置。首次取回前生成并保存一个 32 位小写十六进制
操作编号 `OP`。后续调用始终沿用原编号。

```sh
python3 -m assistant_mesh.rescue_files --config "$SERVER" fetch --node-id sample-node --operation-id "$OP" --file-id notes
python3 -m assistant_mesh.rescue_files --config "$SERVER" file-status --node-id sample-node --operation-id "$OP"
python3 -m assistant_mesh.rescue_files --config "$SERVER" resume --node-id sample-node --operation-id "$OP"
```

- `finished` 表示完整文件已校验并落在接收目录，文件名为操作编号加 `-notes`，
  权限 0600。交付拒绝覆盖已有文件。重复 `fetch` 返回原记录。
- `partial` 表示原编号有未完成的本地检查点。`resume` 核对原授权、设备代次、
  原清单、接收目录和已保存字节的摘要，再从已确认偏移量继续。可更换已核实的
  传输路径。掉线后先查进度，禁止换编号盲目重取。
  若断电发生在文件已交付而回执尚未提交的间隙，沿用相同配置和编号执行 `resume`。
  本机按原文件身份、长度与摘要核对后补记回执。此操作在退网后仍可结算已经交付的文件，
  不会重新连接、发布未交付的文件或恢复旧路径的证明。
- 需要验证替代链路时，见[定向取回与路径退出](RESCUE-PATHS.md)。
- 仅查进度的 `file-status` 不连接设备。不存在记录返回 `missing`，
  没有可用路径且尚未预留操作返回 `not_submitted`。
- 确定放弃未完成的取回时，可用 `cancel` 替代 `resume`，仅删除该编号的私有
  临时文件并结算原操作。保留原本机配置，退网后仍可执行本地清理。
  已交付的文件不受影响。

完成或已取消的退出码为 0，错误为 1，参数错误为 2，部分完成为 3，无记录为 4，
尚未提交为 5。出现错误先按原编号查询状态并核对原配置。文件正文与凭据不进入
命令行结果、进度摘要或任务回执。

在隔离环境中运行 `python3 -m unittest tests.test_rescue_file_rpc tests.test_rescue_files tests.test_rescue_sftp`。
测试使用临时账本、回环 HTTP 和模拟 SSH 入口。本机有 OpenSSH 的
`sftp-server` 时通过管道直接验证只读协议，不连接实际设备。
