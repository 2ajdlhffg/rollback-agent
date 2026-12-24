"""12-24 服务器诊断三修复单测。

1. addopts --cov* 剥离（real4 baseline pytest exit4 -> 回归证据不足）；
2. 空补丁/恒等编辑编辑层判无效反馈重试（real4 模型交 0 行 diff）；
3. function_runner shim 无条件遮蔽真 pytest（服务器 238/240：
   parametrize 走真装饰器不写 __parametrize__ 被裸调用）。
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rollback_agent.editor import Editor, EditRejected
from rollback_agent.executor import TestRunner
from rollback_agent.repomapper import (RepoMapper, pytest_addopts_override,
                                       strip_cov_addopts)

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REAL4 = os.path.join(ROOT, "fixtures", "eval", "real4_parse_uppercase",
                     "repo")


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class TestStripCovAddopts(unittest.TestCase):
    def test_real4_addopts_keeps_doctest_strips_cov(self):
        tokens = ("--cov=parse --cov-report=term-missing --cov-append "
                  "--cov-branch --doctest-modules "
                  "--doctest-glob=README.rst").split()
        kept, stripped = strip_cov_addopts(tokens)
        self.assertEqual(kept, ["--doctest-modules",
                                "--doctest-glob=README.rst"])
        self.assertEqual(stripped, 4)

    def test_space_value_forms_stripped_with_value(self):
        kept, stripped = strip_cov_addopts(
            ["--cov", "parse", "--cov-report", "term-missing",
             "--cov-fail-under", "80", "--no-cov", "-q"])
        self.assertEqual(kept, ["-q"])
        self.assertEqual(stripped, 4)

    def test_no_cov_untouched(self):
        kept, stripped = strip_cov_addopts(["-q", "--strict-markers"])
        self.assertEqual(kept, ["-q", "--strict-markers"])
        self.assertEqual(stripped, 0)

    def test_override_on_real4_fixture(self):
        override = pytest_addopts_override(REAL4)
        self.assertEqual(override[0], "-o")
        self.assertTrue(override[1].startswith("addopts="), override)
        self.assertNotIn("--cov", override[1])
        self.assertIn("--doctest-modules", override[1])

    def test_override_pytest_ini_and_no_cov_repo(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "pytest.ini"),
                   "[pytest]\naddopts = --cov=mod -ra\n")
            override = pytest_addopts_override(d)
            self.assertEqual(override, ["-o", "addopts=-ra"])
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "pyproject.toml"),
                   "[tool.pytest.ini_options]\naddopts = '-ra'\n")
            self.assertEqual(pytest_addopts_override(d), [])
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(pytest_addopts_override(d), [])

    def test_entry_injects_override_when_pytest_present(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "pyproject.toml"),
                   "[tool.pytest.ini_options]\n"
                   "addopts = '--cov=mod --doctest-modules'\n")
            _write(os.path.join(d, "tests", "test_m.py"),
                   "def test_ok():\n    assert True\n")
            with mock.patch(
                    "rollback_agent.repomapper.importlib.util.find_spec",
                    return_value=object()):
                entry = RepoMapper(d).scan().test_entry()
            self.assertEqual(entry[1:3], ["-m", "pytest"])
            self.assertIn("-o", entry)
            addopts = entry[entry.index("-o") + 1]
            self.assertNotIn("--cov", addopts)
            self.assertIn("--doctest-modules", addopts)
            self.assertEqual(entry[-1], "tests")


class _FakeExecutor:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def run(self, argv, timeout=300):
        self.calls.append(list(argv))
        return self.results.pop(0)


def _res(exit_code, stdout="", stderr=""):
    return {"argv": [], "exit_code": exit_code, "stdout": stdout,
            "stderr": stderr, "truncated": False, "seconds": 0.01,
            "blocked": False}


class TestExecutorCovRetry(unittest.TestCase):
    def test_exit4_cov_unrecognized_retries_stripped(self):
        runner = TestRunner("/tmp", [sys.executable, "-m", "pytest", "-q",
                                     "-o", "addopts=--doctest-modules",
                                     "tests"])
        runner.executor = _FakeExecutor([
            _res(4, stderr="error: unrecognized arguments: --cov=parse"),
            _res(0, stdout="4 passed in 0.10s"),
        ])
        result = runner.run_tests()
        self.assertEqual(result["runner"], "pytest")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["test_count"], 4)
        self.assertIn("剥离后重跑", result["output"])
        retry_argv = runner.executor.calls[1]
        self.assertIn("addopts=", retry_argv)
        self.assertNotIn("addopts=--doctest-modules", retry_argv)
        self.assertIn("tests", retry_argv)

    def test_exit4_other_unrecognized_no_retry(self):
        runner = TestRunner("/tmp", [sys.executable, "-m", "pytest", "-q",
                                     "tests"])
        runner.executor = _FakeExecutor([
            _res(4, stderr="error: unrecognized arguments: --bogus"),
        ])
        result = runner.run_tests()
        self.assertEqual(result["exit_code"], 4)
        self.assertEqual(len(runner.executor.calls), 1)

    def test_missing_pytest_fallback_targets_skip_o_value(self):
        runner = TestRunner("/tmp", [sys.executable, "-m", "pytest", "-q",
                                     "-o", "addopts=--doctest-modules",
                                     "tests"])
        runner.executor = _FakeExecutor([
            _res(1, stderr="No module named pytest"),
            _res(0, stdout="Ran 4 tests in 0.01s\nOK"),
        ])
        result = runner.run_tests()
        self.assertEqual(result["runner"], "function_fallback")
        fallback_argv = runner.executor.calls[1]
        self.assertTrue(fallback_argv[1].endswith("function_runner.py"))
        self.assertEqual(fallback_argv[2:], ["tests"])


class TestIdentityEditRejected(unittest.TestCase):
    def _repo(self, d):
        _write(os.path.join(d, "mod.py"),
               "def parse(s):\n    return s\n")

    def test_identity_search_replace_rejected_with_feedback(self):
        with tempfile.TemporaryDirectory() as d:
            self._repo(d)
            ed = Editor(d)
            with self.assertRaises(EditRejected) as cm:
                ed.apply_block({"path": "mod.py",
                                "search": "    return s",
                                "replace": "    return s"})
            self.assertIn("恒等编辑", cm.exception.reason)
            self.assertIn("重新调用 edit", cm.exception.feedback())
            self.assertEqual(ed.applied, [])
            with open(os.path.join(d, "mod.py")) as f:
                self.assertEqual(f.read(),
                                 "def parse(s):\n    return s\n")

    def test_whole_file_identical_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            self._repo(d)
            with self.assertRaises(EditRejected) as cm:
                Editor(d).apply_block(
                    {"path": "mod.py", "search": "",
                     "replace": "def parse(s):\n    return s\n",
                     "whole": True})
            self.assertIn("空补丁", cm.exception.reason)

    def test_new_file_empty_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(EditRejected) as cm:
                Editor(d).apply_block({"path": "new.py", "search": "",
                                       "replace": "  \n"})
            self.assertIn("空补丁", cm.exception.reason)
            self.assertFalse(os.path.exists(os.path.join(d, "new.py")))

    def test_identity_block_rolls_back_sibling(self):
        with tempfile.TemporaryDirectory() as d:
            self._repo(d)
            patch = ("<<<<<<< SEARCH mod.py\n    return s\n=======\n"
                     "    return s.upper()\n>>>>>>> REPLACE\n"
                     "<<<<<<< SEARCH mod.py\ndef parse(s):\n=======\n"
                     "def parse(s):\n>>>>>>> REPLACE\n")
            with self.assertRaises(EditRejected):
                Editor(d).apply_patch(patch)
            with open(os.path.join(d, "mod.py")) as f:
                self.assertEqual(f.read(),
                                 "def parse(s):\n    return s\n")

    def test_legit_delete_and_real_edit_still_apply(self):
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "mod.py"), "x = 1\ny = 2\n")
            ed = Editor(d)
            rec = ed.apply_block({"path": "mod.py", "search": "y = 2",
                                  "replace": ""})
            self.assertIn("-y = 2", rec["diff"])
            rec = ed.apply_block({"path": "mod.py", "search": "x = 1",
                                  "replace": "x = 10"})
            self.assertIn("+x = 10", rec["diff"])


class TestShimShadowsRealPytest(unittest.TestCase):
    def test_parametrize_expands_with_real_pytest_present(self):
        # 模拟服务器：环境里有真 pytest（parametrize 不写
        # __parametrize__），function runner 必须遮蔽后仍展开 3 例。
        with tempfile.TemporaryDirectory() as d:
            _write(os.path.join(d, "pytest.py"), '''
class _Mark:
    def parametrize(self, *a, **kw):
        return lambda fn: fn  # 真 pytest 行为：不写 __parametrize__


mark = _Mark()


class raises:
    def __init__(self, expected, match=None):
        self.expected = expected

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return exc_type is not None and issubclass(exc_type,
                                                   self.expected)
''')
            _write(os.path.join(d, "mod.py"),
                   "def add(a, b):\n    return a + b\n")
            _write(os.path.join(d, "tests", "test_mod.py"), '''
import pytest
from mod import add


@pytest.mark.parametrize("a,b,expected", [(1, 2, 3), (2, 3, 5),
                                          (0, 0, 0)])
def test_add(a, b, expected):
    assert add(a, b) == expected


def test_raises():
    with pytest.raises(ValueError):
        raise ValueError("boom")
''')
            runner = os.path.join(ROOT, "rollback_agent",
                                  "function_runner.py")
            result = TestRunner(d, [sys.executable, runner, "tests"],
                                env_extra={"PYTHONPATH": d}).run_tests()
            self.assertEqual(result["exit_code"], 0, result["output"])
            self.assertEqual(result["test_count"], 4, result["output"])
            self.assertEqual(result["failures"], [])
            self.assertIn("遮蔽真 pytest", result["output"])


if __name__ == "__main__":
    unittest.main()
