import json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from rollback_agent.editor import Editor, parse_patch
from rollback_agent.ledger import EvidenceLedger
from rollback_agent.model import (AGENT_TOOLS, extract_patch_from_reply,
                                  patch_from_edit_args)
from rollback_agent.pipeline import Pipeline


def apply(patch, files):
    d = tempfile.mkdtemp()
    for rel, text in files.items():
        path = os.path.join(d, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").write(text)
    Editor(d).apply_patch(patch)
    return {rel: open(os.path.join(d, rel)).read() for rel in files}


class TestSchema(unittest.TestCase):
    def test_edit_schema_structured_required_with_example(self):
        edit = [t for t in AGENT_TOOLS
                if t["function"]["name"] == "edit"][0]["function"]
        self.assertEqual(edit["parameters"]["required"],
                         ["path", "search", "replace"])
        self.assertIn("edit(path=", edit["description"])
        self.assertIn("search", edit["parameters"]["properties"])


class TestPatchFromEditArgs(unittest.TestCase):
    def test_empty_edit_rejected(self):
        for args in ({}, {"patch": ""}, {"path": "a.py"},
                     {"path": "a.py", "search": "", "replace": ""},
                     {"path": "", "search": "x=1", "replace": "x=2"},
                     None, "x=2"):
            self.assertIsNone(patch_from_edit_args(args), args)

    def test_structured(self):
        patch = patch_from_edit_args(
            {"path": "a.py", "search": "x=1", "replace": "x=2"})
        self.assertEqual(apply(patch, {"a.py": "x=1\n"})["a.py"], "x=2\n")

    def test_aliases_and_new_file_and_delete(self):
        patch = patch_from_edit_args(
            {"file": "b.py", "old_text": "", "new_text": "y=3\n"})
        d = tempfile.mkdtemp()
        Editor(d).apply_patch(patch)
        self.assertEqual(open(os.path.join(d, "b.py")).read(), "y=3\n")
        patch = patch_from_edit_args(
            {"path": "a.py", "search": "x=1\n", "replace": ""})
        self.assertEqual(apply(patch, {"a.py": "x=1\nz=9\n"})["a.py"], "z=9\n")

    def test_edits_array_multi_file(self):
        patch = patch_from_edit_args({"edits": [
            {"path": "a.py", "search": "x=1", "replace": "x=2"},
            {"path": "b.py", "search": "y=1", "replace": "y=2"}]})
        out = apply(patch, {"a.py": "x=1\n", "b.py": "y=1\n"})
        self.assertEqual(out, {"a.py": "x=2\n", "b.py": "y=2\n"})

    def test_legacy_patch_markdown_and_diff_and_whole(self):
        block = "<<<<<<< SEARCH a.py\nx=1\n=======\nx=2\n>>>>>>> REPLACE"
        for args in ({"patch": block},
                     {"patch": f"```diff\n{block}\n```"},
                     {"patch": "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x=1\n+x=2\n"},
                     {"path": "a.py", "content": "x=2\n"},
                     {"path": "a.py", "patch": "x=2\n"}):
            patch = patch_from_edit_args(args)
            self.assertIsNotNone(patch, args)
            self.assertEqual(apply(patch, {"a.py": "x=1\n"})["a.py"],
                             "x=2\n", args)

    def test_loose_markers_and_fenced_file_text(self):
        patch, mode = extract_patch_from_reply(
            "<<< SEARCH a.py\nx=1\n===\nx=2\n>>> REPLACE")
        self.assertEqual(apply(patch, {"a.py": "x=1\n"})["a.py"], "x=2\n")
        patch, mode = extract_patch_from_reply("a.py:\n```python\nx=2\n```")
        self.assertEqual(apply(patch, {"a.py": "x=1\n"})["a.py"], "x=2\n")

    def test_json_structured_reply(self):
        patch, mode = extract_patch_from_reply(json.dumps(
            {"path": "a.py", "search": "x=1", "replace": "x=2"}))
        self.assertEqual(mode, "json")
        self.assertEqual(parse_patch(patch)[0]["path"], "a.py")


class EmptyThenStructuredModel:
    name = "fake"; mode = "native"; supports_tools = True

    def __init__(self):
        self.calls = 0
        self.feedback = []

    def complete(self, messages, budget, tools=None, tool_choice=None):
        self.calls += 1
        budget.record_call(10, 10, estimated=True)
        self.feedback = [m.get("content", "") for m in messages]
        # 前两次空 edit（强制轮场景），第三次填结构化字段
        args = {} if self.calls <= 2 else {
            "path": "a.py", "search": "x=1", "replace": "x=2"}
        return {"content": "", "finish_reason": "tool_calls", "tool_calls": [
            {"id": f"c{self.calls}", "type": "function", "function": {
                "name": "edit", "arguments": json.dumps(args)}}]}


class TestEmptyEditRetry(unittest.TestCase):
    def test_empty_edit_gets_example_feedback_and_recovers(self):
        d = tempfile.mkdtemp()
        repo = os.path.join(d, "repo"); os.makedirs(repo)
        open(os.path.join(repo, "a.py"), "w").write("x=1\n")
        model = EmptyThenStructuredModel()
        pipe = Pipeline(repo, "task", os.path.join(d, "out"), model)
        pipe.work_repo = repo
        os.makedirs(pipe.out, exist_ok=True)
        pipe.ledger = EvidenceLedger(os.path.join(pipe.out, "ledger.jsonl"))
        patch, mode = pipe._ask_patch("任务", 1, 1)
        self.assertEqual(mode, "native")
        self.assertIn("x=2", patch)
        self.assertEqual(model.calls, 3)
        self.assertTrue(any("path/search/replace" in str(f)
                            for f in model.feedback))


if __name__ == "__main__":
    unittest.main()
