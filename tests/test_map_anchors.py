"""地图锚点回归：五道真实题的落点必须进地图首屏+检索前列。

背景（2026-12-23 eval3 六项 no_candidate）：prompt 精简后地图
按字母/前 12 符号截断，real2 显式路径 boltons/strutils.py 被
无关文件挤出、real1 derangements(L892)/real3 croniter.match
(L1292) 不在地图、检索前列全是 import/子串噪声，模型无锚点。
"""
import os, unittest
from rollback_agent.pipeline import Pipeline
from rollback_agent.planner import extract_pinned_paths, make_plan
from rollback_agent.repomapper import RepoMapper
from rollback_agent.retriever import Retriever

ROOT = os.path.join(os.path.dirname(__file__), "..")

# name -> (地图须含全路径, 地图须含相关符号行, 检索前5须含文件)
ANCHORS = {
    "real1_subfactorial": ("more_itertools/more.py",
                           "def derangements(iterable, r)  # L892",
                           "more_itertools/more.py"),
    "real2_human_readable_list": ("★钉住 boltons/strutils.py",
                                  "def slugify(text, delim, lower, ascii)  # L88",
                                  "boltons/strutils.py"),
    "real3_croniter_precision": ("src/croniter/croniter.py",
                                 "def croniter.match(cls, cron_expression, testdate, day_or, second_at_beginning)  # L1292",
                                 "src/croniter/croniter.py"),
    "real4_parse_uppercase": ("parse/__init__.py",
                              "def parse(format, string, extra_types, evaluate_result, case_sensitive)  # L943",
                              "parse/__init__.py"),
    "real5_addict_freeze": ("addict/addict.py",
                            "def Dict.__missing__(self, name)  # L64",
                            "addict/addict.py"),
}


def _load(name):
    base = os.path.join(ROOT, "fixtures/eval", name)
    task = open(os.path.join(base, "TASK.md")).read()
    mapper = RepoMapper(os.path.join(base, "repo")).scan()
    plan = make_plan(task)
    pinned = mapper.resolve_pinned(plan["pinned_paths"], plan["module_hints"])
    repo_map = mapper.render_map(keywords=plan["keywords"],
                                 pinned_paths=plan["pinned_paths"],
                                 module_hints=plan["module_hints"])
    hits = Retriever(os.path.join(base, "repo"), mapper).search(
        plan["keywords"], pinned=pinned)["hits"]
    return plan, pinned, repo_map, hits


class TestMapAnchors(unittest.TestCase):
    def test_five_real_tasks_anchors_in_map_and_search(self):
        for name, (path, symbol, hit_file) in ANCHORS.items():
            with self.subTest(name=name):
                _, _, repo_map, hits = _load(name)
                self.assertIn(path, repo_map)
                self.assertIn(symbol, repo_map)
                self.assertLessEqual(len(repo_map), 2600)
                self.assertIn(hit_file, [h["file"] for h in hits[:5]])

    def test_explicit_path_pinned_first_and_test_paths_excluded(self):
        plan, pinned, repo_map, hits = _load("real2_human_readable_list")
        self.assertEqual(plan["pinned_paths"], ["boltons/strutils.py"])
        self.assertEqual(pinned, ["boltons/strutils.py"])
        self.assertTrue(repo_map.splitlines()[1].startswith(
            "★钉住 boltons/strutils.py"))
        self.assertEqual(hits[0]["file"], "boltons/strutils.py")

    def test_extract_pinned_paths_variants(self):
        text = "在 `pkg/mod.py` 新增，测试跑 tests/test_mod.py 与 eval/run.py"
        self.assertEqual(extract_pinned_paths(text), ["pkg/mod.py"])
        self.assertEqual(extract_pinned_paths("无路径任务"), [])

    def test_search_definition_beats_import_and_substring(self):
        _, _, _, hits = _load("real3_croniter_precision")
        top = [h for h in hits if h["file"].endswith("croniter.py")][:2]
        self.assertEqual({h["line"] for h in top}, {1292, 1296})

    def test_history_keeps_last_two_tool_results(self):
        msgs = [{"role": "system", "content": "s"}] + [
            {"role": "tool", "tool_call_id": str(i),
             "content": f"[f{i}.py L1-9]\n" + "x" * 500} for i in range(5)]
        out = Pipeline._compact_history(msgs)
        for m in out[1:4]:                             # 最旧三条折叠（优化组 keep=2）
            self.assertLess(len(m["content"]), 200)
        for m in out[4:]:                              # 最近 2 条全文
            self.assertGreater(len(m["content"]), 500)


if __name__ == "__main__":
    unittest.main()
