# 功能任务：为 timekit 新增 parse_duration
为 `timekit` 新增函数 `parse_duration(text)`：
- 解析如 `1h30m`、`45s`、`2d`、`1h30m15s` 的时长字符串，返回总秒数（int）。
- 单位支持 d/h/m/s，可组合、可带空格，如 `1h 30m`。
- 空字符串或无法解析时抛出 `ValueError`。
- 新函数须可从包顶层导入：`from timekit import parse_duration`。
- 不得改变 `format_seconds` 的既有行为。
