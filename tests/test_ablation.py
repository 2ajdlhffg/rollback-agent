"""消融 C/D 开关单测（2026-12-23 路2）：协议见 docs/技术报告骨架.md §5。

A 完整（默认）/ B 单次基线（--candidates off）/ C 无指纹止损
（--fingerprint-stop off）/ D 无双门（--gates off，首个已应用候选直交）。
核心断言：默认 A 行为不变；C 只关止损（指纹照记 would_stop）；
D 双门只观测不决策（不扩/不选优/不判完成），其余机制（护栏/指纹/预算）保留。
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rollback_agent.budget import BudgetGovernor
from rollback_agent.gates import select_candidate
from rollback_agent.pipeline import Pipeline, ablation_config

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TOY = os.path.join(ROOT, "fixtures", "toy_repo")
TASK = open(os.path.join(TOY, "TASK.md"), encoding="utf-8").read()


class _ScriptedModel:
    """按序返回预置回复的桩模型（真实 Pipeline 集成）。"""
    name = "scripted"
    mode = "text_patch"

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = 0

    def complete(self, messages, budget):
        budget.check()
        self.calls += 1
        reply = self.replies[min(self.calls - 1, len(self.replies) - 1)]
        budget.record_call(100, 50, estimated=True)
        return {"content": reply, "usage_estimated": True}


# 能应用但不实现 truncate（功能门挂、回归门过）；换名写法同一失败指纹
_WRONG1 = """<<<<<<< SEARCH textkit/core.py
def slugify(text):
=======
def helper_one(text):
    return text


def slugify(text):
>>>>>>> REPLACE
"""
_WRONG2 = _WRONG1.replace("helper_one", "helper_two")
_WRONG3 = _WRONG1.replace("helper_one", "helper_three")
# 破坏既有行为（回归门挂、功能门也挂）
_BREAK = """<<<<<<< SEARCH textkit/core.py
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug
=======
    return ""
>>>>>>> REPLACE
"""
_REJECT1 = """<<<<<<< SEARCH textkit/core.py
def nonexistent_anchor_xyz(text):
=======
def truncate(text):
    return text
>>>>>>> REPLACE
"""
_REJECT2 = _REJECT1.replace("nonexistent_anchor_xyz", "another_missing_anchor")
_REJECT3 = _REJECT1.replace("nonexistent_anchor_xyz", "third_missing_anchor")
_GOOD = """<<<<<<< SEARCH textkit/core.py
def slugify(text):
=======
def truncate(text, limit=20, ellipsis="…"):
    if limit <= 0:
        raise ValueError("limit must be positive")
    if len(text) <= limit:
        return text
    if limit <= len(ellipsis):
        return ellipsis[:limit]
    return text[: limit - len(ellipsis)] + ellipsis


def slugify(text):
>>>>>>> REPLACE
<<<<<<< SEARCH textkit/__init__.py
from .core import slugify, word_count

__all__ = ["slugify", "word_count"]
=======
from .core import slugify, truncate, word_count

