# 逐节点检查 Codex 原生配置

在目标节点上使用该 Worker 的私有配置。账户池用从零开始的 `--account-index` 指定成员。角色为 `auto` 时，按实际任务指定 `--role leader`、`--role specialist` 或 `--role entrance`。没有账户池时省略账户序号，角色固定时可省略角色参数。

```sh
python3 -m assistant_mesh --config "$WORKER_CONFIG" doctor --account-index 0 --role leader
python3 -m assistant_mesh --config "$WORKER_CONFIG" probe-codex --account-index 0 --role leader --native-capabilities
```

`doctor` 只检查所选目录能否找到认证资料。账户池、角色绑定和 `strict_auth_home` 会阻止回落到宿主目录。对于已启动的 `managed-unix` 实例，可直接查询原守护进程。

```sh
python3 -m assistant_mesh.managed_daemon --config "$WORKER_CONFIG" probe --account-index 0 --role leader --native-capabilities
```

仅指定 `--native-capabilities` 才会查询原生扩展。探测使用有效配置的绝对 `workspace`，不启动会话或推理，也不将结果注入任务。

- `plugins` 统计 `plugin/installed` 返回的已安装插件和其中的已启用插件。
- `skills` 统计 `skills/list` 返回的技能、已启用技能以及其中带插件 ID 的技能。
- `memories` 报告 `config/read` 返回的记忆功能、使用和生成开关。开关值无法证明某个会话已经生成或加载记忆。
- `observed` 表示收到对应目录的清单或配置。接口不支持、读取失败或结果不完整时，相应项目标为 `unknown`。已启用的插件仍可能需要登录或额外权限。

逐节点、逐角色和账户读取，其他节点的结果不能替代本机读回。
