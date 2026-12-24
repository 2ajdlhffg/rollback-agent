"""real5 P0 修复（检查组 12-23 晚离线深查）：

1. 冻结场景 base 落键（d.inner.present = 1），gold 实现可过功能门；
2. 五题 gold 逐题 probe_functional 全过，防契约合成再漂移；
3. 窗口 README/文档跳过判定；
4. 修复反馈带上一候选补丁 + 回滚明示。
"""
import json
import os
import shutil
import tempfile
import unittest

from rollback_agent.editor import Editor
from rollback_agent.gates import collect_symbol_index, probe_functional
from rollback_agent.pipeline import _is_doc_path, format_repair_patch_feedback
from rollback_agent.planner import extract_contract

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVAL = os.path.join(ROOT, "fixtures", "eval")


def task_text(name):
    with open(os.path.join(EVAL, name, "TASK.md"), encoding="utf-8") as f:
        return f.read()


class FreezeBaseLandsKeyTest(unittest.TestCase):
    def test_all_freeze_scenarios_land_inner_key(self):
        c = extract_contract(task_text("real5_addict_freeze"))
        scenarios = [e["scenario"] for e in
                     c["examples"] + c["error_cases"] if "scenario" in e]
        self.assertGreaterEqual(len(scenarios), 5)
        for sc in scenarios:
            self.assertIn("d.inner.present = 1", sc["setup"], sc)
            self.assertNotIn("_ = d.inner", sc["setup"], sc)


class GoldPassesFunctionalGateTest(unittest.TestCase):
    def test_core_five_gold_all_pass_gate(self):
        with open(os.path.join(EVAL, "manifest.json"),
                  encoding="utf-8") as f:
            manifest = json.load(f)
        core = [t for t in manifest["tasks"]
                if t["layer"] == "core" and t.get("gold_patch")]
        self.assertEqual(len(core), 5)
        for task in core:
            with self.subTest(task=task["id"]):
                with tempfile.TemporaryDirectory() as d:
                    work = os.path.join(d, "repo")
                    shutil.copytree(
                        os.path.normpath(os.path.join(EVAL, task["repo"])),
                        work,
                        ignore=shutil.ignore_patterns("__pycache__"))
                    baseline_index = collect_symbol_index(work)
                    with open(os.path.normpath(os.path.join(
                            EVAL, task["gold_patch"])),
                            encoding="utf-8") as f:
                        gold = f.read()
                    done = Editor(work).apply_patch(gold)
                    with open(os.path.normpath(os.path.join(
                            EVAL, task["task"])), encoding="utf-8") as f:
                        contract = extract_contract(f.read())
                    gate = probe_functional(
                        work, contract["identifiers"],
                        [r["path"] for r in done],
                        signatures=contract.get("signatures"),
                        contract=contract,
                        baseline_index=baseline_index)
                    self.assertTrue(
                        gate["passed"],
                        f"{task['id']} gold 未过功能门: {gate.get('reason')}")


class DocWindowSkipTest(unittest.TestCase):
    def test_readme_and_docs_are_doc_paths(self):
        for p in ("README.md", "addict/README.rst", "CHANGELOG.md",
                  "docs/guide.md", "LICENSE", "notes.txt"):
            self.assertTrue(_is_doc_path(p), p)

    def test_source_paths_are_not_doc_paths(self):
        for p in ("addict/addict.py", "boltons/strutils.py",
                  "src/croniter/croniter.py", "parse/__init__.py"):
            self.assertFalse(_is_doc_path(p), p)


class RepairFeedbackPatchTest(unittest.TestCase):
    def test_feedback_carries_patch_and_rollback_notice(self):
        patch = ("<<<<<<< SEARCH a.py\nold\n=======\nnew\n"
                 ">>>>>>> REPLACE")
        fb = format_repair_patch_feedback(patch)
        self.assertIn("已回滚", fb)
        self.assertIn("完整独立", fb)
        self.assertIn(patch, fb)

    def test_long_patch_truncated_and_empty_patch_blank(self):
        fb = format_repair_patch_feedback("x" * 9000, limit=4000)
        self.assertIn("截断", fb)
        self.assertLess(len(fb), 4500)
        self.assertEqual(format_repair_patch_feedback(""), "")
        self.assertEqual(format_repair_patch_feedback(None), "")


if __name__ == "__main__":
    unittest.main()
