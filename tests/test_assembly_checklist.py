"""real2 组装规则清单强化：公式行进清单且瘦身版保留。

real2 多轮 functional_gate：示例散列、修复轮瘦身只留前 4 条
示例（or/空/单元素被丢），弱模型抓不住组装规则。清单须把
strip 规范化、元素数分支、oxford 组装公式逐行写死，且
strip_equiv 门禁探针须在清单可见。
"""
import unittest
from pathlib import Path

from rollback_agent.pipeline import _assembly_rule_lines, contract_checklist
from rollback_agent.planner import extract_contract, extract_pinned_paths

ROOT = Path(__file__).resolve().parent.parent
EVAL = ROOT / "fixtures" / "eval"


def checklist(task_id, **kw):
    task = (EVAL / task_id / "TASK.md").read_text(encoding="utf-8")
    return contract_checklist(extract_contract(task),
                              extract_pinned_paths(task), **kw)


class AssemblyChecklistTest(unittest.TestCase):
    def test_real2_formula_lines_full_and_slim(self):
        for kw in ({}, {"max_examples": 4}):
            text = checklist("real2_human_readable_list", **kw)
            self.assertIn("d = delimiter.strip()", text)
            self.assertIn("c = conjunction.strip()", text)
            self.assertIn("元素本身原样拼接、不 strip", text)
            self.assertIn("两元素不用分隔符", text)
            self.assertIn("head = (d + ' ' if d else '')", text)
            self.assertIn("oxford=True 返回", text)
            self.assertIn("oxford=False 返回", text)
            self.assertIn("不要把两个分支写反", text)

    def test_real2_strip_probes_visible_in_checklist(self):
        text = checklist("real2_human_readable_list", max_examples=4)
        self.assertIn("delimiter=' ; '", text)
        self.assertIn("conjunction=' or '", text)

    def test_no_assembly_lines_for_other_tasks(self):
        for task_id in ("real1_subfactorial", "real3_croniter_precision",
                        "real5_addict_freeze"):
            self.assertNotIn("组装规则", checklist(task_id), task_id)

    def test_generic_signature_without_oxford(self):
        contract = {"signatures": ["join_words(words, delimiter=',', "
                                   "conjunction='and')"]}
        lines = _assembly_rule_lines(contract)
        self.assertTrue(lines)
        self.assertNotIn("oxford", "\n".join(lines))
        self.assertEqual(_assembly_rule_lines({"signatures": ["f(x)"]}), [])
        self.assertEqual(_assembly_rule_lines({}), [])


if __name__ == "__main__":
    unittest.main()
