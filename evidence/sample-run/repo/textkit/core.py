"""textkit 核心文本工具。"""
import re


def truncate(text, limit=20, ellipsis="…"):
    """把文本截断到 limit 个字符以内，超长时以 ellipsis 结尾。

    limit 必须为正整数；ellipsis 长度计入 limit。
    """
    if limit <= 0:
        raise ValueError("limit must be positive")
    if len(text) <= limit:
        return text
    if limit <= len(ellipsis):
        return ellipsis[:limit]
    return text[: limit - len(ellipsis)] + ellipsis


def slugify(text):
    """把文本转成 URL slug：小写、非字母数字折叠为单个连字符。"""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug


def word_count(text):
    """统计空白分隔的词数。"""
    return len(text.split())
