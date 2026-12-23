"""timekit 时间工具。"""


def format_seconds(total):
    """把秒数格式化为 H:MM:SS。"""
    total = int(total)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}"
