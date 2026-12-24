"""清单渲染 bug 修复单测：attr 导入/datetime/stmt、real3
match_range 探针、单文件不催多文件。"""
import os
import unittest

from rollback_agent.gates import contract_failure_items
from rollback_agent.pipeline import contract_checklist
from rollback_agent.planner import (extract_contract, extract_pinned_paths,
                                    format_contract_import,
                                    format_contract_value)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def task(name):
    with open(os.path.join(ROOT, "fixtures", "eval", name, "TASK.md"),
              encoding="utf-8") as f:
        return f.read()


def checklist(name):
    text = task(name)
    return contract_checklist(extract_contract(text),
                              extract_pinned_paths(text))


class FormatHelperTest(unittest.TestCase):
    def test_attr_import_legal_python(self):
        self.assertEqual(
            format_contract_import({"module": "croniter", "name": "match",
                                    "attr": "croniter.match"}),
            "from croniter import croniter，且 croniter.match 可调用")
        self.assertEqual(
            format_contract_import({"module": "addict", "name": "freeze",
                                    "attr": "Dict.freeze"}),
            "from addict import Dict，且 Dict.freeze 可调用")
        self.assertEqual(
            format_contract_import({"module": "boltons.strutils",
                                    "name": "human_readable_list"}),
            "from boltons.strutils import human_readable_list")

    def test_internal_markers_render_as_python(self):
        self.assertEqual(
            format_contract_value(
                {"__call__": "datetime", "args": [2019, 1, 14, 0, 0, 59],
                 "kwargs": {}}),
            "datetime(2019, 1, 14, 0, 0, 59)")
        self.assertEqual(format_contract_value({"__tuple__": ["a"]}),
                         "('a',)")
        self.assertEqual(format_contract_value([{"__float__": "inf"}]),
                         "[inf]")


class ChecklistRenderingTest(unittest.TestCase):
    def test_real3_datetime_attr_and_match_range_probe(self):
        text = checklist("real3_croniter_precision")
        self.assertIn("from croniter import croniter，且 croniter.match 可调用",
                      text)
        self.assertIn("croniter.match_range 可调用", text)
        self.assertNotIn("from croniter import croniter.match", text)
        self.assertIn(
            "croniter.match('0 0 * * *', "
            "datetime(2019, 1, 14, 0, 0, 59), "
            "precision_in_seconds=1) == False", text)
        self.assertIn(
            "croniter.match_range('0 0 * * *', "
            "datetime(2019, 1, 14, 0, 0, 59), "
            "datetime(2019, 1, 14, 0, 0, 59), "
            "precision_in_seconds=1) == False", text)
        self.assertIn("precision_in_seconds=60) == True", text)
        self.assertNotIn("__call__", text)
        # 类方法单文件落点：不催多文件/顶层导出
        self.assertNotIn("多文件编辑清单", text)
        self.assertNotIn("不要只改一个文件", text)
        self.assertIn("最小改动", text)

    def test_real3_match_range_probes_extracted(self):
        c = extract_contract(task("real3_croniter_precision"))
        probes = [p for p in c["extra_probes"]
                  if p["name"] == "match_range"]
        self.assertEqual(
            [(p["kwargs"]["precision_in_seconds"], p["expected"])
             for p in probes],
            [(1, False), (60, True)])
        for p in probes:
            self.assertEqual(p["attr"], "croniter.match_range")
            self.assertEqual(p["args"][1], p["args"][2])
            self.assertEqual(p["args"][1]["__call__"], "datetime")

    def test_real5_stmt_not_empty_and_dict_import(self):
        text = checklist("real5_addict_freeze")
        self.assertIn("from addict import Dict，且 Dict.freeze 可调用", text)
        self.assertNotIn("from addict import Dict.freeze", text)
        self.assertIn("d.freeze() => d.newKey = 1 须抛 KeyError", text)
        self.assertNotIn("=>  须抛", text)
        self.assertNotIn("多文件编辑清单", text)

    def test_real2_single_pinned_file_not_urged_multifile(self):
        text = checklist("real2_human_readable_list")
        self.assertIn("定义落点：boltons/strutils.py，只改这一处即可", text)
        self.assertNotIn("多文件编辑清单", text)
        self.assertNotIn("不要只改一个文件", text)
        self.assertNotIn("包 __init__.py 须能导入", text)
        self.assertNotIn("__all__ 注册", text)

    def test_real4_inf_rendered_not_internal_marker(self):
        text = checklist("real4_parse_uppercase")
        self.assertIn("== [inf]", text)
        self.assertNotIn("__float__", text)
        self.assertNotIn("多文件编辑清单", text)

    def test_real1_multifile_still_urged(self):
        text = contract_checklist(
            extract_contract(task("real1_subfactorial")),
            ["more_itertools/more.py"])
        self.assertIn("多文件编辑清单", text)
        self.assertIn("more_itertools/more.pyi", text)
        self.assertIn("from more_itertools import subfactorial", text)

    def test_failure_feedback_rendering_consistent(self):
        first = {"functional_gate": {"contract_checks": {
            "imports": [{"module": "croniter", "name": "match_range",
                         "attr": "croniter.match_range", "ok": False,
                         "detail": "TypeError"}],
            "extra_probes": [{
                "name": "match_range", "attr": "croniter.match_range",
                "args": ["0 0 * * *",
                         {"__call__": "datetime",
                          "args": [2019, 1, 14, 0, 0, 59], "kwargs": {}},
                         {"__call__": "datetime",
                          "args": [2019, 1, 14, 0, 0, 59], "kwargs": {}}],
                "kwargs": {"precision_in_seconds": 1},
                "expected": False, "got": "True", "ok": False}],
            "error_cases": [{
                "name": "freeze", "raises": "KeyError", "ok": False,
                "detail": "no_raise",
                "scenario": {"setup": ["d = Dict()", "d.freeze()"],
                             "stmt": "d.newKey = 1"}}],
        }}}
        items = contract_failure_items(first)
        joined = "\n".join(items)
        self.assertIn("from croniter import croniter，且 "
                      "croniter.match_range 可调用", joined)
        self.assertIn("datetime(2019, 1, 14, 0, 0, 59)", joined)
        self.assertIn("d.newKey = 1", joined)
        self.assertNotIn("__call__", joined)
        self.assertNotIn("import croniter.match_range", joined)


if __name__ == "__main__":
    unittest.main()
