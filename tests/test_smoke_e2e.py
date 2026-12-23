"""冒烟端到端：mock 模型驱动玩具仓库全闭环 + 隐藏验收独立判分。
只证明管道通，不证明模型能力。"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TOY = os.path.join(ROOT, "fixtures", "toy_repo")
HIDDEN = os.path.join(ROOT, "fixtures", "hidden", "test_acceptance_truncate.py")


class TestSmokeE2E(unittest.TestCase):
    def test_mock_closed_loop_and_hidden_acceptance(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "out")
            proc = subprocess.run(
                [sys.executable, os.path.join(ROOT, "agent"), "run",
                 "--repo", TOY, "--task", os.path.join(TOY, "TASK.md"),
                 "--out", out, "--model", "mock"],
                capture_output=True, text=True, stdin=subprocess.DEVNULL)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            summary = json.load(open(os.path.join(out, "summary.json")))
            self.assertEqual(summary["status"], "completed")
            self.assertEqual(summary["tests"]["new_failures"], [])
            self.assertEqual(summary["interventions"], 0)
            self.assertIn("textkit/core.py", summary["changes"]["files_changed"])

            for name in ("report.md", "changes.patch", "ledger.jsonl", "budget.json",
                         os.path.join("logs", "tests-baseline.txt"),
                         os.path.join("logs", "tests-after.txt")):
                self.assertTrue(os.path.exists(os.path.join(out, name)), name)
            self.assertIn("def truncate", open(os.path.join(out, "changes.patch")).read())

            rows = [json.loads(x) for x in open(os.path.join(out, "ledger.jsonl"))]
            self.assertEqual([r["seq"] for r in rows], list(range(1, len(rows) + 1)))
            types = {r["type"] for r in rows}
            self.assertTrue({"plan", "retrieve", "edit", "test", "model_call", "budget"} <= types)

            # 原仓库未被污染
            self.assertNotIn("def truncate",
                             open(os.path.join(TOY, "textkit", "core.py")).read())

            # 隐藏验收在产出副本上独立判分
            acc = subprocess.run([sys.executable, HIDDEN, os.path.join(out, "repo")],
                                 capture_output=True, text=True)
            self.assertEqual(acc.returncode, 0, acc.stdout + acc.stderr)

    def test_param_error_exit_code_2(self):
        proc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "agent"), "run",
             "--repo", "/nonexistent", "--task-text", "x", "--out", "/tmp/agent-out-x"],
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)

    def test_budget_exhausted_exit_code_3_keeps_artifacts(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "out")
            proc = subprocess.run(
                [sys.executable, os.path.join(ROOT, "agent"), "run",
                 "--repo", TOY, "--task", os.path.join(TOY, "TASK.md"),
                 "--out", out, "--model", "mock", "--max-calls", "0"],
                capture_output=True, text=True)
            self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
            self.assertEqual(json.load(open(os.path.join(out, "summary.json")))["status"],
                             "budget_exhausted")
            self.assertTrue(os.path.exists(os.path.join(out, "summary.json")))
            self.assertTrue(os.path.exists(os.path.join(out, "ledger.jsonl")))


if __name__ == "__main__":
    unittest.main()
