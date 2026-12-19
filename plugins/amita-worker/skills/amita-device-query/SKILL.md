---
name: amita-device-query
description: Query disk space or battery on a registered AMITA device using its authorized Mesh route. Use for quick owner questions about their own enrolled devices.
---

# AMITA 设备查询

查当前执行设备时，直接用该设备实际提供的工具。在另一台已登记设备查询时，
按原节点身份调用当前环境提供的 `mesh(action="device_query", arguments={peer, query})`。
例如，查原电脑空间可传 `peer: "laptop"`、`query: "disk"`。查电量用 `battery`。

用原回执里的实际设备和观测时间答复。路由或动作不可用就说明具体状态，
也可使用该节点已授权的其他路径。常规查询在本会话完成。需要长期执行或
跨节点协调时，沿当前入口交接并保留原操作身份。
