"""real1 triggered 候选2 仍 functional_gate（82315 token/22 calls）修复单测。

根因：多文件 edit 只取第一个、prompt 无契约/多文件清单、
修复轮重新探索、每候选调用无上限。
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rollback_agent.budget import BudgetGovernor
from rollback_agent.model import extract_patch_from_reply
from rollback_agent.pipeline import (MAX_CALLS_FIRST_CANDIDATE,
                                     MAX_CALLS_REPAIR_CANDIDATE,
                                     Pipeline, contract_checklist)
from rollback_agent.planner import extract_contract

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TOY = os.path.join(ROOT, "fixtures", "toy_repo")
TASK = open(os.path.join(TOY, "TASK.md"), encoding="utf-8").read()
REAL1_TASK = open(os.path.join(
    ROOT, "fixtures", "eval", "real1_subfactorial", "TASK.md"),
    encoding="utf-8").read()


def _edit_call(cid, path, search, replace):
    return {"id": cid, "type": "function", "function": {
        "name": "edit", "arguments": json.dumps(
            {"path": path, "search": search, "replace": replace})}}


class TestChecklist(unittest.TestCase):
    def test_real1_checklist_has_examples_and_multifile(self):
        text = contract_checklist(extract_contract(REAL1_TASK),
                                  ["more_itertools/more.py"])
        self.assertIn("subfactorial(4) == 9", text)
        self.assertIn("subfactorial(7) == 1854", text)
        self.assertIn("from more_itertools import subfactorial", text)
        self.assertIn("ValueError", text)
        self.assertIn("TypeError", text)
        self.assertIn("more_itertools/more.py", text)
        self.assertIn("more_itertools/more.pyi", text)
        self.assertIn("__all__", text)
        self.assertIn("edits 数组", text)
        self.assertIn("禁止查表", text)


class TestMultiEditMerge(unittest.TestCase):
    def test_extract_merges_all_edit_calls(self):
        reply = {"content": "", "tool_calls": [
            _edit_call("1", "a.py", "x=1", "x=2"),
            _edit_call("2", "b.pyi", "y", "y: int"),
            _edit_call("3", "c.py", "__all__=[]", "__all__=['x']")]}
        patch, mode = extract_patch_from_reply(reply)
        self.assertEqual(mode, "native")
        for path in ("a.py", "b.pyi", "c.py"):
            self.assertIn(path, patch)


class _ToolModel:
    """首候选桩实现（冒烟判失败；只差导出已被确定性同步补齐，
    不再构成失败），修复候选多 edit 一次补齐正确实现+导出。"""
    name = "scripted-tools"
    mode = "native"
    supports_tools = True

    def __init__(self):
        self.calls = 0
        self.tools_seen = []
        self.prompts = []

    def complete(self, messages, budget, tools=None):
        budget.check()
        self.calls += 1
        self.tools_seen.append(
            [t["function"]["name"] for t in (tools or [])])
        self.prompts.append("\n".join(
            str(m.get("content", "")) for m in messages))
        budget.record_call(100, 50, estimated=False)
        if self.calls == 1:
            calls = [_edit_call(
                "c1", "textkit/core.py", "def slugify(text):",
                "def truncate(text, limit=20, ellipsis='…'):\n"
                "    return None\n\n\n"
                "def slugify(text):")]
        else:
            calls = [
                _edit_call(
                    "c2", "textkit/core.py", "def slugify(text):",
                    "def truncate(text, limit=20, ellipsis='…'):\n"
                    "    if limit <= 0:\n"
                    "        raise ValueError('limit must be positive')\n"
                    "    if len(text) <= limit:\n        return text\n"
                    "    if limit <= len(ellipsis):\n"
                    "        return ellipsis[:limit]\n"
                    "    return text[:limit-len(ellipsis)] + ellipsis\n\n\n"
                    "def slugify(text):"),
                _edit_call(
                    "c3", "textkit/__init__.py",
                    "from .core import slugify, word_count\n\n"
                    "__all__ = [\"slugify\", \"word_count\"]",
                    "from .core import slugify, truncate, word_count\n\n"
                    "__all__ = [\"slugify\", \"truncate\", \"word_count\"]")]
        return {"content": "", "tool_calls": calls,
                "usage_estimated": False}


class TestRepairEditOnly(unittest.TestCase):
    def test_repair_candidate_edit_only_and_multifile(self):
        model = _ToolModel()
        with tempfile.TemporaryDirectory() as d:
            summary = Pipeline(
                TOY, TASK, os.path.join(d, "out"), model,
                BudgetGovernor(max_tokens=60_000),
                candidate_mode="triggered").run()
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(len(summary["candidates"]), 2)
        self.assertEqual(model.calls, 2)
        # 修复候选只发 edit 工具，不探索
        self.assertEqual(model.tools_seen[1], ["edit"])
        self.assertIn("只许 edit", model.prompts[1])
        self.assertIn("契约清单", model.prompts[1])
        # toy 钉住 textkit/__init__.py 且顶层导入 from textkit：
        # 定义在 core、导出在 __init__，是真多文件，清单照催
        self.assertIn("# 多文件编辑清单", model.prompts[1])
        # 多 edit 合并：修复候选改了两个文件
        self.assertEqual(
            sorted(summary["candidates"][1]["files_changed"]),
            ["textkit/__init__.py", "textkit/core.py"])

    def test_call_caps_constants(self):
        self.assertLessEqual(MAX_CALLS_FIRST_CANDIDATE, 8)
        self.assertLessEqual(MAX_CALLS_REPAIR_CANDIDATE, 6)
        self.assertLess(MAX_CALLS_FIRST_CANDIDATE
                        + MAX_CALLS_REPAIR_CANDIDATE, 22)


class _NeverEditModel:
    name = "never"
    mode = "native"
    supports_tools = True

    def __init__(self):
        self.calls = 0

    def complete(self, messages, budget, tools=None):
        budget.check()
        self.calls += 1
        budget.record_call(10, 10, estimated=False)
        return {"content": "想想", "tool_calls": [],
                "usage_estimated": False}


class TestCallLimit(unittest.TestCase):
    def test_never_edit_calls_bounded(self):
        model = _NeverEditModel()
        with tempfile.TemporaryDirectory() as d:
            Pipeline(TOY, TASK, os.path.join(d, "out"), model,
                     BudgetGovernor(max_tokens=60_000),
                     candidate_mode="off").run()
        self.assertLessEqual(model.calls, MAX_CALLS_FIRST_CANDIDATE)


if __name__ == "__main__":
    unittest.main()
