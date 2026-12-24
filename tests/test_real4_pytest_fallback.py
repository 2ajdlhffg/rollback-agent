"""real4 pytest 缺失降级 + 证据不足不扩候选单测（2026-12-23）。

real4 parse 仓带 [tool.pytest] 标记，服务器没装 pytest：
旧逻辑 `python -m pytest` 崩溃 -> 回归门 sufficient=False ->
triggered 扩到 3 候选、43155 token，隐藏验收过了仍被回归门拦。
定版两条：
1. pytest 缺失降级 function runner（标准库逐个调用 test_*，
   pytest.raises/parametrize 最小 shim），回归门拿真跑证据；
2. 回归证据不足（sufficient=False）不扩候选——环境问题换补丁
   修不好，只白烧 token。
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rollback_agent.executor import Executor, TestRunner
from rollback_agent.gates import evaluate_regression, should_expand
from rollback_agent.repomapper import RepoMapper

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REAL4 = os.path.join(ROOT, "fixtures", "eval", "real4_parse_uppercase",
                     "repo")
NORMAL = {"level": "normal", "reasons": []}
_NO_PYTEST = mock.patch(
    "rollback_agent.repomapper.importlib.util.find_spec",
    return_value=None)


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _pytest_repo(d):
    _write(os.path.join(d, "pyproject.toml"),
           "[tool.pytest.ini_options]\ntestpaths = ['tests']\n")
    _write(os.path.join(d, "mod.py"), "def add(a, b):\n    return a + b\n")
    _write(os.path.join(d, "tests", "test_mod.py"), '''
import pytest
from mod import add


@pytest.mark.parametrize("a,b,expected", [(1, 2, 3), (2, 3, 5), (0, 0, 0)])
def test_add(a, b, expected):
    assert add(a, b) == expected


def test_raises():
    with pytest.raises(ValueError):
        raise ValueError("boom")
''')


class TestPytestMissingFallback(unittest.TestCase):
    def test_entry_degrades_to_function_runner(self):
        with tempfile.TemporaryDirectory() as d:
            _pytest_repo(d)
            with _NO_PYTEST:
                entry = RepoMapper(d).scan().test_entry()
            self.assertTrue(entry[1].endswith("function_runner.py"), entry)
            result = TestRunner(d, entry).run_tests()
            self.assertEqual(result["runner"], "function")
            self.assertEqual(result["exit_code"], 0, result["output"])
            # parametrize 展开 3 例 + raises 1 例
            self.assertEqual(result["test_count"], 4, result["output"])
            self.assertEqual(result["failures"], [])
            gate = evaluate_regression(result, result)
            self.assertTrue(gate["sufficient"], gate)
            self.assertTrue(gate["passed"], gate)

    def test_real4_baseline_runs_47_without_pytest(self):
        with _NO_PYTEST:
            entry = RepoMapper(REAL4).scan().test_entry()
        self.assertTrue(entry[1].endswith("function_runner.py"), entry)
        result = TestRunner(REAL4, entry).run_tests()
        self.assertEqual(result["exit_code"], 0, result["output"][-2000:])
        self.assertEqual(result["test_count"], 47, result["output"])
        self.assertEqual(result["failures"], [])

    def test_runtime_missing_pytest_falls_back(self):
        # 入口探测时以为有 pytest、子进程却报缺失：运行时兜底重跑
        with tempfile.TemporaryDirectory() as d:
            _pytest_repo(d)
            runner = TestRunner(
                d, [sys.executable, "-m", "pytest", "-q", "tests"])
            real_executor = Executor(d)

            class FakeExecutor:
                def __init__(self):
                    self.calls = 0

                def run(self, argv, timeout=300):
                    self.calls += 1
                    if self.calls == 1:
                        return {"argv": argv, "exit_code": 1, "stdout": "",
                                "stderr": "No module named pytest",
                                "truncated": False, "seconds": 0.01,
                                "blocked": False}
                    return real_executor.run(argv, timeout=timeout)

            runner.executor = FakeExecutor()
            result = runner.run_tests()
            self.assertEqual(result["runner"], "function_fallback")
            self.assertIn("降级 function runner", result["output"])
            self.assertEqual(result["test_count"], 4, result["output"])
            self.assertEqual(result["exit_code"], 0, result["output"])

    def test_failures_errors_and_import_error_are_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "tests", "test_mix.py"), '''
import unittest


def test_ok():
    assert True


def test_fail():
    assert 1 == 2


def test_error():
    raise RuntimeError("x")


def test_skip():
    raise unittest.SkipTest("later")
''')
            _write(os.path.join(d, "tests", "test_bad.py"),
                   "import nonexistent_module_xyz_123\n")
            runner = os.path.join(ROOT, "rollback_agent",
                                  "function_runner.py")
            result = TestRunner(
                d, [sys.executable, runner, "tests"]).run_tests()
            self.assertEqual(result["exit_code"], 1, result["output"])
            # ok/fail/error/import 各 1，skip 不计入实际运行数
            self.assertEqual(result["test_count"], 4, result["output"])
            self.assertEqual(len(result["failures"]), 3, result["output"])
            gate = evaluate_regression(result, result)
            self.assertTrue(gate["sufficient"], gate)
            self.assertTrue(gate["passed"], gate)  # 同失败集无新增


def _rec(func=True, reg=False, sufficient=None, contract=False):
    gate = {"passed": func, "reason": ""}
    if contract:
        gate["contract_checks"] = {
            "examples": [{"name": "f", "args": [1], "expected": 2,
                          "got": "3", "ok": False}]}
    regression = {"passed": reg, "new_failures": []}
    if sufficient is not None:
        regression["sufficient"] = sufficient
    return {"index": 1, "applied": True, "files_changed": ["a.py"],
            "diff_lines": 5, "functional_gate": gate,
            "regression_gate": regression, "static_check": {"ok": True}}


class TestInsufficientEvidenceNoExpand(unittest.TestCase):
    def test_regression_insufficient_blocks_expand_despite_budget(self):
        d = should_expand(NORMAL, _rec(sufficient=False), headroom=0.9,
                          already=1, cap=3)
        self.assertFalse(d["expand"])
        self.assertIn("regression_evidence_insufficient", d["triggers"])
        self.assertIn("证据不足", d["reason"])

    def test_repair_expand_also_blocked_by_insufficient_regression(self):
        d = should_expand(
            NORMAL, _rec(func=False, sufficient=False, contract=True),
            headroom=0.9, already=1, cap=3)
        self.assertFalse(d["expand"])

    def test_sufficient_regression_failure_still_expands(self):
        # 证据充足且真有回归失败：投机扩照常（对照组）
        d = should_expand(NORMAL, _rec(sufficient=True), headroom=0.9,
                          already=1, cap=3)
        self.assertTrue(d["expand"])

    def test_legacy_record_without_sufficient_unchanged(self):
        d = should_expand(NORMAL, _rec(func=False), headroom=0.9,
                          already=1, cap=3)
        self.assertTrue(d["expand"])


if __name__ == "__main__":
    unittest.main()
