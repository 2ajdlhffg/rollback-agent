"""Planner: 任务拆解为接口契约清单 + 可验证子目标（启发式提取，模型规划留接口）。"""
import re

_IDENT = re.compile(r"`([A-Za-z_][A-Za-z0-9_.]*)`")
_SIGNATURE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*\([^)]*\))")


_BUILTINS = {"ValueError", "TypeError", "KeyError", "IndexError", "RuntimeError",
             "Exception", "True", "False", "None", "str", "int", "float",
             "bool", "list", "dict", "set", "tuple"}


def extract_contract(task_text):
    """从任务说明提取接口契约：函数签名名优先，反引号标识符过滤参数/内置名。

    参数名（如 limit=20 中的 limit）与内置异常不是要落地的符号，
    混入会让功能门误杀正确解（2026-12-23 冒烟实测）。
    """
    text = task_text or ""
    sigs = list(dict.fromkeys(_SIGNATURE.findall(text)))
    sig_names = [re.match(r"([A-Za-z_]\w*)", s).group(1) for s in sigs]
    params = set(re.findall(r"[(,]\s*([A-Za-z_]\w*)\s*=", text))
    idents = [i for i in dict.fromkeys(_IDENT.findall(text))
              if i not in _BUILTINS and i not in params
              and not i[0].isupper()]
    merged = list(dict.fromkeys(sig_names + idents))
    return {"identifiers": merged, "signatures": sigs}


def make_plan(task_text):
    contract = extract_contract(task_text)
    steps = [
        {"step": "理解任务与接口契约", "verify": "契约清单写入账本"},
        {"step": "基线测试记录失败集", "verify": "baseline_failures 落盘"},
        {"step": "定向检索相关文件", "verify": "命中文件与行号入账本"},
        {"step": "生成补丁并过编辑护栏", "verify": "语法检查通过或拒绝回滚"},
        {"step": "回归测试与基线对比", "verify": "新增失败集为空"},
        {"step": "一致性收尾与报告", "verify": "导出注册/diff/summary 齐全"},
    ]
    keywords = [i.split(".")[-1] for i in contract["identifiers"]] or \
        re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", task_text or "")[:8]
    return {"contract": contract, "steps": steps, "keywords": list(dict.fromkeys(keywords))}