__all__ = ["slugify", "truncate", "word_count"]
>>>>>>> REPLACE
"""


def _run(replies, **kw):
    d = tempfile.mkdtemp()
    model = _ScriptedModel(replies)
    summary = Pipeline(TOY, TASK, os.path.join(d, "out"), model,
                       BudgetGovernor(), **kw).run()
    return summary, model


class TestAblationConfig(unittest.TestCase):
    def test_protocol_mapping_and_custom(self):
        self.assertEqual(ablation_config()["config"], "A")
        self.assertEqual(ablation_config("off")["config"], "B")
        self.assertEqual(ablation_config(fingerprint_stop=False)["config"], "C")
        d = ablation_config(gates_enabled=False)
        self.assertEqual(d["config"], "D")
        self.assertTrue(d["gates_observational_only"])
        # 非协议组合不许冒充 A/B/C/D
        self.assertEqual(ablation_config("off", fingerprint_stop=False)["config"],
                         "custom")
        self.assertEqual(ablation_config(fingerprint_stop=False,
                                         gates_enabled=False)["config"], "custom")

    def test_select_candidate_without_gates_takes_first(self):
        def rec(i, func, reg):
            return {"index": i, "applied": True, "files_changed": ["a.py"],
                    "diff_lines": 1, "static_check": {"ok": True},
                    "functional_gate": {"passed": func},
                    "regression_gate": {"passed": reg}}
        records = [rec(1, False, False), rec(2, True, True)]
        best, _ = select_candidate(records)                      # A：选优
        self.assertEqual(best["index"], 2)
        best, reason = select_candidate(records, use_gates=False)  # D：直交
        self.assertEqual(best["index"], 1)
        self.assertIn("消融D", reason)


class TestAblationC(unittest.TestCase):
    """C：关指纹止损三处止损点全部失效，但指纹/would_stop 照记。"""

    def test_gate_fingerprint_no_longer_stops_expanding(self):
        summary, model = _run([_WRONG1, _WRONG2, _WRONG3],
                              fingerprint_stop=False)
        self.assertEqual(summary["ablation"]["config"], "C")
        self.assertEqual(len(summary["candidates"]), 3)  # A 在第 2 个止损
        self.assertEqual(model.calls, 3)
        self.assertEqual(summary["repair"]["stop_decisions"], [])
        self.assertTrue(summary["repair"]["would_stop_decisions"])
        self.assertTrue(all(d["would_stop"] and not d["stop"]
                            for d in summary["repair"]["would_stop_decisions"]))
        self.assertEqual(summary["status"], "incomplete")  # 双门仍判完成

    def test_model_format_repeat_no_longer_stops_repair(self):
        summary, model = _run(["没有补丁", "还是没有", "依然没有"],
                              fingerprint_stop=False)
        self.assertEqual(model.calls, 3)  # A 同指纹第 2 次停修，只烧 2 次
        self.assertEqual(summary["candidates"], [])
        self.assertTrue(summary["repair"]["would_stop_decisions"])

    def test_edit_reject_fingerprint_no_longer_stops(self):
        summary, model = _run([_REJECT1, _REJECT2, _REJECT3],
                              fingerprint_stop=False)
        # edit 重试在候选内完成：3 次调用同属候选 1，不扩候选
        self.assertEqual(len(summary["candidates"]), 1)
        self.assertEqual(model.calls, 3)
        self.assertEqual(summary["failure_class"], "no_candidate")


class TestAblationD(unittest.TestCase):
    """D：双门观测不决策——不扩候选、不选优、完成判定不走双门。"""

    def test_first_applied_candidate_delivered_without_expanding(self):
        summary, model = _run([_WRONG1, _GOOD], gates_enabled=False)
        self.assertEqual(summary["ablation"]["config"], "D")
        self.assertEqual(model.calls, 1)               # 不等更好的第 2 候选
        self.assertEqual(len(summary["candidates"]), 1)
        self.assertEqual(summary["gates"]["selected_candidate"], 1)
        self.assertTrue(summary["gates"]["observational_only"])
        # 双门照跑观测：功能门未过如实记录，但未拦截交付
        self.assertFalse(summary["gates"]["functional"]["passed"])
        self.assertEqual(summary["status"], "completed")  # 直交即完成（假过通道）
        self.assertTrue(any("消融D" in n for n in summary["notes"]))
        self.assertTrue(any("观测（未拦截）" in n for n in summary["notes"]))
        self.assertFalse(summary["expand_decisions"][-1]["expand"])
        self.assertFalse(summary["expand_decisions"][-1]["gates_enabled"])

    def test_regression_breakage_delivered_and_quantified(self):
        summary, model = _run([_BREAK, _GOOD], gates_enabled=False)
        self.assertEqual(model.calls, 1)
        self.assertEqual(summary["status"], "completed")
        # 破坏率可对账：新增失败在案，双门本会拦下
        self.assertTrue(summary["tests"]["new_failures"])
        self.assertFalse(summary["gates"]["regression"]["passed"])

    def test_rejected_attempt_retries_until_first_applied(self):
        # 编辑护栏是独立机制：被拒尝试不算直交对象，首个已应用候选才直交
        summary, model = _run([_REJECT1, _WRONG1, _GOOD], gates_enabled=False)
        self.assertEqual(model.calls, 2)
        # 被拒后候选内重试即应用，首个已应用候选仍是候选 1
        self.assertEqual(summary["gates"]["selected_candidate"], 1)
        self.assertEqual(summary["status"], "completed")

    def test_fingerprint_stop_still_active_in_d(self):
        # 隔离变量：D 只关双门，指纹止损保留（无补丁同指纹第 2 次停修）
        summary, model = _run(["没有补丁", "还是没有", "依然没有"],
                              gates_enabled=False)
        self.assertEqual(model.calls, 2)
        self.assertEqual(summary["status"], "incomplete")
        self.assertEqual(summary["failure_class"], "no_candidate")
        self.assertTrue(summary["repair"]["stop_decisions"])


class TestDefaultAUnchanged(unittest.TestCase):
    def test_same_replies_under_a_expand_and_select_best(self):
        # 与 D 首测同回复：A 扩候选选优到正确解，证明默认行为未被开关污染
        summary, model = _run([_WRONG1, _GOOD])
        self.assertEqual(summary["ablation"]["config"], "A")
        self.assertEqual(model.calls, 2)
        self.assertEqual(summary["gates"]["selected_candidate"], 2)
        self.assertFalse(summary["gates"]["observational_only"])
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["tests"]["new_failures"], [])
        self.assertEqual(summary["repair"]["would_stop_decisions"], [])


class TestAblationCLI(unittest.TestCase):
    def _cli(self, extra, env_extra=None):
        d = tempfile.mkdtemp()
        out = os.path.join(d, "out")
        env = {k: v for k, v in os.environ.items()
               if k != "AGENT_MODEL_ENDPOINT"}
        env.update(env_extra or {})
        proc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "agent"), "run",
             "--repo", TOY, "--task", os.path.join(TOY, "TASK.md"),
             "--out", out] + extra,
            capture_output=True, text=True, env=env,
            stdin=subprocess.DEVNULL)
        summary = {}
        sp = os.path.join(out, "summary.json")
        if os.path.exists(sp):
            summary = json.load(open(sp, encoding="utf-8"))
        return proc, summary

    def test_cli_switches_record_config_in_summary(self):
        proc, s = self._cli(["--model", "mock", "--fingerprint-stop", "off"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(s["ablation"]["config"], "C")
        self.assertFalse(s["ablation"]["fingerprint_stop"])
        proc, s = self._cli(["--model", "mock", "--gates", "off"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(s["ablation"]["config"], "D")
        self.assertTrue(s["ablation"]["gates_observational_only"])
        proc, s = self._cli(["--model", "mock"])  # 默认 A
        self.assertEqual(s["ablation"]["config"], "A")

    def test_cli_env_error_summary_records_config_and_bad_choice(self):
        proc, s = self._cli(["--gates", "off"])  # 无模型配置 -> 退出码 5
        self.assertEqual(proc.returncode, 5)
        self.assertEqual(s["ablation"]["config"], "D")
        proc, _ = self._cli(["--model", "mock", "--gates", "maybe"])
        self.assertEqual(proc.returncode, 2)  # argparse 参数错


if __name__ == "__main__":
    unittest.main()
