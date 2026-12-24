"""确定性导出同步：定义已对只差 __all__/.pyi/顶层导出时零模型补齐。

real1 场景：subfactorial 定义落 more.py 且实现正确，但未进
__all__、more.pyi 无声明，顶层导入靠星号导出也成立不了。
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rollback_agent.budget import BudgetGovernor
from rollback_agent.editor import Editor, blocks_to_patch
from rollback_agent.export_sync import plan_export_sync
from rollback_agent.gates import collect_symbol_index, probe_functional
from rollback_agent.pipeline import Pipeline
from rollback_agent.planner import make_plan

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
FIX = os.path.join(ROOT, "fixtures", "eval", "real1_subfactorial")
TASK = open(os.path.join(FIX, "TASK.md"), encoding="utf-8").read()
TOY = os.path.join(ROOT, "fixtures", "toy_repo")
TOY_TASK = open(os.path.join(TOY, "TASK.md"), encoding="utf-8").read()

GOOD = '''
def subfactorial(n):
    if not isinstance(n, int) or isinstance(n, bool):
        raise TypeError
    if n < 0:
        raise ValueError
    sf = adj = 1
    for i in range(n + 1):
        sf = sf * i + adj
        adj = -adj
    return sf
'''


def _write(repo, rel, text):
    path = os.path.join(repo, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _read(repo, rel):
    with open(os.path.join(repo, rel), encoding="utf-8") as f:
        return f.read()


class Real1ExportSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = os.path.join(self.tmp, "repo")
        shutil.copytree(os.path.join(FIX, "repo"), self.repo)
        self.plan = make_plan(TASK)
        self.baseline = collect_symbol_index(self.repo)
        with open(os.path.join(self.repo, "more_itertools", "more.py"),
                  "a", encoding="utf-8") as f:
            f.write(GOOD)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_real1_only_export_missing_auto_synced_and_gate_passes(self):
        contract = self.plan["contract"]
        before = probe_functional(
            self.repo, contract["identifiers"],
            ["more_itertools/more.py"],
            signatures=contract["signatures"], contract=contract,
            baseline_index=self.baseline)
        self.assertFalse(before["passed"], before)  # 只差导出时门不过

        plan = plan_export_sync(
            self.repo, contract,
            changed_files=["more_itertools/more.py"],
            baseline_index=self.baseline)
        kinds = {(a["kind"], a["file"]) for a in plan["actions"]}
        self.assertIn(("all", "more_itertools/more.py"), kinds)
        self.assertIn(("pyi", "more_itertools/more.pyi"), kinds)
        # 顶层靠 from .more import * + __all__ 补齐，不改 __init__
        self.assertNotIn("more_itertools/__init__.py",
                         [b["path"] for b in plan["blocks"]])

        editor = Editor(self.repo)
        done = editor.apply_patch(blocks_to_patch(plan["blocks"]))
        self.assertEqual({r["path"] for r in done},
                         {"more_itertools/more.py",
                          "more_itertools/more.pyi"})
        self.assertIn("'subfactorial',",
                      _read(self.repo, "more_itertools/more.py"))
        self.assertIn("def subfactorial(n): ...",
                      _read(self.repo, "more_itertools/more.pyi"))

        after = probe_functional(
            self.repo, contract["identifiers"],
            ["more_itertools/more.py", "more_itertools/more.pyi"],
            signatures=contract["signatures"], contract=contract,
            baseline_index=self.baseline)
        self.assertTrue(after["passed"], after)

        # 幂等：同步后再规划无动作
        again = plan_export_sync(
            self.repo, contract,
            changed_files=["more_itertools/more.py"],
            baseline_index=self.baseline)
        self.assertEqual(again["actions"], [])
        self.assertEqual(again["blocks"], [])


class SyntheticExportSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def contract(self, **kw):
        base = {"identifiers": ["greet"],
                "signatures": ["greet(name, punct='!')"],
                "imports": [{"module": "pkg", "name": "greet"}],
                "examples": [], "error_cases": [],
                "requires_all": True, "requires_pyi": True}
        base.update(kw)
        return base

    def test_top_level_explicit_import_and_all_and_new_pyi(self):
        _write(self.repo, "pkg/__init__.py",
               'from .core import hello\n\n__all__ = ["hello"]\n')
        _write(self.repo, "pkg/core.py",
               '__all__ = ["hello"]\n\n\ndef hello():\n    return 1\n\n\n'
               "def greet(name, punct='!'):\n    return name + punct\n")
        plan = plan_export_sync(self.repo, self.contract(),
                                changed_files=["pkg/core.py"])
        kinds = [a["kind"] for a in plan["actions"]]
        self.assertIn("all", kinds)            # core.__all__
        self.assertIn("pyi", kinds)            # 新建 core.pyi
        self.assertIn("top_level", kinds)      # __init__ import 名单
        self.assertIn("top_level_all", kinds)  # __init__.__all__
        Editor(self.repo).apply_patch(blocks_to_patch(plan["blocks"]))
        init = _read(self.repo, "pkg/__init__.py")
        self.assertIn("from .core import hello, greet", init)
        self.assertIn('"greet"', init)
        self.assertIn("def greet(name, punct = ...): ...",
                      _read(self.repo, "pkg/core.pyi"))
        self.assertIn('"greet"', _read(self.repo, "pkg/core.py"))
        again = plan_export_sync(self.repo, self.contract(),
                                 changed_files=["pkg/core.py"])
        self.assertEqual(again["blocks"], [])

    def test_new_import_line_when_no_existing_import(self):
        _write(self.repo, "pkg/__init__.py", '"""pkg."""\n')
        _write(self.repo, "pkg/core.py",
               "def greet(name, punct='!'):\n    return name + punct\n")
        plan = plan_export_sync(
            self.repo, self.contract(requires_all=False,
                                     requires_pyi=False),
            changed_files=["pkg/core.py"])
        Editor(self.repo).apply_patch(blocks_to_patch(plan["blocks"]))
        self.assertIn("from .core import greet",
                      _read(self.repo, "pkg/__init__.py"))

    def test_no_definition_no_invented_export(self):
        _write(self.repo, "pkg/__init__.py", "")
        _write(self.repo, "pkg/core.py", "def hello():\n    return 1\n")
        plan = plan_export_sync(self.repo, self.contract(),
                                changed_files=["pkg/core.py"])
        self.assertEqual(plan["blocks"], [])
        self.assertEqual(plan["actions"], [])
        self.assertIn("无模块级定义", plan["skipped"][0]["reason"])

    def test_method_only_not_exported_top_level(self):
        _write(self.repo, "pkg/__init__.py", "")
        _write(self.repo, "pkg/core.py",
               "class Greeter:\n    def greet(self, name):\n"
               "        return name\n")
        plan = plan_export_sync(self.repo, self.contract(),
                                changed_files=["pkg/core.py"])
        self.assertEqual(plan["blocks"], [])
        self.assertTrue(plan["skipped"])

    def test_unchanged_baseline_symbol_not_touched(self):
        _write(self.repo, "pkg/__init__.py", "")
        _write(self.repo, "pkg/core.py",
               "def greet(name, punct='!'):\n    return name + punct\n")
        baseline = collect_symbol_index(self.repo)
        plan = plan_export_sync(self.repo, self.contract(),
                                changed_files=["pkg/other.py"],
                                baseline_index=baseline)
        self.assertEqual(plan["blocks"], [])
        self.assertIn("非本候选改动", plan["skipped"][0]["reason"])

    def test_create_all_preserves_public_names(self):
        _write(self.repo, "pkg/__init__.py", "from .core import *\n")
        _write(self.repo, "pkg/core.py",
               "def hello():\n    return 1\n\n\n"
               "def greet(name, punct='!'):\n    return name + punct\n")
        plan = plan_export_sync(
            self.repo, self.contract(requires_pyi=False),
            changed_files=["pkg/core.py"])
        Editor(self.repo).apply_patch(blocks_to_patch(plan["blocks"]))
        core = _read(self.repo, "pkg/core.py")
        self.assertIn("'hello'", core)   # 星号导出不缩水
        self.assertIn("'greet'", core)
        # 星号 + 新 __all__ 已成立顶层导入，不再加 import 行
        self.assertNotIn("greet", _read(self.repo, "pkg/__init__.py"))


class _DefineOnlyModel:
    """只定义不导出：导出同步应一候选补齐并完成，账本留痕。"""
    name = "define-only"
    mode = "native"
    supports_tools = True

    def __init__(self):
        self.calls = 0

    def complete(self, messages, budget, tools=None):
        budget.check()
        self.calls += 1
        budget.record_call(100, 50, estimated=False)
        call = {"id": "c1", "type": "function", "function": {
            "name": "edit", "arguments": json.dumps({
                "path": "textkit/core.py",
                "search": "def slugify(text):",
                "replace": "def truncate(text, limit=20, ellipsis='…'):\n"
                           "    if limit <= 0:\n"
                           "        raise ValueError('limit')\n"
                           "    if len(text) <= limit:\n"
                           "        return text\n"
                           "    if limit <= len(ellipsis):\n"
                           "        return ellipsis[:limit]\n"
                           "    return text[:limit-len(ellipsis)]"
                           " + ellipsis\n\n\ndef slugify(text):"})}}
        return {"content": "", "tool_calls": [call],
                "usage_estimated": False}


class PipelineExportSyncTest(unittest.TestCase):
    def test_pipeline_syncs_ledger_and_final_repo(self):
        model = _DefineOnlyModel()
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "out")
            summary = Pipeline(
                TOY, TOY_TASK, out, model,
                BudgetGovernor(max_tokens=60_000),
                candidate_mode="off").run()
            self.assertEqual(summary["status"], "completed", summary)
            self.assertEqual(model.calls, 1)
            self.assertEqual(len(summary["candidates"]), 1)
            rec = summary["candidates"][0]
            kinds = [a["kind"] for a in rec["export_sync"]["actions"]]
            self.assertIn("top_level", kinds)
            self.assertIn("top_level_all", kinds)
            self.assertIn("textkit/__init__.py", rec["files_changed"])
            # 胜者重应用带同步补丁：最终工作仓顶层可导入
            init = _read(os.path.join(out, "repo"), "textkit/__init__.py")
            self.assertIn("truncate", init)
            patch = _read(out, "changes.patch")
            self.assertIn("textkit/__init__.py", patch)
            ledger = [json.loads(line) for line in
                      _read(out, "ledger.jsonl").splitlines() if line]
            sync_events = [e for e in ledger if e["type"] == "edit"
                           and e["payload"].get("action")
                           == "deterministic_export_sync"]
            self.assertEqual(len(sync_events),
                             len(rec["export_sync"]["actions"]))
            self.assertTrue(all(e["payload"].get("diff_digest")
                                for e in sync_events))


if __name__ == "__main__":
    unittest.main()
