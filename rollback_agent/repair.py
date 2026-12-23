"""RepairLoop 深化（2026-12-23 路3）：失败指纹止损 / 观察遮蔽 / 预算改策略。

三机制均为纯函数+小状态对象，零 token 成本，判定依据全部入 summary/ledger 供对账：

1. 失败指纹：把一次失败归一化成稳定指纹（类别+门状态+失败集+缺失符号+
   错误类型，剥离路径/行号/地址等易变噪声）。同指纹重复出现 = 修复无进展，
   停扩候选/停修复轮，把预算留给收尾交部分成果，而不是同坑再烧一轮。
2. 观察遮蔽：长日志喂回模型前遮蔽中段重复噪声，但保留收尾证据行
   （FAIL/ERROR/Traceback/断言/汇总行与尾部），遮蔽量如实标注，不许悄悄丢证据。
3. 预算改策略：资源权重（评分中资源开销占比）公布后可调参数。权重高或
   预算余量低 => 收紧探索（扩候选门槛升、候选上限降、修复轮减、观察更短）；
   权重低且余量足 => 放开探索买完成分。默认权重 0.3 时扩门槛=0.35，
   与 2026-12-23 触发式定版行为一致。
"""
import hashlib
import re

# ---------- 1. 失败指纹 ----------

_VOLATILE = [
    (re.compile(r"0x[0-9a-fA-F]+"), "0xADDR"),
    (re.compile(r"(?:/[\w.\-]+)+/"), "PATH/"),          # 绝对路径前缀
    (re.compile(r"\bline \d+"), "line N"),
    (re.compile(r":\d+\b"), ":N"),                      # file.py:123
    (re.compile(r"\b\d+\.\d+s\b"), "Ts"),               # 耗时
    (re.compile(r"\s+"), " "),
]


def _normalize(text):
    out = str(text or "")
    for pat, rep in _VOLATILE:
        out = pat.sub(rep, out)
    return out.strip()[:300]


def _error_kind(text):
    """从错误文本提取异常类型名（如 ModuleNotFoundError），无则取归一化首行。"""
    m = re.findall(r"\b([A-Z][A-Za-z0-9_]*(?:Error|Exception|Failure))\b", text or "")
    if m:
        return m[-1]
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    return _normalize(lines[-1]) if lines else ""


def failure_fingerprint(kind, *, new_failures=(), missing=(), detail="",
                        functional=None, regression=None):
    """一次失败的稳定指纹。kind: model_format/edit_rejected/gate_failure 等。

    只含决定「是不是同一个坑」的要素：失败类别、双门状态、新增失败集、
    缺失契约符号、错误类型。补丁文本本身不入指纹——换写法撞同一个坑
    正是要止损的情形（精确重复补丁另有 duplicate_candidate 拦截）。
    """
    parts = {
        "kind": kind,
        "functional": functional,
        "regression": regression,
        "new_failures": sorted(new_failures or ()),
        "missing": sorted(missing or ()),
        "error_kind": _error_kind(detail),
    }
    raw = repr(sorted(parts.items()))
    return {"id": hashlib.sha256(raw.encode()).hexdigest()[:12], **parts}


def fingerprint_of_candidate(rec):
    """已应用候选双门未全过时的指纹；双门全过返回 None（成功不止损）。"""
    func, reg = rec["functional_gate"], rec["regression_gate"]
    if func["passed"] and reg["passed"]:
        return None
    missing = [c["identifier"] for c in func.get("checks", []) if not c["defined"]]
    detail = (func.get("import_smoke") or {}).get("detail", "") \
        or "; ".join((rec.get("static_check") or {}).get("errors", []))
    return failure_fingerprint(
        "gate_failure", new_failures=reg.get("new_failures", []),
        missing=missing, detail=detail,
        functional=func["passed"], regression=reg["passed"])


class FingerprintTracker:
    """同指纹出现达到 repeat_limit 次即判无进展止损（默认第 2 次停）。

    第 1 次失败允许修复/扩候选（换方案可能过）；同坑第 2 次说明反馈
    没让模型走出该失败模式，继续烧调用的期望收益低于收尾保部分分。
    """

    def __init__(self, repeat_limit=2):
        self.repeat_limit = max(2, repeat_limit)
        self.counts = {}
        self.history = []

    def record(self, fp, where=""):
        """登记一次失败指纹，返回判定 dict（入 summary/ledger 对账）。"""
        if fp is None:
            return {"stop": False, "reason": "无失败指纹（成功或不适用）"}
        self.counts[fp["id"]] = self.counts.get(fp["id"], 0) + 1
        n = self.counts[fp["id"]]
        stop = n >= self.repeat_limit
        decision = {
            "fingerprint": fp, "occurrences": n, "where": where, "stop": stop,
            "reason": (f"失败指纹 {fp['id']} 第{n}次出现（{fp['kind']}），"
                       "修复无进展，止损停扩/停修" if stop else
                       f"失败指纹 {fp['id']} 首次出现（{fp['kind']}），允许换方案重试"),
        }
        self.history.append(decision)
        return decision


# ---------- 2. 观察遮蔽（保留收尾证据） ----------

