# 在受信观察节点上生成救援发现记录

`python3 -m assistant_mesh.rescue_observe --config "$OBSERVER"` 只执行一次。
使用本地 owner 配置。每个文件限定一个观察者和一种连接类型，最多 16 个目标。
配置、NearLink 凭据和生成的记录均留在仓库外。使用当前账户拥有的 0700 目录、
0600 配置文件和绝对路径。标签和路径别名只写可展示的名称，不填敏感信息。

## 从已有近缘身份开始

假设观察者和目标已按[近缘连接说明](NEAR-LINK.md)绑定对方的证书。
以下为合成示例，`/private/observe-lan.json` 是观察者的私有文件。
请用原有授权对应的身份、局域网地址和实际端口填充。

```json
{
  "schema": 1,
  "mesh_id": "sample-mesh",
  "authority_id": "authority",
  "owner_binding": "owner",
  "observer_id": "phone",
  "transport": "lan",
  "ttl_seconds": 30,
  "targets": [
    {
      "path_id": "local",
      "label": "工作电脑",
      "device_type": "computer",
      "near": {
        "config": "/private/phone-near.json",
        "peer_id": "laptop",
        "address": "192.168.1.20",
        "port": 39471
      }
    }
  ]
}
```

1. 在受信观察者上运行命令。配置文件名后加 `.observations` 得到专用输出目录。
   由命令首次创建，不能预先创建或借用其他目录。当前快照为其中的 `current.json`。
2. 下例假定运行时与观察者共用这个本地私有目录。在原服务端私有配置中填入
   同一 `mesh_id`、`authority_id` 对应的 `node_id` 和相同的 `owner_binding`。
   `rescue_observers` 添加下列映射。跨机器传递观察记录须由原受信服务负责，
   本命令不传输快照或凭据。
3. 通过已授权的 operator 客户端使用下列发现参数。读到的 `device_id` 为
   钉住的 `peer_id`，观察者必须是近缘配置中的本端节点。直连入网时
   `join.peer_id` 须为该观察者，`join.route_ref` 须为已核验的 `path_id`。

```sh
OBSERVER=/private/observe-lan.json
python3 -m assistant_mesh.rescue_observe --config "$OBSERVER"
# 服务端私有配置中的对应字段
# "rescue_observers": {"phone": {"lan": "/private/observe-lan.json.observations/current.json"}}
# $INPUT 指向仓库外的 0600 参数文件，其内容如下
# {"action":"discover","arguments":{"observer_id":"phone","description":"局域网的工作电脑","transports":["lan"]}}
python3 -m assistant_mesh --config "$CLIENT" mesh-rescue --action discover --payload-file "$INPUT"
```

`near` 只向明确指定的本地数字地址发起一次双向 TLS ping。
`lan` 和 `wifi` 是宿主提供的连接线索，不证明流量实际经过哪张网卡。
成功只确认本次应答的节点身份。设备类型来自配置，可用
`computer`、`tablet`、`phone`、`server` 或 `unknown`。
操作系统和桌面状态仍为未知，权限和能力列表为空。继续按
[救援入网](RESCUE-ENROLLMENT.md)复核原挑战和邀请。
本命令不创建成员、授权、执行任务或提供拔线证据。

## Linux 本地线索

复制上例到单独的观察配置文件，更换 `transport` 和整个 `targets` 数组。

| 连接类型 | 单个目标示例 | 可得信息 |
|---|---|---|
| `usb` | `{"path_id":"cable","label":"工作电脑","usb":{"port":"2-3.1","vendor":"abcd","product":"9876"}}` | 只读取指定 Linux sysfs 端口的 idVendor 和 idProduct。两个四位十六进制过滤值可一并省略。不读取设备序列号。 |
| `wifi` 或 `lan` | `{"path_id":"radio","label":"本机无线接口","interface":"wlan0"}` | 复用[本机网络观察](NETWORK-INVENTORY.md)，仅保留明确指定、活动且介质匹配的 Wi-Fi 或以太网接口，类型为 interface。 |

两类线索只生成临时候选标识，不能用于认证。USB 的 `connected` 表示硬件可见。
本机接口活动仍无法证明连到了某台设备，其 `connected` 为 false。
网络接口不外传网卡名、地址或默认路由。发现多个目标时应由本人选择并另行核实。
Linux 观察命令不直接访问鸿蒙手机 USB，也不会扫描局域网或开启无线电。

## 刷新与失败

有效期默认 30 秒，可设 1 至 300 秒。每次刷新先清空原证据，再原子写入新结果。
刷新期间查询可能暂时无候选。目标缺席或过滤不匹配时不产生记录。
汇总仅显示观察数量、认证数量、不可用数量和未授予业务权限的标志。
出现读取或认证错误时命令非零退出，可查看 `unavailable` 判断是否为部分失败。
配置损坏、目录不属于本模块或写入失败时不得依赖旧文件，应检查原服务端绑定和有效期。
停用时从服务端撤下该观察来源，已发出的业务授权另按[成员管理](RESCUE-MEMBERS.md)撤销。

运行 `python3 -m unittest tests.test_rescue_observe` 复现合成 USB、模拟网络接口和
临时证书下的真实回环认证。真实 USB、局域网和设备权限仍需在原设备上验证。
