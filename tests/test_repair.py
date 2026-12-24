"""RepairLoop 深化单测（2026-12-23 路3）：指纹止损/观察遮蔽/预算策略+流水线集成。"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rollback_agent.budget import BudgetGovernor
from rollback_agent.executor import truncate
from rollback_agent.pipeline import Pipeline
from rollback_agent.repair import (FingerprintTracker, expand_threshold,
                                   failure_fingerprint, mask_observation,
                                   strategy_for)

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TOY = os.path.join(ROOT, "fixtures", "toy_repo")
TASK = open(os.path.join(TOY, "TASK.md"), encoding="utf-8").read()


class TestFingerprint(unittest.TestCase):
    def test_volatile_noise_same_fingerprint(self):
        a = failure_fingerprint("edit_rejected",
                                detail="Python语法检查失败: /tmp/x/a.py line 12 SyntaxError")
        b = failure_fingerprint("edit_rejected",
                                detail="Python语法检查失败: /home/y/b.py line 99 SyntaxError")
        self.assertEqual(a["id"], b["id"])

    def test_different_failure_different_fingerprint(self):
        a = failure_fingerprint("gate_failure", new_failures=["test_a"], functional=False)
        b = failure_fingerprint("gate_failure", new_failures=["test_b"], functional=False)
        c = failure_fingerprint("model_format")
        self.assertNotEqual(a["id"], b["id"])
        self.assertNotEqual(a["id"], c["id"])

    def test_tracker_stops_on_repeat_not_first(self):
        t = FingerprintTracker()
        fp = failure_fingerprint("model_format")
        self.assertFalse(t.record(fp)["stop"])
        d = t.record(fp)
        self.assertTrue(d["stop"])
        self.assertEqual(d["occurrences"], 2)
        self.assertFalse(t.record(None)["stop"])  # 成功不止损


class TestMaskObservation(unittest.TestCase):
    def _long_log(self):
        lines = [f"noise line {i} " + "x" * 60 for i in range(400)]
        lines[200] = "FAIL: test_core.test_truncate (tests.test_core)"
        lines[201] = "AssertionError: 'abc…' != 'ab…'"
        lines += ["Ran 7 tests in 0.123s", "FAILED (failures=1)"]
        return "\n".join(lines)

    def test_mask_keeps_evidence_and_tail_within_limit(self):
        out, stats = mask_observation(self._long_log(), 3000)
        self.assertTrue(stats["masked"])
        self.assertLessEqual(len(out), 3000)
        self.assertIn("FAIL: test_core.test_truncate", out)   # 中段证据行保留
        self.assertIn("AssertionError", out)
        self.assertIn("FAILED (failures=1)", out)             # 收尾行保留
        self.assertIn("观察遮蔽", out)                          # 省略如实标注
        self.assertGreater(stats["omitted_lines"], 300)

    def test_short_text_untouched_and_repeats_folded(self):
        out, stats = mask_observation("hello\nFAIL: x", 3000)
        self.assertEqual(out, "hello\nFAIL: x")
        self.assertFalse(stats["masked"])
        dup = "\n".join(["head " + "h" * 50] * 20 + ["FAIL: same"] * 50
                        + [f"noise{i} " + "n" * 50 for i in range(100)] + ["FAILED"])
        out, _ = mask_observation(dup, 2000)
        self.assertIn("同行重复", out)

    def test_executor_truncate_preserves_evidence(self):
        out, masked = truncate(self._long_log(), 3000)
        self.assertTrue(masked)
        self.assertIn("FAIL: test_core.test_truncate", out)


class TestBudgetStrategy(unittest.TestCase):
    def test_threshold_by_weight_default_matches_v1(self):
        self.assertEqual(expand_threshold(0.3), 0.35)   # 定版默认不变
        self.assertEqual(expand_threshold(0.0), 0.20)   # 资源便宜多探索
        self.assertEqual(expand_threshold(1.0), 0.70)   # 资源计分重收紧
        self.assertEqual(expand_threshold(5), 0.70)     # 越界钳制

    def test_low_budget_tightens_exploration(self):
        rich = strategy_for(0.9, 0.3, cap=3)
        tight = strategy_for(0.25, 0.3, cap=3)
        critical = strategy_for(0.05, 0.3, cap=3)
        self.assertTrue(rich["allow_expand"])
        self.assertFalse(tight["allow_expand"])
        self.assertLess(tight["repair_rounds"], rich["repair_rounds"])
        self.assertLess(tight["observation_limit_chars"],
                        rich["observation_limit_chars"])
        self.assertLess(critical["candidate_cap"], rich["candidate_cap"])
        # 同余量下权重越高越收紧
        self.assertEqual(strategy_for(0.5, 0.0)["tier"], "normal")
        self.assertEqual(strategy_for(0.5, 1.0)["tier"], "tight")


class _ScriptedModel:
    """按序返回预置回复的桩模型（真实 Pipeline 集成，非 mock 关键词）。"""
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


# 能应用但不实现 truncate 的补丁（功能门必挂、回归门过）——两种写法同一失败指纹
_WRONG1 = """<<<<<<< SEARCH textkit/core.py
def slugify(text):
=======
def helper_one(text):
    return text


def slugify(text):
>>>>>>> REPLACE
"""
_WRONG2 = _WRONG1.replace("helper_one", "helper_two")
_REJECT1 = """<<<<<<< SEARCH textkit/core.py
def nonexistent_anchor_xyz(text):
=======
def truncate(text):
    return text
>>>>>>> REPLACE
"""
_REJECT2 = _REJECT1.replace("nonexistent_anchor_xyz", "another_missing_anchor")


class TestPipelineRepairLoop(unittest.TestCase):
    def _run(self, replies, budget=None):
        d = tempfile.mkdtemp()
        model = _ScriptedModel(replies)
        summary = Pipeline(TOY, TASK, os.path.join(d, "out"), model,
                           budget or BudgetGovernor()).run()
        return summary, model

    def test_same_gate_fingerprint_stops_expanding_at_two(self):
        summary, model = self._run([_WRONG1, _WRONG2, _WRONG1.replace("one", "three")])
        self.assertEqual(summary["status"], "incomplete")
        self.assertEqual(len(summary["candidates"]), 2)   # 第3候选被止损拦下
        self.assertEqual(model.calls, 2)
        self.assertTrue(summary["repair"]["stop_decisions"])
        self.assertIn("指纹止损", summary["expand_decisions"][-1]["reason"])

    def test_same_edit_reject_fingerprint_stops(self):
        # edit 被拒先在候选内带真实片段重试（2 次），重复补丁即停，
        # 不再扩成多个候选烧调用
        summary, model = self._run([_REJECT1, _REJECT2, _REJECT1])
        self.assertEqual(len(summary["candidates"]), 1)
        self.assertEqual(model.calls, 3)

    def test_model_format_repeat_stops_repair_early(self):
        summary, model = self._run(["没有补丁", "还是没有", "依然没有"])
        self.assertEqual(model.calls, 2)  # 修复轮上限3，同指纹第2次停修
        self.assertEqual(summary["candidates"], [])
        self.assertTrue(summary["repair"]["stop_decisions"])

    def test_policy_recorded_and_weight_adjustable(self):
        summary, _ = self._run([_WRONG1],
                               BudgetGovernor(resource_weight=1.0))
        self.assertEqual(summary["budget"]["resource_weight"], 1.0)
        pol = summary["repair"]["policy_history"][0]
        self.assertEqual(pol["expand_threshold"], 0.70)
        self.assertEqual(summary["expand_decisions"][-1]["threshold"], 0.70)


if __name__ == "__main__":
    unittest.main()
