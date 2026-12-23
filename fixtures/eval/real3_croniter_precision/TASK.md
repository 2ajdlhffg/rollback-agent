# 功能任务：croniter.match / match_range 新增 precision_in_seconds 参数

仓库是 croniter（cron 表达式解析库，src 布局，依赖 python-dateutil）。

现状：`croniter.match()` / `croniter.match_range()` 的匹配精度是写死的：
标准 5 字段表达式为 60 秒，6 字段（带秒）表达式为 1 秒。也就是说
5 字段下计划时间之后 59 秒的时刻仍算匹配，调用方无法收紧或放宽。

请新增可选参数 `precision_in_seconds=None`（两个类方法都要）：

- 不传（None）时行为与现在完全一致：5 字段 60 秒、6 字段 1 秒。
- 传入时覆盖默认精度。例如
  `croniter.match("0 0 * * *", datetime(2019, 1, 14, 0, 0, 59), precision_in_seconds=1)`
  应为 `False`（默认精度下为 `True`）；
  6 字段表达式传 `precision_in_seconds=60` 时，59 秒偏差应为 `True`
  （默认 1 秒精度下为 `False`）。
- `match_range` 同理：区间匹配的容差用传入的精度计算。
- 保持既有位置参数顺序兼容（新参数加在末尾）。
- 不得改变其他既有行为。既有测试：
  `PYTHONPATH=src python3 -m unittest discover -s src/croniter/tests -t src -p 'test_*.py'`
