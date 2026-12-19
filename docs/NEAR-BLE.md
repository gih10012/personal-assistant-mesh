# AMITA BLE 邻近发现

BLE 广播提供已运行的 AMITA 局域网 TLS 端点提示。收到提示后，客户端按原有信任配置在局域网发起双向 TLS，并验证预期对端身份。广播可以被附近设备看到或伪造，BLE 地址和服务 UUID 都不能用来识别或信任一台设备。局域网不可达或认证失败时，客户端继续使用已有连接路径。

## Linux 短时广播

需要已运行的 BlueZ、支持 LE 广播的已开启适配器，以及 Python 的 `dbus-python` 和 PyGObject。选定适配器和局域网监听地址后手动运行：

```bash
python3 -m assistant_mesh.near_ble --adapter hci0 --address 192.168.1.42 --port 8443 --seconds 30
```

`hci0` 和端点仅用于示例。使用本机 Wi-Fi 接口上已配置的 RFC1918 IPv4 地址和实际监听端口。该命令只启动这次广播，默认 30 秒。它通过独立系统 D-Bus 连接，将一个不可连接的 `broadcast` 广告注册到指定适配器，使用 `/org/amita/near_ble/advertisement/a<随机十六进制>` 路径。适配器关闭或 BlueZ 报告剩余广告实例为零时，命令直接退出。BlueZ 负责用本机控制器调度同时存在的实例，进程到期只注销自己的实例。连接终止时 BlueZ 回收该连接的实例。代码只读适配器属性，管理员无需修改蓝牙全局可发现状态、可配对状态或已有配对配置。 [BlueZ 广告接口](https://manpages.debian.org/testing/bluez/org.bluez.LEAdvertisement.5.en.html) · [BlueZ 广告管理接口](https://manpages.debian.org/testing/bluez/org.bluez.LEAdvertisingManager.5.en.html)

## 报文格式

使用 128 位 Service Data（AD type `0x21`）。服务 UUID 为 `2f994adf-650f-4cab-bcb9-121877e1dd75`，空中编码按 BLE 字节顺序反转 16 个字节。广告不重复写入 Service UUID 列表，AMITA 广播数据不包含设备所有者、Mesh ID、设备 ID 或凭证。

| Service Data 偏移量 | 字节数 | 值 |
| --- | ---: | --- |
| 0 | 1 | 协议版本 `0x01` |
| 1 | 4 | RFC1918 IPv4 四个八位组，按显示顺序 |
| 5 | 2 | TCP 端口，网络字节序，范围 `1..65535` |

`192.168.1.42:8443` 对应的完整 AD 结构如下。开头 `18` 表示后面 24 个字节，包含类型、UUID 和 7 字节载荷。

```text
18 21 75 dd e1 77 18 12 b9 bc ab 4c 0f 65 df 4a 99 2f 01 c0 a8 01 2a 20 fb
```

接收端遍历 `[长度][类型][内容]` 结构，长度为零时停止。跳过其他 AD 类型和 UUID；丢弃截断、重复 AMITA 字段、未知版本、载荷长度错误、非 RFC1918 地址和端口零。BlueZ 已按 UUID 分离的数据直接使用 `decode_endpoint_hint`，原始广告字节使用 `parse_advertisement`。

## HarmonyOS 接收

从 `@kit.ConnectivityKit` 引入 `ble`，按系统流程申请 `ohos.permission.ACCESS_BLUETOOTH`。API 15 及以上使用 `ble.createBleScanner()` 创建本次操作的扫描器，调用 `on('BLEDeviceFind', callback)` 后 `await scanner.startScan(...)`。在 `ScanReport.scanResult` 中遍历报告，从 `ScanResult.data` 的 `ArrayBuffer` 读取原始字节。到期或离开界面时调用这个实例的 `stopScan()` 和 `off('BLEDeviceFind', callback)`。支持更低版本的模块可在 API 12–14 使用 `ble.startBLEScan`、`ble.on('BLEDeviceFind', callback)` 和对应的停止及取消订阅接口，旧回调直接收到 `ScanResult[]`。 [Huawei Connectivity Kit BLE API](https://developer.huawei.com/consumer/cn/doc/harmonyos-references/js-apis-bluetooth-ble)

验证接收时先进行一次短时前台扫描，在应用中按 `0x21` 和 UUID 过滤。华为文档中的 `serviceDataMap` 描述的是 `0x16`，`serviceUuids` 描述的是独立 UUID 列表。正式使用硬件过滤前，需在目标设备上确认它确实能匹配这个广告。当前 Linux 测试通过模拟 D-Bus 生命周期和固定字节样例覆盖协议与清理，鸿蒙真机收包与 HID 同时运行仍需实际验收。 [Huawei ScanResult 和 ScanFilter](https://developer.huawei.com/consumer/cn/doc/harmonyos-references/js-apis-bluetooth-ble)
