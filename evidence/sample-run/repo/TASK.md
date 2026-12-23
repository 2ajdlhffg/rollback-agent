# 功能任务：为 textkit 新增 truncate

为 `textkit` 新增函数 `truncate(text, limit=20, ellipsis="…")`：

- 把文本截断到 `limit` 个字符以内；未超长时原样返回。
- 超长时以 `ellipsis` 结尾，且 `ellipsis` 的长度计入 `limit`。
- `limit <= 0` 时抛出 `ValueError`。
- `limit` 小于等于 `ellipsis` 长度且文本超长时，返回 `ellipsis` 的前 `limit` 个字符。
- 新函数须可从包顶层导入：`from textkit import truncate`。
- 不得改变 `slugify`、`word_count` 的既有行为。
