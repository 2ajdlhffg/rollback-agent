import json, os, unittest
from unittest import mock
from rollback_agent.budget import BudgetGovernor
from rollback_agent.model import OpenAICompatibleModel, estimate_tokens, AGENT_TOOLS
from rollback_agent.pipeline import Pipeline
from rollback_agent.repomapper import RepoMapper
from rollback_agent.retriever import Retriever, WINDOW
from rollback_agent.planner import make_plan

ROOT = os.path.join(os.path.dirname(__file__), "..")

class TestPromptBudget(unittest.TestCase):
    def test_map_capped_and_relevant(self):
        repo = os.path.join(ROOT, "fixtures/eval/real1_subfactorial/repo")
        m = RepoMapper(repo).scan()
        mp = m.render_map(keywords=["derangements", "subfactorial"])
        self.assertLessEqual(len(mp), 2600)
        self.assertIn("more.py", mp)

    def test_first_prompt_under_4k_real_tasks(self):
        for name in ("real1_subfactorial", "real2_human_readable_list",
                     "real3_croniter_precision", "real5_addict_freeze"):
            base = os.path.join(ROOT, "fixtures/eval", name)
            task = open(os.path.join(base, "TASK.md")).read()
            m = RepoMapper(os.path.join(base, "repo")).scan()
            plan = make_plan(task)
            ctx = m.render_map(keywords=plan["keywords"])
            r = Retriever(os.path.join(base, "repo"), m)
            seen = []
            for h in r.search(plan["keywords"])["hits"]:
                if h["file"] not in seen and len(seen) < 3:
                    seen.append(h["file"])
                    w = r.read_window(h["file"], h["line"])
                    ctx += f"\n\n--- {w['file']} ---\n{w['text']}"
            prompt = task + ctx
            est = estimate_tokens(json.dumps(
                {"messages": [{"role": "user", "content": prompt}],
                 "tools": AGENT_TOOLS}, ensure_ascii=False))
            self.assertLess(est, 4000, f"{name} est={est}")

    def test_window_40(self):
        self.assertEqual(WINDOW, 40)

    def test_single_call_max_tokens_capped_2048(self):
        model = OpenAICompatibleModel(endpoint="http://127.0.0.1:9", name="m")
        budget = BudgetGovernor(max_tokens=60000, max_calls=10, timeout=60)
        captured = {}
        class FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self):
                return json.dumps({"choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5}}).encode()
        def fake(req, timeout=None):
            captured["body"] = json.loads(req.data.decode()); return FakeResp()
        with mock.patch("urllib.request.urlopen", fake):
            model.complete([{"role": "user", "content": "hi"}], budget)
        self.assertEqual(captured["body"]["max_tokens"], 2048)

    def test_history_compaction(self):
        # 保留最近 2 条 tool 全文（锚点不丢），更旧的折叠
        msgs = [{"role": "system", "content": "s"}] + [
            {"role": "tool", "tool_call_id": str(i), "content": "x" * 5000}
            for i in range(4)]
        out = Pipeline._compact_history(msgs)
        self.assertLess(len(out[1]["content"]), 200)
        self.assertLess(len(out[2]["content"]), 200)
        for m in out[3:]:
            self.assertEqual(len(m["content"]), 5000)

    def test_default_budget_60k(self):
        self.assertEqual(BudgetGovernor().max_tokens, 60000)

if __name__ == "__main__":
    unittest.main()