_EVIDENCE_RE = re.compile(
    r"(FAIL|ERROR|Traceback|AssertionError|assert|FAILED|Ran \d+ test|"
    r"^OK$|new_failures|新增失败|Exception|Error[:\s]|✗|✘)", re.M)


def mask_observation(text, limit_chars=4000):
    """长观察遮蔽：保留头部+证据行+尾部，中段噪声折叠并标注省略量。

    返回 (遮蔽后文本, stats)。保证：长度 <= limit_chars（标注行除外）、
    证据行（失败/异常/汇总）优先保留、尾部收尾行不丢、重复行折叠计数。
    短文本原样返回，stats.masked=False。
    """
    text = text or ""
    if len(text) <= limit_chars:
        return text, {"masked": False, "original_chars": len(text),
                      "kept_chars": len(text), "omitted_lines": 0,
                      "evidence_lines_kept": 0}
    lines = text.splitlines()
    head_n, tail_n = 15, 25
    head, tail = lines[:head_n], lines[-tail_n:]
    middle = lines[head_n:-tail_n] if len(lines) > head_n + tail_n else []
    # 中段只留证据行，重复折叠计数
    evidence, seen = [], {}
    for ln in middle:
        if _EVIDENCE_RE.search(ln):
            key = ln.strip()[:200]
            if key in seen:
                seen[key] += 1
            else:
                seen[key] = 1
                evidence.append(ln)
    evidence = [ln + (f"  [同行重复×{seen[ln.strip()[:200]]}]"
                      if seen[ln.strip()[:200]] > 1 else "") for ln in evidence]
    omitted = len(middle) - len(seen)
    marker = f"... [观察遮蔽：中段省略{omitted}行噪声，保留{len(evidence)}行证据] ..."
    kept = head + [marker] + evidence + tail
    out = "\n".join(kept)
    if len(out) > limit_chars:
        # 仍超限：先砍头部与证据中段，尾部收尾证据最后动
        budget = limit_chars - len(marker) - 40
        tail_text = "\n".join(tail)
        ev_text = "\n".join(evidence)
        head_text = "\n".join(head)
        room = budget - len(tail_text)
        if room < 0:  # 尾部本身超限：只留尾部末段（收尾行在最后）
            out = marker + "\n" + tail_text[-(limit_chars - len(marker) - 1):]
        else:
            ev_keep = ev_text[: max(0, room // 2)]
            head_keep = head_text[: max(0, room - len(ev_keep))]
            out = "\n".join(x for x in (head_keep, marker, ev_keep, tail_text) if x)
    return out, {"masked": True, "original_chars": len(text),
                 "kept_chars": len(out), "omitted_lines": omitted,
                 "evidence_lines_kept": len(evidence)}


# ---------- 3. 预算改策略 ----------

DEFAULT_RESOURCE_WEIGHT = 0.3


def expand_threshold(resource_weight=DEFAULT_RESOURCE_WEIGHT):
    """扩候选预算余量门槛随资源权重升：权重0→0.20（资源便宜多探索），
    权重0.3→0.35（定版默认），权重1→0.70（资源计分重，余量不足不扩）。"""
    w = min(1.0, max(0.0, float(resource_weight)))
    return round(0.20 + 0.50 * w, 3)


def strategy_for(headroom, resource_weight=DEFAULT_RESOURCE_WEIGHT, cap=3):
    """按预算余量+资源权重给出当前探索策略（每次扩/修判定前重算）。

    档位：abundant 余量>=0.6 / normal >=门槛 / tight >=0.15 / critical <0.15。
    预算越低探索越收紧：候选上限、修复轮、观察长度同步下调；
    critical 档不再扩候选与修复，直接收尾交已有最优（部分分优先）。
    """
    threshold = expand_threshold(resource_weight)
    if headroom >= 0.6:
        tier = "abundant"
    elif headroom >= threshold:
        tier = "normal"
    elif headroom >= 0.15:
        tier = "tight"
    else:
        tier = "critical"
    table = {
        #            候选上限系数 修复轮 观察上限字 允许扩
        "abundant": (1.0,        3,    4000,     True),
        "normal":   (1.0,        3,    4000,     True),
        "tight":    (0.67,       1,    2000,     False),
        "critical": (0.34,       1,    1000,     False),
    }
    cap_factor, repair_rounds, obs_limit, allow_expand = table[tier]
    return {
        "tier": tier,
        "headroom": headroom,
        "resource_weight": min(1.0, max(0.0, float(resource_weight))),
        "expand_threshold": threshold,
        "candidate_cap": max(1, int(cap * cap_factor + 0.5)),
        "repair_rounds": repair_rounds,
        "observation_limit_chars": obs_limit,
        "allow_expand": allow_expand,
        "reason": {
            "abundant": "预算余量充足，正常探索",
            "normal": "预算余量在门槛之上，触发式探索",
            "tight": "预算余量低于扩候选门槛，收紧探索：不扩候选、修复轮减至1、观察缩短",
            "critical": "预算余量临界，停止探索与修复，收尾交已有最优保部分分",
        }[tier],
    }
