"""QC 验收残留假过回归测试（2026-12-23 路3 验收后修复）。

回归门测试数缩水/改测试/skipped/Ran 伪造、功能门 all_evidence/
注释触碰/桩冒烟、预算完成前复检/usage 零字段、tool_calls 重复 id/
dict 参数/list content/符号链接、CLI 退出码收敛。
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rollback_agent.budget import BudgetGovernor
from rollback_agent.editor import Editor, EditRejected
from rollback_agent.executor import parse_test_count
from rollback_agent.gates import (collect_symbol_index, evaluate_regression,
                                  probe_functional)
from rollback_agent.model import (MockModel, OpenAICompatibleModel,
                                  extract_patch_from_reply, sanitize_tools)
from rollback_agent.pipeline import Pipeline

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TOY = os.path.join(ROOT, "fixtures", "toy_repo")
OK = lambda n, f=None: {"ran": True, "exit_code": 0 if not f else 1,
                        "failures": f or [], "test_count": n}


def _repo(d, files):
    for rel, text in files.items():
        path = os.path.join(d, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)


class TestRegressionResidual(unittest.TestCase):
    def test_count_shrink_blocked(self):
        g = evaluate_regression(OK(100), OK(1))
        self.assertFalse(g["passed"])
        self.assertTrue(g["test_count_shrunk"])
        self.assertTrue(evaluate_regression(OK(5), OK(5))["passed"])
        self.assertTrue(evaluate_regression(OK(5), OK(6))["passed"])

    def test_changed_test_files_blocked(self):
        g = evaluate_regression(OK(5), OK(5),
                                changed_files=["tests/test_core.py"])
        self.assertFalse(g["passed"])
        self.assertEqual(g["test_files_changed"], ["tests/test_core.py"])

    def test_skipped_not_counted_and_last_ran(self):
        self.assertEqual(parse_test_count("== 5 skipped in 0.1s =="), 0)
        self.assertEqual(
            parse_test_count("== 3 passed, 2 skipped in 0.1s =="), 3)
        self.assertEqual(parse_test_count(
            "Ran 100 tests in 0.1s\nRan 1 test in 0.0s\nOK"), 1)
        self.assertEqual(parse_test_count(
            "Ran 5 tests in 0.1s\n\nOK (skipped=5)"), 0)

    def test_editor_rejects_test_files_and_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            _repo(d, {"pkg/m.py": "x = 1\n", "tests/test_m.py": "y = 1\n"})
            ed = Editor(d)
            with self.assertRaises(EditRejected):
                ed.apply_patch("<<<<<<< SEARCH tests/test_m.py\n"
                               "y = 1\n=======\ny = 2\n>>>>>>> REPLACE\n")
            outside = os.path.join(d, "..", "outside_qc.txt")
            with open(outside, "w") as fh:
                fh.write("secret\n")
            try:
                os.symlink(os.path.abspath(outside),
                           os.path.join(d, "pkg", "link.py"))
                with self.assertRaises(EditRejected):
                    ed.apply_patch("<<<<<<< SEARCH pkg/link.py\n"
                                   "secret\n=======\npwned\n"
                                   ">>>>>>> REPLACE\n")
            finally:
                os.remove(outside)


class TestFunctionalResidual(unittest.TestCase):
    def test_all_evidence_not_any(self):
        with tempfile.TemporaryDirectory() as d:
            _repo(d, {"pkg/__init__.py": "",
                      "pkg/m.py": "def truncate(t, limit=20):\n"
                                  "    return 'WRONG'\n"})
            base = collect_symbol_index(d)
            _repo(d, {"pkg/n.py": "def brand_new(x):\n    return x * 2\n"})
            r = probe_functional(
                d, ["brand_new", "truncate"], ["pkg/n.py"],
                signatures=["brand_new(n)", "truncate(text, limit=20)"],
                baseline_index=base)
            self.assertFalse(r["passed"], r)

    def test_stub_smoke_call_blocked(self):
        for body in ("return ''", "return None"):
            with tempfile.TemporaryDirectory() as d:
                _repo(d, {"pkg/__init__.py": "",
                          "pkg/m.py": f"def truncate(t, limit=20):\n"
                                      f"    {body}\n"})
                r = probe_functional(
                    d, ["truncate"], ["pkg/m.py"],
                    signatures=["truncate(text, limit=20)"],
                    baseline_index={"defined": {}, "modules": {}})
                self.assertFalse(r["passed"], (body, r))
                self.assertEqual(
                    r["checks"][0]["smoke_call"]["verdict"], "fail")

    def test_kwargs_stub_and_duplicate_def_blocked(self):
        with tempfile.TemporaryDirectory() as d:
            _repo(d, {"pkg/__init__.py": "",
                      "pkg/m.py": "def truncate(*args, **kwargs):\n"
                                  "    return ''\n"})
            r = probe_functional(d, ["truncate"], ["pkg/m.py"],
                                 signatures=["truncate(text, limit=20)"],
                                 baseline_index={"defined": {}, "modules": {}})
            self.assertFalse(r["passed"], r)
        with tempfile.TemporaryDirectory() as d:
            _repo(d, {"pkg/__init__.py": "",
                      "pkg/m.py": "def truncate(t, limit=20):\n"
                                  "    return t[:limit]\n"
                                  "def truncate(t):\n    return t\n"})
            r = probe_functional(d, ["truncate"], ["pkg/m.py"],
                                 signatures=["truncate(text, limit=20)"],
                                 baseline_index={"defined": {}, "modules": {}})
            self.assertFalse(r["passed"], r)

    def test_examples_and_helper_not_landing(self):
        with tempfile.TemporaryDirectory() as d:
            _repo(d, {"examples/demo.py": "def truncate(t, limit=20):\n"
                                          "    return t[:limit]\n",
                      "tests_helper.py": "def truncate(t, limit=20):\n"
                                         "    return t[:limit]\n",
                      "pkg/__init__.py": "", "pkg/m.py": "x = 1\n"})
            r = probe_functional(d, ["truncate"], ["examples/demo.py"],
                                 signatures=["truncate(text, limit=20)"],
                                 baseline_index={"defined": {}, "modules": {}})
            self.assertFalse(r["passed"], r)

    def test_real_impl_smoke_ok(self):
        with tempfile.TemporaryDirectory() as d:
            _repo(d, {"pkg/__init__.py": "",
                      "pkg/m.py": "def truncate(t, limit=20):\n"
                                  "    return t[:limit]\n"})
            r = probe_functional(d, ["truncate"], ["pkg/m.py"],
                                 signatures=["truncate(text, limit=20)"],
                                 baseline_index={"defined": {}, "modules": {}})
            self.assertTrue(r["passed"], r)
            self.assertEqual(r["checks"][0]["smoke_call"]["verdict"], "ok")


class TestBudgetResidual(unittest.TestCase):
    def test_mock_over_budget_not_completed(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "out")
            budget = BudgetGovernor(max_tokens=1, max_calls=60, timeout=600)
            task = open(os.path.join(TOY, "TASK.md")).read()
            summary = Pipeline(TOY, task, out, MockModel(), budget).run()
            self.assertEqual(summary["status"], "budget_exhausted", summary)
            self.assertEqual(summary["failure_class"], "budget_exhausted")

    def test_usage_zero_fields_estimated(self):
        model = OpenAICompatibleModel(endpoint="http://127.0.0.1:9",
                                      name="m")
        budget = BudgetGovernor(max_tokens=100000, max_calls=10, timeout=60)

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({
                    "choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 0}}).encode()

        with mock.patch("urllib.request.urlopen",
                        lambda req, timeout=None: FakeResp()):
            reply = model.complete([{"role": "user", "content": "hi"}],
                                   budget)
        self.assertTrue(reply["usage_estimated"])
        self.assertGreater(budget.prompt_tokens, 0)
        self.assertGreater(budget.completion_tokens, 0)

    def test_http_error_counts_as_call(self):
        import urllib.error
        model = OpenAICompatibleModel(endpoint="http://127.0.0.1:9",
                                      name="m")
        budget = BudgetGovernor(max_tokens=100000, max_calls=10, timeout=60)

        def boom(req, timeout=None):
            raise urllib.error.HTTPError(
                req.full_url, 502, "bad", None,
                __import__("io").BytesIO(b"upstream error"))

        with mock.patch("urllib.request.urlopen", boom):
            with self.assertRaises(ConnectionError):
                model.complete([{"role": "user", "content": "hi"}], budget)
        self.assertEqual(budget.model_calls, 1)


class TestToolCallsResidual(unittest.TestCase):
    def test_dict_arguments_and_list_content(self):
        # dict 形态 arguments 兼容；不可解析的 patch 不再原样透传
        # （会直接在 Editor 被拒），须是真补丁才返回
        block = "<<<<<<< SEARCH a.py\nx=1\n=======\nx=2\n>>>>>>> REPLACE"
        patch, mode = extract_patch_from_reply({
            "content": [{"type": "text", "text": ""}],
            "tool_calls": [{"id": "c1", "function": {
                "name": "edit", "arguments": {"patch": block}}}]})
        self.assertEqual((patch, mode), (block, "native"))

    def test_sanitize_preserves_strict_param_name(self):
        clean, _ = sanitize_tools([{
            "type": "function", "function": {
                "name": "f", "strict": True,
                "parameters": {"type": "object", "properties": {
                    "strict": {"type": "boolean"}}}}}])
        fn = clean[0]["function"]
        self.assertNotIn("strict", fn)
        self.assertIn("strict", fn["parameters"]["properties"])

    def test_duplicate_id_batch_retried_not_env_error(self):
        patch = ("<<<<<<< SEARCH textkit/core.py\ndef slugify(text):\n"
                 "=======\ndef truncate(text, limit=20, ellipsis='…'):\n"
                 "    if limit <= 0:\n        raise ValueError('x')\n"
                 "    return text[:limit]\n\n\ndef slugify(text):\n"
                 ">>>>>>> REPLACE\n")

        class DupThenGood:
            name = "fake"
            mode = "native"
            supports_tools = True

            def __init__(self):
                self.calls = 0

            def complete(self, messages, budget, tools=None,
                         tool_choice=None):
                budget.check()
                budget.record_call(10, 10, estimated=True)
                self.calls += 1
                if self.calls == 1:
                    call = {"id": "dup", "type": "function", "function": {
                        "name": "read_file",
                        "arguments": json.dumps({"path": "textkit/core.py"})}}
                    return {"content": "", "finish_reason": "tool_calls",
                            "tool_calls": [dict(call), dict(call)]}
                return {"content": "", "finish_reason": "tool_calls",
                        "tool_calls": [{"id": "c2", "type": "function",
                                        "function": {
                                            "name": "edit",
                                            "arguments": json.dumps(
                                                {"patch": patch})}}]}

        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "out")
            task = open(os.path.join(TOY, "TASK.md")).read()
            summary = Pipeline(TOY, task, out, DupThenGood()).run()
            self.assertNotEqual(summary["status"], "env_error", summary)

    def test_read_file_symlink_escape_blocked(self):
        with tempfile.TemporaryDirectory() as d:
            repo = os.path.join(d, "repo")
            _repo(repo, {"pkg/m.py": "x = 1\n"})
            outside = os.path.join(d, "secret.txt")
            with open(outside, "w") as fh:
                fh.write("TOPSECRET\n")
            os.symlink(outside, os.path.join(repo, "pkg", "link.txt"))
            pipe = Pipeline(repo, "task", os.path.join(d, "out"),
                            MockModel())
            pipe.work_repo = repo
            result = pipe._execute_read_file({"path": "pkg/link.txt"})
            self.assertIn("符号链接逃逸", result)
            self.assertNotIn("TOPSECRET", result)


class TestCliResidual(unittest.TestCase):
    def _run_cli(self, args):
        return subprocess.run(
            [sys.executable, os.path.join(ROOT, "agent"), "run"] + args,
            capture_output=True, text=True)

    def test_out_is_file_exit_2(self):
        with tempfile.TemporaryDirectory() as d:
            out_file = os.path.join(d, "out")
            open(out_file, "w").write("x")
            proc = self._run_cli(["--repo", TOY, "--task",
                                  os.path.join(TOY, "TASK.md"),
                                  "--out", out_file, "--model", "mock"])
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)

    def test_task_non_utf8_exit_2(self):
        with tempfile.TemporaryDirectory() as d:
            task = os.path.join(d, "task.md")
            with open(task, "wb") as fh:
                fh.write(b"\xff\xfe\x00bad")
            proc = self._run_cli(["--repo", TOY, "--task", task,
                                  "--out", os.path.join(d, "out"),
                                  "--model", "mock"])
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)

    def test_negative_budget_exit_2(self):
        with tempfile.TemporaryDirectory() as d:
            proc = self._run_cli(["--repo", TOY, "--task",
                                  os.path.join(TOY, "TASK.md"),
                                  "--out", os.path.join(d, "out"),
                                  "--model", "mock", "--max-tokens", "-5"])
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
