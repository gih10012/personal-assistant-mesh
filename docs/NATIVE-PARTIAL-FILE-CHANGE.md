# 旧版 Codex 补丁回执复核

[原任务接续](NATIVE-PARTIAL-CONTINUATION.md)在选定 turn 中可以识别旧版
Codex 的 `item_completed.FileChange`。该记录没有独立的 `call_id`。它必须
位于唯一尚未返回的 `custom_tool_call(name=exec)` 与其原始
`custom_tool_call_output` 之间。每次调用只匹配一项成功的补丁回执，
`exec-UUID` 在本轮内不得复用。

解析器只读取独立一行的 `text(await tools.apply_patch("…"))`，允许尾随
分号及前后其他独立语句。参数必须是 JSON 字符串，程序不会执行 JavaScript。
含多次补丁调用、动态参数或可能跨行包裹该调用的模板及块注释等情况会被拒绝。
补丁中 1 至 9 个绝对路径和增改类型须与回执逐一对应。新增文件核对正文，
允许末尾换行差异。更新文件须含非空 `unified_diff`，且 `move_path` 为
`null`。解析器不重放差异，也不据此判断当前磁盘状态。

维护人仍需按原外层调用逐项复核完整输入、输出和实际影响，核对同一调用内
其他语句的效果，并在原操作下保存证据。缺失外层回执、调用归属不明或尚有
未核实的外部效果时不能接续。补丁成功不会产生零副作用证明。
