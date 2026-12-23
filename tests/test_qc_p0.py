"""QC P0 回归测试（2026-12-23）：双门假过通道逐条钉死。

P0-1 回归门空转 / P0-2 功能门假过 / P0-4 mock 默认 /
P0-3 tests-after 真实输出 / P0-5 单次调用预算硬上限 / P0-6 异常兜底。
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rollback_agent.budget import BudgetExhausted, BudgetGovernor
from rollback_agent.executor import parse_failures, parse_test_count
from rollback_agent.gates import (collect_symbol_index, evaluate_regression,
                                  probe_functional)
from rollback_agent.ledger import EvidenceLedger
from rollback_agent.repomapper import RepoMapper

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TOY = os.path.join(ROOT, "fixtures", "toy_repo")
OK = {"ran": True, "exit_code": 0, "failures": [], "test_count": 5}


class TestP01RegressionGate(unittest.TestCase):
    def test_pytest_failure_formats_parsed(self):
        out = ("FAILED tests/test_a.py::test_b - AssertionError\n"
               "tests/test_c.py::test_d ERROR [ 50%]\n"
               "ERROR tests/test_e.py::test_f\n")
        self.assertEqual(parse_failures(out),
                         ["tests/test_a.py::test_b",
                          "tests/test_c.py::test_d",
                          "tests/test_e.py::test_f"])

    def test_test_count_parsed(self):
        self.assertEqual(parse_test_count("Ran 12 tests in 0.1s\nOK"), 12)
        self.assertEqual(
            parse_test_count("== 2 failed, 10 passed in 1.2s =="), 12)
        self.assertEqual(parse_test_count("Ran 0 tests in 0.0s"), 0)
        self.assertIsNone(parse_test_count("ModuleNotFoundError: x"))

    def test_no_entry_no_fake_pass(self):
        g = evaluate_regression(
            {"ran": False, "exit_code": None, "failures": [],
             "test_count": None}, OK)
        self.assertFalse(g["passed"])
        self.assertFalse(g["sufficient"])

    def test_crash_and_zero_tests_no_fake_pass(self):
        crash = {"ran": True, "exit_code": 1, "failures": [],
                 "test_count": None}
        self.assertFalse(evaluate_regression(OK, crash)["passed"])
        zero = {"ran": True, "exit_code": 0, "failures": [], "test_count": 0}
        self.assertFalse(evaluate_regression(OK, zero)["passed"])
        self.assertFalse(evaluate_regression(zero, zero)["passed"])

    def test_historical_failures_consistent(self):
        hist = {"ran": True, "exit_code": 1, "failures": ["t1"],
                "test_count": 5}
        self.assertTrue(evaluate_regression(hist, hist)["passed"])
        worse = dict(hist, failures=["t1", "t2"])
        self.assertFalse(evaluate_regression(hist, worse)["passed"])

    def test_src_layout_test_entry(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "src", "pkg", "tests"))
            for rel in ("src/pkg/__init__.py", "src/pkg/tests/__init__.py",
                        "src/pkg/tests/test_m.py"):
                with open(os.path.join(d, rel), "w") as f:
                    f.write("import unittest\n")
            mapper = RepoMapper(d).scan()
            entry = mapper.test_entry()
            self.assertIn("src/pkg/tests", entry)
            self.assertIn("src", entry)  # -t src
            self.assertEqual(entry[0], sys.executable)
            self.assertTrue(mapper.test_env()["PYTHONPATH"].endswith("src"))


class TestP02FunctionalGate(unittest.TestCase):
    def _repo(self, d, files):
        for rel, text in files.items():
            path = os.path.join(d, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(text)

    def test_symbol_only_in_test_file_fails(self):
        with tempfile.TemporaryDirectory() as d:
            self._repo(d, {"test_x.py": "def truncate(t):\n    return t\n"})
            r = probe_functional(d, ["truncate"], ["test_x.py"],
                                 signatures=["truncate(text)"])
            self.assertFalse(r["passed"])

    def test_empty_patch_behavior_task_insufficient(self):
        with tempfile.TemporaryDirectory() as d:
            self._repo(d, {"pkg/__init__.py": "",
                           "pkg/m.py": "def truncate(t, limit=20):\n"
                                       "    return t[:limit]\n"})
            base = collect_symbol_index(d)
            r = probe_functional(d, ["truncate"], [],
                                 signatures=["truncate(text, limit=20)"],
                                 baseline_index=base)
            self.assertFalse(r["passed"])
            self.assertFalse(r["sufficient"])
            # 注释触碰：changed_files 声称改了但 AST 未变，不算 modified
            self._repo(d, {"pkg/m.py": "# comment\n"
                                       "def truncate(t, limit=20):\n"
                                       "    return t[:limit]\n"})
            r_touch = probe_functional(
                d, ["truncate"], ["pkg/m.py"],
                signatures=["truncate(text, limit=20)"],
                baseline_index=base)
            self.assertFalse(r_touch["passed"], r_touch)
            # 真改函数体 AST：modified 证据成立
            self._repo(d, {"pkg/m.py": "def truncate(t, limit=20):\n"
                                       "    return t[:max(0, limit)]\n"})
            r2 = probe_functional(d, ["truncate"], ["pkg/m.py"],
                                  signatures=["truncate(text, limit=20)"],
                                  baseline_index=base)
            self.assertTrue(r2["passed"], r2)

    def test_new_symbol_passes_and_signature_checked(self):
        with tempfile.TemporaryDirectory() as d:
            self._repo(d, {"pkg/__init__.py": "",
                           "pkg/m.py": "def slugify(t):\n    return t\n"})
            base = collect_symbol_index(d)
            self._repo(d, {"pkg/m.py": "def slugify(t):\n    return t\n\n"
                                       "def truncate(t, limit=20):\n"
                                       "    return t[:limit]\n"})
            r = probe_functional(d, ["truncate"], ["pkg/m.py"],
                                 signatures=["truncate(text, limit=20)"],
                                 baseline_index=base)
            self.assertTrue(r["passed"], r)
            self.assertEqual(r["checks"][0]["evidence"], "new")
            bad = probe_functional(d, ["truncate"], ["pkg/m.py"],
                                   signatures=["truncate(text, max_len=20)"],
                                   baseline_index=base)
            self.assertFalse(bad["passed"])


class TestP04MockExplicit(unittest.TestCase):
    def test_no_model_no_endpoint_exit_5(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "out")
            env = {k: v for k, v in os.environ.items()
                   if k != "AGENT_MODEL_ENDPOINT"}
            proc = subprocess.run(
                [sys.executable, os.path.join(ROOT, "agent"), "run",
                 "--repo", TOY, "--task", os.path.join(TOY, "TASK.md"),
                 "--out", out],
                capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 5, proc.stdout + proc.stderr)
            summary = json.load(open(os.path.join(out, "summary.json")))
            self.assertEqual(summary["status"], "env_error")


class TestP03FinalRecheck(unittest.TestCase):
    def test_tests_after_is_real_output(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "out")
            proc = subprocess.run(
                [sys.executable, os.path.join(ROOT, "agent"), "run",
                 "--repo", TOY, "--task", os.path.join(TOY, "TASK.md"),
                 "--out", out, "--model", "mock"],
                capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            after = open(os.path.join(out, "logs", "tests-after.txt")).read()
            self.assertIn("Ran 2 tests", after)
            self.assertNotIn("selected candidate", after)
            summary = json.load(open(os.path.join(out, "summary.json")))
            recheck = summary["gates"]["final_recheck"]
            self.assertTrue(recheck["consistent_with_candidate"])
            self.assertTrue(recheck["regression"]["passed"])
            self.assertTrue(summary["model"]["mock"])


class TestP05BudgetHardCap(unittest.TestCase):
    def test_single_call_max_tokens_and_timeout_capped(self):
        from rollback_agent.model import OpenAICompatibleModel
        model = OpenAICompatibleModel(endpoint="http://127.0.0.1:9",
                                      name="m", timeout=300)
        budget = BudgetGovernor(max_tokens=1000, max_calls=10, timeout=30)
        captured = {}

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({
                    "choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 10,
                              "completion_tokens": 5}}).encode()

        def fake_urlopen(req, timeout=None):
            captured["body"] = json.loads(req.data.decode())
            captured["timeout"] = timeout
            return FakeResp()

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            model.complete([{"role": "user", "content": "hi"}], budget)
        self.assertLessEqual(captured["body"]["max_tokens"], 1000)
        self.assertGreater(captured["body"]["max_tokens"], 0)
        self.assertLessEqual(captured["timeout"], 30)

    def test_prompt_alone_exhausts_budget(self):
        from rollback_agent.model import OpenAICompatibleModel
        model = OpenAICompatibleModel(endpoint="http://127.0.0.1:9",
                                      name="m")
        budget = BudgetGovernor(max_tokens=10, max_calls=10, timeout=30)
        with self.assertRaises(BudgetExhausted):
            model.complete([{"role": "user", "content": "x" * 400}], budget)


class TestP06ExceptionFallback(unittest.TestCase):
    def test_ledger_unserializable_payload(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "ledger.jsonl")
            led = EvidenceLedger(path)
            led.emit("error", {"bad": object()})
            led.close()
            row = json.loads(open(path).readline())
            self.assertIn("unserializable_payload_repr", row["payload"])

    def test_pipeline_unexpected_exception_env_error(self):
        from rollback_agent.model import MockModel
        from rollback_agent.pipeline import Pipeline
        with tempfile.TemporaryDirectory() as d:
            repo = os.path.join(d, "repo")
            os.makedirs(repo)
            with open(os.path.join(repo, "a.py"), "w") as f:
                f.write("x = 1\n")
            out = os.path.join(d, "out")
            pipe = Pipeline(repo, "给 `truncate(text)` 功能", out,
                            MockModel())
            with mock.patch("rollback_agent.pipeline.RepoMapper.scan",
                            side_effect=RuntimeError("boom")):
                summary = pipe.run()
            self.assertEqual(summary["status"], "env_error")
            self.assertEqual(summary["failure_class"], "environment")
            self.assertTrue(os.path.exists(os.path.join(out, "summary.json")))


if __name__ == "__main__":
    unittest.main()
