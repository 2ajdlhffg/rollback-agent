# Agent 运行报告（回滚派）

- 状态：completed
- 消融配置：A（完整系统：触发式扩候选+指纹止损+双门）
- 模型：mock（native）
- 改动文件：textkit/core.py, textkit/__init__.py
- 基线失败：无
- 修改后失败：无
- 新增失败：无
- 模型调用：1 次，Token 入/出 490/173（估算）

## 任务说明

# 功能任务：为 textkit 新增 truncate

为 `textkit` 新增函数 `truncate(text, limit=20, ellipsis="…")`：

- 把文本截断到 `limit` 个字符以内；未超长时原样返回。
- 超长时以 `ellipsis` 结尾，且 `ellipsis` 的长度计入 `limit`。
- `limit <= 0` 时抛出 `ValueError`。
- `limit` 小于等于 `ellipsis` 长度且文本超长时，返回 `ellipsis` 的前 `limit` 个字符。
- 新函数须可从包顶层导入：`from textkit import truncate`。
- 不得改变 `slugify`、`word_count` 的既有行为。

## 备注

- 选候选#1：功能门=True 回归门=True 静态=True 改动文件2个 diff30行；共比较1个候选

## 变更 diff

```diff
--- a/textkit/core.py
+++ b/textkit/core.py
@@ -1,5 +1,19 @@
 """textkit 核心文本工具。"""
 import re
+
+
+def truncate(text, limit=20, ellipsis="…"):
+    """把文本截断到 limit 个字符以内，超长时以 ellipsis 结尾。
+
+    limit 必须为正整数；ellipsis 长度计入 limit。
+    """
+    if limit <= 0:
+        raise ValueError("limit must be positive")
+    if len(text) <= limit:
+        return text
+    if limit <= len(ellipsis):
+        return ellipsis[:limit]
+    return text[: limit - len(ellipsis)] + ellipsis
 
 
 def slugify(text):
--- a/textkit/__init__.py
+++ b/textkit/__init__.py
@@ -1,3 +1,3 @@
-from .core import slugify, word_count
+from .core import slugify, truncate, word_count
 
-__all__ = ["slugify", "word_count"]
+__all__ = ["slugify", "truncate", "word_count"]

```
