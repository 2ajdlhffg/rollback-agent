import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rollback_agent.budget import BudgetExhausted, BudgetGovernor
from rollback_agent.editor import Editor, EditRejected, parse_patch
from rollback_agent.ledger import EvidenceLedger
from rollback_agent.model import extract_patch_from_reply
from rollback_agent.repomapper import RepoMapper

PATCH = """<<<<<<< SEARCH a.py
x = 1
=======
x = 2
>>>>>>> REPLACE
"""


class TestEditor(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        with open(os.path.join(self.dir, "a.py"), "w") as f:
            f.write("x = 1\n")

    def test_apply_and_rollback(self):
        ed = Editor(self.dir)
        ed.apply_patch(PATCH)
        self.assertEqual(open(os.path.join(self.dir, "a.py")).read(), "x = 2\n")
        ed.rollback_to(0)
        self.assertEqual(open(os.path.join(self.dir, "a.py")).read(), "x = 1\n")

    def test_syntax_guard_rejects_and_keeps_original(self):
        ed = Editor(self.dir)
        bad = PATCH.replace("x = 2", "x = (")
        with self.assertRaises(EditRejected) as cm:
            ed.apply_patch(bad)
        self.assertIn("语法检查失败", cm.exception.reason)
        self.assertEqual(open(os.path.join(self.dir, "a.py")).read(), "x = 1\n")
        self.assertIn("尝试的diff", cm.exception.feedback())

    def test_unmatched_and_nonunique_rejected(self):
        ed = Editor(self.dir)
        with self.assertRaises(EditRejected):
            ed.apply_patch(PATCH.replace("x = 1", "y = 9"))
        with open(os.path.join(self.dir, "a.py"), "w") as f:
            f.write("x = 1\nx = 1\n")
        with self.assertRaises(EditRejected):
            ed.apply_patch(PATCH)

    def test_create_file_and_path_escape(self):
        ed = Editor(self.dir)
        ed.apply_patch("<<<<<<< SEARCH b.py\n=======\ny = 3\n>>>>>>> REPLACE\n")
        self.assertTrue(os.path.exists(os.path.join(self.dir, "b.py")))
        with self.assertRaises(EditRejected):
            ed.apply_patch("<<<<<<< SEARCH ../evil.py\n=======\ny = 3\n>>>>>>> REPLACE\n")

    def test_parse_patch(self):
        blocks = parse_patch(PATCH)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["path"], "a.py")


class TestLedgerBudget(unittest.TestCase):
    def test_ledger_seq_and_types(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "ledger.jsonl")
            led = EvidenceLedger(path)
            led.emit("plan", {"a": 1})
            led.emit("edit", {"path": "a.py"})
            led.close()
            rows = [json.loads(x) for x in open(path)]
            self.assertEqual([r["seq"] for r in rows], [1, 2])
            with self.assertRaises(ValueError):
                EvidenceLedger(path).emit("bogus", {})

    def test_budget_limits(self):
        b = BudgetGovernor(max_tokens=10, max_calls=1, timeout=60)
        b.check()
        b.record_call(5, 5)
        with self.assertRaises(BudgetExhausted):
            b.check()
        self.assertEqual(b.snapshot()["model_calls"], 1)


class TestModelParsing(unittest.TestCase):
    def test_three_tiers(self):
        patch, mode = extract_patch_from_reply(PATCH)
        self.assertEqual(mode, "text_patch")
        patch, mode = extract_patch_from_reply(json.dumps({"patch": PATCH}))
        self.assertEqual(mode, "json")
        reply = {"tool_calls": [{"function": {"name": "edit",
                                              "arguments": json.dumps({"patch": PATCH})}}]}
        patch, mode = extract_patch_from_reply(reply)
        self.assertEqual(mode, "native")
        self.assertEqual(extract_patch_from_reply("没有补丁"), (None, None))


class TestRepoMapper(unittest.TestCase):
    def test_scan_symbols_and_test_entry(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "pkg"))
            with open(os.path.join(d, "pkg", "m.py"), "w") as f:
                f.write("def foo(a, b):\n    return a + b\n\nclass Bar:\n    def baz(self):\n        pass\n")
            with open(os.path.join(d, "test_m.py"), "w") as f:
                f.write("import unittest\n")
            mapper = RepoMapper(d).scan()
            self.assertIn("pkg/m.py", mapper.files)
            self.assertTrue(any("def foo" in s for s in mapper.symbols["pkg/m.py"]))
            self.assertIsNotNone(mapper.test_entry())
            self.assertIn("只读索引", mapper.render_map())


if __name__ == "__main__":
    unittest.main()


class TestGates(unittest.TestCase):
    def _rec(self, func=True, reg=True):
        return {"index": 1, "applied": True, "files_changed": ["a.py"],
                "diff_lines": 10,
                "functional_gate": {"passed": func},
                "regression_gate": {"passed": reg, "new_failures": []},
                "static_check": {"ok": True}}

    def test_no_expand_when_dual_gate_pass_normal_risk(self):
        from rollback_agent.gates import should_expand
        d = should_expand({"level": "normal", "reasons": []}, self._rec(),
                          headroom=0.9, already=1, cap=3)
        self.assertFalse(d["expand"])

    def test_expand_on_signal_insufficient_with_budget(self):
        from rollback_agent.gates import should_expand
        d = should_expand({"level": "normal", "reasons": []},
                          self._rec(func=False), headroom=0.9, already=1, cap=3)
        self.assertTrue(d["expand"])
        self.assertIn("test_signal_insufficient", d["triggers"])

    def test_no_expand_when_budget_low_or_cap(self):
        from rollback_agent.gates import should_expand
        self.assertFalse(should_expand({"level": "high", "reasons": ["x"]},
                                       self._rec(func=False), 0.2, 1, 3)["expand"])
        self.assertFalse(should_expand({"level": "high", "reasons": ["x"]},
                                       self._rec(func=False), 0.9, 3, 3)["expand"])

    def test_functional_gate_insufficient_without_contract(self):
        from rollback_agent.gates import probe_functional
        with tempfile.TemporaryDirectory() as d:
            r = probe_functional(d, [], [])
            self.assertFalse(r["passed"])
            self.assertFalse(r["sufficient"])

    def test_select_and_classify(self):
        from rollback_agent.gates import classify_failure, select_candidate
        bad, good = self._rec(func=False), self._rec()
        good["index"] = 2
        best, reason = select_candidate([bad, good])
        self.assertEqual(best["index"], 2)
        self.assertIn("候选#2", reason)
        self.assertEqual(classify_failure("incomplete", [bad]), "functional_gate")
        self.assertIsNone(classify_failure("completed", [good]))
