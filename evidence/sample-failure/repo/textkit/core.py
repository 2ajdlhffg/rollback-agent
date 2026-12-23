"""textkit 核心文本工具。"""
import re


def slugify(text):
    """把文本转成 URL slug：小写、非字母数字折叠为单个连字符。"""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug


def word_count(text):
    """统计空白分隔的词数。"""
    return len(text.split())
