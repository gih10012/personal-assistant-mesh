# AMITA 同一 Wi‑Fi 直连

两台已登记的 AMITA 节点可以在同一 Wi‑Fi 或以太网互相探活、发送最多
16 KiB 的二进制数据，并返回经过身份验证的处理回执。监听器由操作者前台
启动，直接连接对方的数字 IP。通过 `Ctrl+C` 或 `SIGTERM` 停止监听。

两台设备需要能互相访问。如果 Wi‑Fi 启用了客户端隔离，需要使用设备之间
可以互通的网络。默认端口为 TCP 39471，可用 `--port` 指定其他端口。
绑定和目标地址限回环、RFC 1918、IPv4 链路本地、IPv6 ULA 和 IPv6
链路本地地址。IPv6 链路本地地址需要本机接口后缀，例如
`fe80::abcd%wlan0`。监听与发送之间使用相同的端口。

## 配置双向身份验证

双方使用同一个原有 AMITA `mesh_id` 和各自原有 `node_id`。由所有者为
此链路签发独立证书，把每张端点证书的 SHA-256 指纹通过已信任的渠道登记到
对端配置。连接时双方都要求证书有私有 CA 的有效信任链，同时要求证书指纹
与登记的原始节点 ID 一一对应。换证后更新相应指纹并重启监听器。

在所有者的私有签发目录中创建 CA。私钥始终保存于签发机器。

```sh
umask 077
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
  -keyout near-ca.key -out near-ca.pem -days 365 -sha256 -subj '/CN=AMITA Near Link CA' \
  -addext 'basicConstraints=critical,CA:TRUE,pathlen:0' \
  -addext 'keyUsage=critical,keyCertSign,cRLSign'
```

每个端点在自己的私有目录中生成私钥和 CSR。将 `node.csr` 交给所有者签发，
把下面的证书主题替换为可识别的端点名称。

```sh
umask 077
openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
  -keyout node.key -out node.csr -subj '/CN=AMITA Near Link Node'
```

所有者逐份签发 CSR，并把对应的 `node.pem` 和 `near-ca.pem` 交给该端点。
签发前可给各 CSR 和证书文件加上节点名称，便于核对。

```sh
cat > near-leaf.ext <<'EOF'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature
extendedKeyUsage=serverAuth,clientAuth
EOF
openssl x509 -req -in node.csr -CA near-ca.pem -CAkey near-ca.key -CAcreateserial \
  -out node.pem -days 90 -sha256 -extfile near-leaf.ext
openssl x509 -in node.pem -noout -fingerprint -sha256
```

指纹填为去掉分隔冒号后的 64 位小写十六进制。每台机器把下列 JSON 保存为
`near.json`，并将它和本机 `node.key` 的权限设为 `0600`。路径可以相对
配置文件。下面以原始节点 `laptop` 为例，在 `phone` 节点配置中填写
自己的 `node_id` 和 `laptop` 证书的指纹。私钥保存在各自端点。

```json
{
  "mesh_id": "your-existing-mesh-id",
  "node_id": "laptop",
  "certificate": "node.pem",
  "private_key": "node.key",
  "ca_certificate": "near-ca.pem",
  "peers": {
    "phone": "replace-with-phone-certificate-sha256"
  }
}
```

监听器默认要求协商 `amita-near/1` ALPN。对无法协商自定义 ALPN 的客户端，
可以在接收端 `near.json` 显式增加 `"allow_no_alpn": true`。监听器仍
提供 `amita-near/1`，并接受没有协商 ALPN 的连接。双方仍需完成 TLS 1.3
双向认证，在发送或读取应用帧前核对对端证书指纹，并在首帧核对
`amita-near/1` 和节点身份。Python 客户端始终要求协商 `amita-near/1`。
如果客户端会校验目标 IP，把监听地址加入服务端证书的 IP SAN，例如在上面的
签发扩展文件中添加 `subjectAltName=IP:192.168.1.20`。

## 探活和发送

在接收端绑定实际的本机地址。加 `--receive-once` 后，首个有效数据包以
`0600` 权限原子写入指定的新文件。文件已存在时会保留原文件。只需要探活
时可以省略 `--receive-once`。

```sh
python3 -m assistant_mesh.near_link --config /path/to/near.json \
  serve --bind 192.168.1.20 --receive-once /path/to/received.bin
```

在另一台已登记的机器上执行以下命令。将 IP 和 `--peer` 替换为接收端的
地址和原始节点 ID。

```sh
python3 -m assistant_mesh.near_link --config /path/to/near.json \
  ping --address 192.168.1.20 --peer laptop
python3 -m assistant_mesh.near_link --config /path/to/near.json \
  send --address 192.168.1.20 --peer laptop --file /path/to/payload.bin
```

成功探活返回 `pong`，接收端接受数据后返回 `handled`。接收端没有配置
处理器或目标文件已存在时返回 `unhandled`，CLI 退出码为 2。连接中断时以
退出码 1 报告失败，此时远端是否已经处理可能未知。可以用 `--request-id`
预先指定 32 位小写十六进制 ID，便于按原 ID 核对。发送端不会自动重发。

