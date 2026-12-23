# 功能任务：为 boltons.strutils 新增 human_readable_list

仓库是 boltons（标准库补强工具集）。请在 `boltons/strutils.py` 新增函数：

```python
human_readable_list(items, delimiter=',', conjunction='and', *, oxford=True) -> str
```

把字符串序列拼成人类可读的列举形式：

- 空序列返回 `''`；单元素返回该元素本身；两元素用连接词连接：
  `['apple', 'banana']` → `'apple and banana'`（两元素时不用分隔符）。
- 三个及以上：元素间用分隔符，最后一项前用连接词；`oxford=True`（默认）
  时连接词前也带分隔符（牛津逗号）：
  `['apple', 'banana', 'cherry']` → `'apple, banana, and cherry'`；
  `oxford=False` → `'apple, banana and cherry'`。
- `delimiter`、`conjunction` 可自定义，如 `delimiter=';'` →
  `'apple; banana; and cherry'`，`conjunction='or'` →
  `'apple, banana, or cherry'`。两者首尾空白须忽略
  （`delimiter=' , '`、`conjunction=' or '` 与默认等效）。
- 接受 list、tuple 等字符串序列；空字符串、空白字符串、unicode
  元素按原样拼接，不做额外处理。
- 不得改变既有函数的行为。既有测试为函数式：
  `python3 eval/run_function_tests.py <repo> tests.test_strutils`
  （在 agent 目录下；或用 pytest 跑 `tests/test_strutils.py`）。
