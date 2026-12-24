"""triggered 修复扩候选单测（2026-12-23 real1 教训）。

real1 首候选烧 53792/60000 token、余量约 0.103，功能门失败却被
投机扩门槛 0.35 + tight 策略 allow_expand=False 双重拦死，
triggered 与 off 完全相同。定版：功能门失败且 contract_checks
有具体失败项 => 修复扩低门槛放行、反馈带具体 reason；
无具体项仍守资源门槛；off 永远单次。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rollback_agent.budget import BudgetGovernor
from rollback_agent.gates import (contract_failure_items,
                                  functional_failure_feedback, should_expand)
from rollback_agent.pipeline import Pipeline

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TOY = os.path.join(ROOT, "fixtures", "toy_repo")
TASK = open(os.path.join(TOY, "TASK.md"), encoding="utf-8").read()
NORMAL = {"level": "normal", "reasons": []}


def _rec(contract_checks=None, func=False, reg=True, reason=""):
    gate = {"passed": func, "reason": reason}
    if contract_checks is not None:
        gate["contract_checks"] = contract_checks
    return {"index": 1, "applied": True, "files_changed": ["a.py"],
            "diff_lines": 5, "functional_gate": gate,
            "regression_gate": {"passed": reg, "new_failures": []},
            "static_check": {"ok": True}}


_FAILED_CHECKS = {
    "imports": [{"module": "more_itertools", "name": "subfactorial",
                 "ok": False,
                 "detail": "ImportError: cannot import name 'subfactorial'"}],
    "examples": [{"name": "subfactorial", "args": [4], "expected": 9,
                  "got": "24", "ok": False}],
    "error_cases": [{"name": "subfactorial", "args": [-1],
                     "raises": "ValueError", "ok": False,
                     "detail": "no_raise"}],
    "extra_probes": [],
    "sync": [{"identifier": "subfactorial",
              "file": "more_itertools/recipes.py",
              "in_all": False, "in_pyi": False}],
    "lookup_suspects": [],
}


class TestShouldExpandRepair(unittest.TestCase):
    def test_functional_failure_with_contract_items_expands_on_low_headroom(self):
        # real1 实测余量：1 - 53792/60000 ≈ 0.103，远低于 0.35
        d = should_expand(NORMAL, _rec(_FAILED_CHECKS), headroom=0.103,
                          already=1, cap=3, threshold=0.35)
        self.assertTrue(d["expand"])
        self.assertTrue(d["repair_expand"])
        self.assertIn("functional_gate_failed", d["triggers"])
        self.assertEqual(d["effective_threshold"], 0.05)
        self.assertEqual(len(d["contract_failures"]), 4)
        self.assertIn("修复扩候选", d["reason"])

    def test_vague_functional_failure_still_respects_resource_threshold(self):
        # 只有笼统 reason、无具体失败项：不享受低门槛
        d = should_expand(NORMAL, _rec(reason="契约符号未定义"),
                          headroom=0.103, already=1, cap=3, threshold=0.35)
        self.assertFalse(d["expand"])
        self.assertFalse(d["repair_expand"])
        self.assertIn("test_signal_insufficient", d["triggers"])

    def test_repair_expand_still_needs_minimum_headroom_and_cap(self):
        d = should_expand(NORMAL, _rec(_FAILED_CHECKS), headroom=0.01,
                          already=1, cap=3, threshold=0.35)
        self.assertFalse(d["expand"])
        d = should_expand(NORMAL, _rec(_FAILED_CHECKS), headroom=0.9,
                          already=3, cap=3, threshold=0.35)
        self.assertFalse(d["expand"])

    def test_regression_only_failure_keeps_speculative_threshold(self):
        d = should_expand(NORMAL, _rec(_FAILED_CHECKS, func=True, reg=False),
                          headroom=0.103, already=1, cap=3, threshold=0.35)
        self.assertFalse(d["expand"])
        self.assertFalse(d["repair_expand"])

    def test_feedback_carries_specific_contract_reasons(self):
        items = contract_failure_items(_rec(_FAILED_CHECKS))
        text = functional_failure_feedback(_rec(_FAILED_CHECKS))
        self.assertEqual(len(items), 4)
        self.assertIn("from more_itertools import subfactorial", text)
        self.assertIn("subfactorial(4)", text)
        self.assertIn("期望=9", text)
        self.assertIn("实际=24", text)
        self.assertIn("应抛 ValueError", text)
        self.assertIn("__all__/.pyi", text)


class _BurnModel:
    """首调用烧掉 real1 量级 token，后续便宜；记录每次 prompt。"""
    name = "scripted"
    mode = "text_patch"

    def __init__(self, replies, first_tokens=53792):
        self.replies = list(replies)
        self.first_tokens = first_tokens
        self.calls = 0
        self.prompts = []

    def complete(self, messages, budget):
        budget.check()
        self.calls += 1
        self.prompts.append("\n".join(m.get("content", "")
                                      for m in messages))
        reply = self.replies[min(self.calls - 1, len(self.replies) - 1)]
        if self.calls == 1:
            budget.record_call(self.first_tokens - 100, 100,
                               estimated=False)
        else:
            budget.record_call(100, 50, estimated=False)
        return {"content": reply, "usage_estimated": False}


_WRONG = """<<<<<<< SEARCH textkit/core.py
def slugify(text):
=======
def helper_one(text):
    return text


def slugify(text):
>>>>>>> REPLACE
"""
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


class TestPipelineTriggeredRepair(unittest.TestCase):
    def _run(self, mode):
        d = tempfile.mkdtemp()
        model = _BurnModel([_WRONG, _GOOD])
        summary = Pipeline(TOY, TASK, os.path.join(d, "out"), model,
                           BudgetGovernor(max_tokens=60_000),
                           candidate_mode=mode).run()
        return summary, model

    def test_triggered_expands_and_repairs_despite_tight_budget(self):
        summary, model = self._run("triggered")
        self.assertEqual(model.calls, 2)
        self.assertEqual(len(summary["candidates"]), 2)
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["gates"]["selected_candidate"], 2)
        decision = summary["expand_decisions"][0]
        self.assertTrue(decision["expand"])
        self.assertTrue(decision["repair_expand"])
        self.assertLess(decision["budget_headroom"], 0.35)
        self.assertTrue(decision["contract_failures"])
        # 第二候选 prompt 带具体契约失败项，不是笼统双门布尔值
        self.assertIn("contract_checks 具体失败项", model.prompts[1])
        self.assertIn("from textkit import truncate", model.prompts[1])

    def test_off_stays_single_candidate(self):
        summary, model = self._run("off")
        self.assertEqual(model.calls, 1)
        self.assertEqual(len(summary["candidates"]), 1)
        self.assertEqual(summary["status"], "incomplete")
        self.assertEqual(summary["failure_class"], "functional_gate")


if __name__ == "__main__":
    unittest.main()
