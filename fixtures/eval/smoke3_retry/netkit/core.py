"""netkit 网络工具。"""


def is_retryable_status(status):
    """429 与 5xx 视为可重试。"""
    return status == 429 or 500 <= status < 600
