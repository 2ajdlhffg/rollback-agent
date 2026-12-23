# 功能任务：为 netkit 新增 backoff_delays
为 `netkit` 新增函数 `backoff_delays(retries, base=0.5, factor=2.0, cap=30.0)`：
- 返回长度为 `retries` 的延迟列表：第 i 次（从 0 计）为 `min(cap, base * factor**i)`。
- `retries <= 0` 时返回空列表。
- `base <= 0` 或 `factor < 1` 时抛出 `ValueError`。
- 新函数须可从包顶层导入：`from netkit import backoff_delays`。
- 不得改变 `is_retryable_status` 的既有行为。
