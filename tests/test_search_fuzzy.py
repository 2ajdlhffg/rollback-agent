import json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from rollback_agent.editor import Editor, EditRejected, find_search
from rollback_agent.pipeline import Pipeline

ORIG = ("def add(a, b):\n"
        "    total = a + b\n"
        "    return total\n"
        "\n"
        "def sub(a, b):\n"
        "    return a - b\n")


def make_editor(text=ORIG, name="mod.py"):
    d = tempfile.mkdtemp()
    open(os.path.join(d, name), "w").write(text)
    return Editor(d), d


class TestFuzzySearch(unittest.TestCase):
    def test_indent_and_blank_tolerance(self):
        # 模型 search 缩进全丢 + 多空行：归一匹配且 replace 回填真实缩进
        ed, d = make_editor()
        rec = ed.apply_block({"path": "mod.py",
                              "search": "total = a + b\n\nreturn total",
                              "replace": "total = a + b + 1\nreturn total"})
        self.assertEqual(rec["match_mode"], "fuzzy_whitespace")
        text = open(os.path.join(d, "mod.py")).read()
        self.assertIn("    total = a + b + 1\n    return total", text)

    def test_tab_and_internal_space_tolerance(self):
        ed, d = make_editor("def f():\n\treturn  1  +  2\n")
        rec = ed.apply_block({"path": "mod.py", "search": "return 1 + 2",
                              "replace": "return 3"})
        self.assertEqual(rec["match_mode"], "fuzzy_whitespace")
        self.assertIn("\treturn 3", open(os.path.join(d, "mod.py")).read())

    def test_anchor_first_last_lines(self):
        # 中间行被模型记错，首尾锚点夹住真实区间
        ed, d = make_editor()
        rec = ed.apply_block({"path": "mod.py",
                              "search": "def add(a, b):\n    total = a * b\n    return total",
                              "replace": "def add(a, b):\n    return a + b + 10"})
        self.assertEqual(rec["match_mode"], "anchor")
        text = open(os.path.join(d, "mod.py")).read()
        self.assertIn("return a + b + 10", text)
        self.assertIn("def sub", text)

    def test_ambiguous_rejected_with_snippet(self):
        ed, _ = make_editor("x = 1\ny = 2\nx = 1\n")
        with self.assertRaises(EditRejected) as cm:
            ed.apply_block({"path": "mod.py", "search": "x=1",
                            "replace": "x = 9"})
        self.assertIn("不唯一", cm.exception.reason)
        self.assertIn("L1: x = 1", cm.exception.feedback())

    def test_unmatched_feedback_has_real_snippet(self):
        ed, _ = make_editor()
        with self.assertRaises(EditRejected) as cm:
            ed.apply_block({"path": "mod.py",
                            "search": "def add(a, b):\n    return a + b + 999",
                            "replace": "def add(a, b):\n    return 0"})
        fb = cm.exception.feedback()
        self.assertIn("真实原文片段", fb)
        self.assertIn("total = a + b", fb)  # 真实原文，不是模型记错的版本
        self.assertIn("逐字复制", fb)

    def test_whole_file_fallback(self):
        # search 完全对不上但 replace 是完整文件（保留原顶层定义）-> 整文件
        ed, d = make_editor()
        whole = ORIG.replace("total = a + b", "total = a + b + 1")
        rec = ed.apply_block({"path": "mod.py", "search": "不存在的原文",
                              "replace": whole})
        self.assertEqual(rec["match_mode"], "whole_fallback")
        self.assertIn("a + b + 1", open(os.path.join(d, "mod.py")).read())

    def test_snippet_not_whole_fallback(self):
        # replace 只是片段时不许整文件兜底误吞
        ed, _ = make_editor()
        with self.assertRaises(EditRejected):
            ed.apply_block({"path": "mod.py", "search": "不存在的原文",
                            "replace": "def add(a, b):\n    return 0\n"})

    def test_find_search_exact_priority(self):
        found = find_search(ORIG, "    return total")
        self.assertEqual(found[2], "exact")


class BadThenGoodModel:
    """首轮 search 记错 -> 收到带真实片段的反馈后逐字复制修正。"""
    name = "fake"; mode = "json"; supports_tools = False
    def __init__(self):
        self.calls = 0; self.prompts = []
    def complete(self, messages, budget, tools=None, tool_choice=None):
        self.calls += 1
        prompt = messages[-1]["content"]
        self.prompts.append(prompt)
        budget.record_call(10, 10, estimated=True)
        if "真实原文片段" in prompt:
            edit = {"path": "mod.py", "search": "    total = a + b",
                    "replace": "    total = a + b + 1"}
        else:
            edit = {"path": "mod.py", "search": "    total = a + b + 999",
                    "replace": "    total = a + b + 1"}
        return {"content": json.dumps(edit), "finish_reason": "stop"}


class TestEditRetryPipeline(unittest.TestCase):
    def test_off_mode_retries_with_snippet(self):
        d = tempfile.mkdtemp(); repo = os.path.join(d, "repo")
        os.makedirs(repo)
        open(os.path.join(repo, "mod.py"), "w").write(ORIG)
        open(os.path.join(repo, "test_mod.py"), "w").write(
            "from mod import add\ndef test_add():\n    assert add(1, 2) == 4\n")
        model = BadThenGoodModel()
        pipe = Pipeline(repo, "为 mod 的 add 加一", os.path.join(d, "out"),
                        model, candidate_mode="off")
        summary = pipe.run()
        self.assertTrue(any("真实原文片段" in p for p in model.prompts))
        self.assertEqual(summary["candidates"][0].get("edit_retries"), 1)
        self.assertIn("a + b + 1",
                      open(os.path.join(d, "out", "repo", "mod.py")).read())


if __name__ == "__main__":
    unittest.main()
