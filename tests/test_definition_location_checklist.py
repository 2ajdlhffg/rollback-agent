"""清单落点定义位置强化单测（209 版 real2/real5 符号未定义）。

两题功能门同报「契约符号未在非测试文件定义」：real2 清单只给
落点文件、没写须模块顶层新增 def 本体；real5 无钉住路径，清单
只剩「以仓库地图锚点为准」，没写 freeze/unfreeze 须是 class Dict
直接方法、Dict 定义在 addict/addict.py。修复：清单逐符号写死
定义本体位置（文件+顶层/类内+禁止形态），基线索引区分新增/
原地修改；失败反馈把定义缺失列为具体项带位置口径。
"""
import os
import unittest

from rollback_agent.gates import (collect_symbol_index,
                                  contract_failure_items,
                                  functional_failure_feedback,
                                  should_expand)
from rollback_agent.pipeline import contract_checklist
from rollback_agent.planner import extract_contract, make_plan
from rollback_agent.repomapper import RepoMapper

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def checklist(name, with_baseline=True):
    base = os.path.join(ROOT, "fixtures", "eval", name)
    with open(os.path.join(base, "TASK.md"), encoding="utf-8") as f:
        text = f.read()
    plan = make_plan(text)
    mapper = RepoMapper(os.path.join(base, "repo")).scan()
    pinned = mapper.resolve_pinned(plan.get("pinned_paths"),
                                   plan.get("module_hints"))
    defined = (collect_symbol_index(os.path.join(base, "repo"))["defined"]
               if with_baseline else None)
    return contract_checklist(plan["contract"], pinned, defined_in=defined)


class DefinitionLocationChecklistTest(unittest.TestCase):
    def test_real2_top_level_def_in_pinned_file(self):
        text = checklist("real2_human_readable_list")
        self.assertIn(
            "定义本体（新增）：在 boltons/strutils.py 的模块顶层"
            "（0 缩进、不要嵌进其他函数/if）写 "
            "def human_readable_list(items, delimiter=',', "
            "conjunction='and', *, oxford=True):", text)
        self.assertIn("只加 __all__/import/文档或在测试文件定义不算落地",
                      text)
        self.assertIn("定义落点：boltons/strutils.py，只改这一处即可", text)

    def test_real5_class_methods_located_via_baseline_index(self):
        # 无钉住路径：靠基线索引 Dict -> addict/addict.py 落点，
        # 不再只剩「以仓库地图锚点为准」。
        text = checklist("real5_addict_freeze")
        self.assertIn(
            "定义本体（新增）：在 addict/addict.py 的 class Dict "
            "类体内 写直接方法 def freeze(self):", text)
        self.assertIn("def unfreeze(self):", text)
        self.assertIn("不要写成模块级 def freeze", text)
        self.assertIn("不要在类外 Dict.freeze = ... 赋值", text)
        self.assertIn("定义落点：addict/addict.py，只改这一处即可", text)
        self.assertNotIn("落点以仓库地图锚点为准", text)

    def test_real5_without_baseline_still_names_class_body(self):
        text = checklist("real5_addict_freeze", with_baseline=False)
        self.assertIn("class Dict 定义所在文件的类体内", text)
        self.assertIn("def freeze(self):", text)
        self.assertIn("不要在类外 Dict.unfreeze = ... 赋值", text)

    def test_real3_existing_methods_modified_in_place(self):
        text = checklist("real3_croniter_precision")
        self.assertIn(
            "定义本体（修改既有）：src/croniter/croniter.py 的 "
            "class croniter 类体内原地修改既有直接方法 def match(...)", text)
        self.assertIn("def match_range(...)", text)
        self.assertIn("不要另加模块级 def match", text)
        self.assertNotIn("定义本体（新增）", text)

    def test_real1_init_is_export_not_definition(self):
        text = checklist("real1_subfactorial")
        self.assertIn(
            "在 more_itertools 包内非测试子模块的模块顶层", text)
        self.assertIn("def subfactorial(n):", text)
        self.assertIn(
            "more_itertools/__init__.py 只负责导出同步", text)
        self.assertIn("多文件编辑清单", text)

    def test_slim_checklist_keeps_definition_lines(self):
        base = os.path.join(ROOT, "fixtures", "eval",
                            "real5_addict_freeze")
        with open(os.path.join(base, "TASK.md"), encoding="utf-8") as f:
            contract = extract_contract(f.read())
        defined = collect_symbol_index(
            os.path.join(base, "repo"))["defined"]
        slim = contract_checklist(contract, [], max_examples=4,
                                  defined_in=defined)
        self.assertIn("addict/addict.py 的 class Dict", slim)
        self.assertIn("def freeze(self):", slim)


class UndefinedSymbolFeedbackTest(unittest.TestCase):
    def _rec(self):
        return {"functional_gate": {
            "passed": False,
            "reason": "契约符号未在非测试文件定义：['freeze', 'unfreeze']",
            "checks": [
                {"identifier": "freeze", "defined": False,
                 "evidence": None},
                {"identifier": "unfreeze", "defined": False,
                 "evidence": None}],
            "contract_checks": {"imports": [
                {"module": "addict", "name": "freeze",
                 "attr": "Dict.freeze", "ok": False,
                 "detail": "AttributeError"},
                {"module": "addict", "name": "unfreeze",
                 "attr": "Dict.unfreeze", "ok": False}]}}}

    def test_feedback_names_definition_location(self):
        items = contract_failure_items(self._rec())
        text = functional_failure_feedback(self._rec())
        self.assertTrue(items[0].startswith("定义缺失：Dict.freeze"))
        self.assertIn("class Dict 类体内新增直接方法 def freeze(self, ...):",
                      text)
        self.assertIn("类外 Dict.unfreeze = ... 赋值", text)

    def test_undefined_symbol_is_concrete_repair_trigger(self):
        rec = self._rec()
        rec["functional_gate"]["contract_checks"] = {"imports": [
            {"module": "addict", "name": "freeze", "attr": "Dict.freeze",
             "ok": True}]}
        rec["regression_gate"] = {"passed": True, "new_failures": []}
        d = should_expand({"level": "normal", "reasons": []}, rec,
                          headroom=0.1, already=1, cap=3)
        self.assertTrue(d["expand"])
        self.assertTrue(d["repair_expand"])

    def test_plain_undefined_symbol_feedback(self):
        rec = {"functional_gate": {
            "passed": False, "reason": "x",
            "checks": [{"identifier": "human_readable_list",
                        "defined": False, "evidence": None}],
            "contract_checks": {"imports": [
                {"module": "boltons.strutils",
                 "name": "human_readable_list", "ok": False}]}}}
        text = functional_failure_feedback(rec)
        self.assertIn("模块 boltons.strutils 对应文件的模块顶层", text)
        self.assertIn("def human_readable_list(...): 本体", text)
        self.assertIn("嵌套 def", text)


if __name__ == "__main__":
    unittest.main()