Python 接收方也可调用 `serve(identity, address, consume=callback)`。
`identity` 由 `NearIdentity.load(path)` 加载。异步回调收到带
`mesh_id`、`source_node_id`、`request_id` 和二进制 `payload` 的
`ReceivedData`，接受后返回 `True`。回调可以并发执行，需要响应协程取消。
如果消费者需要持久记录或幂等处理，可用来源节点 ID 和请求 ID 关联本地记录。

## 设备查询

在接收端原有的节点 API 为每个获授权来源配置 `device.query`。凭据绑定
`agent_peer` 或 `worker`，`node` 等于已钉住证书的原来源节点 ID。把
下列映射放在本机的私有 `device-query-sources.json`，权限为 `0600`。
对应客户端配置通过数字 loopback 或本地 Unix socket 调用原节点 API，
使用与来源节点绑定的本地受限凭据。

```json
{"phone": "/absolute/private/phone-to-local-query.json"}
```

```sh
python3 -m assistant_mesh.near_link --config /absolute/private/near.json \
  serve --bind 192.168.1.20 --device-query-peers /absolute/private/device-query-sources.json
```

在调用方 Worker 的私有配置中，使用下列结构登记同一目标的已有控制链路和
近缘链路。`control` 和近缘监听器必须通向同一个节点 API 及原账本。

```json
{
  "device_query_peers": {
    "laptop": {
      "control": "/absolute/private/laptop-control-client.json",
      "near": {"config": "/absolute/private/near.json", "address": "192.168.1.20"}
    }
  }
}
```

Agent 可先对登记地址运行上面的 `ping` 验证对端，再用
`mesh(action="device_query", arguments={peer, query, link, operation_id})`
读取 `disk` 或 `battery`。每次采样前确定一个 32 位小写十六进制
`operation_id`，例如用 `uuid.uuid4().hex` 生成。近缘已验证且该查询适合
走近缘时指定 `link="near"`，也可指定原 `link="control"`。省略 `link`
时使用已配置的 `control`，只有 `near` 时使用 `near`。结果带有所用链路、
选择原因和设备采样时间。

连接中断或回执未知时，保留原 `peer`、`query` 和 `operation_id`，在
任一已验证链路上加 `status_only=true` 读取账本。两条链路返回同一条采样
记录。查回执时，`missing` 表示当时未查到记录，`unknown` 表示已登记但
未取得结果。调用方在这两种状态都不会自动重发。

## 鸿蒙探活

在 AMITA 的「设置 → 高级设置」导入专用近缘凭据。文件字段为 `mesh_id`、
`node_id`、`peer_id`、`peer_pin`、`ca_certificate`、`certificate` 和
`private_key`。前两个字段须等于手机原已登记身份。`peer_id` 是电脑原节点 ID，
`peer_pin` 是其叶证书 SHA-256 指纹。后三个字段填 PEM 正文，手机私钥使用
PKCS#8 `PRIVATE KEY`。选中的文件由系统文件选择器读取，凭据仅在设置页面的
当前前台会话使用。用属于你自己的私有渠道交付该文件，验收结束后可撤销专用证书。

电脑的监听配置为 `allow_no_alpn: true`，其叶证书 SAN 包含本次局域网实际 IP。
手机可从蓝牙扫描选中地址，也可直接输入私有 IPv4 地址和端口。点击「验证近缘
连接」后，手机校验 TLS 1.3、私有 CA 和预先登记的对端叶证书指纹，随后发送绑定
双方原节点的 `ping`。只有核对 `pong` 后才显示已验证。候选功能已通过 SDK 构建，
零售真机端到端与原 HID 并行运行待集中验收。
[华为 TLS Socket 参考](https://developer.huawei.com/consumer/en/doc/harmonyos-references/js-apis-socket/)

2026-12-06 已在实际电脑 Wi-Fi 地址上启动独立监听，用专用的对端证书从电脑
发起探活并收到 `pong`。同一窗口中，BlueZ 确认一个临时 BLE 广告注册，到期
恢复到原广告数量。监听及广告已结束，原终端服务未修改。手机端 BLE 收包和
真实跨设备探活仍需实测。

## 线协议

- TCP 上使用双向认证的 TLS 1.3，通常协商 `amita-near/1` ALPN。两端检查
  对方的证书指纹，应用层同时校验 Mesh ID、来源和目标节点 ID。
- 每条连接交换一个请求和一个回执。帧头为 4 字节无符号大端长度，后面紧跟
  该长度的 UTF-8 JSON 对象，长度上限 32 KiB。请求和回执都包含
  `protocol`、`mesh_id`、`source_node_id`、`target_node_id` 和
  `request_id`，回执交换来源和目标，保留原请求 ID。
- `ping` 返回 `pong`。 `data` 携带标准 Base64 编码的 `payload`，返回
  `handled` 或 `unhandled`。`device_query` 携带 `query` 和布尔值
  `status_only`，使用操作 ID 作为 `request_id`。启用设备查询的已授权
  来源得到状态为 `device_query` 的回执和 `result`。没有启用查询的来源
  得到 `unhandled`。
  身份不匹配、没有登记或帧无效时关闭连接。
- 单次连接总时限 5 秒，包括 TLS 握手和数据处理。监听器最多并发处理
  16 条连接。
