import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from rollback_agent.pipeline import contract_checklist
from rollback_agent.planner import make_plan

BASE = os.path.join(os.path.dirname(__file__), "..",
                    "fixtures/eval/real4_parse_uppercase")

class TestTokenReal4(unittest.TestCase):
    def test_short_checklist_for_repair_rounds(self):
        task = open(os.path.join(BASE, "TASK.md"), encoding="utf-8").read()
        contract = make_plan(task)["contract"]
        full = contract_checklist(contract, [])
        slim = contract_checklist(contract, [], max_examples=4)
        self.assertLess(len(slim), len(full))
        self.assertIn("其余 8 条示例见任务说明", slim)
        self.assertEqual(slim.count("示例断言"), 4)
        self.assertEqual(full.count("示例断言"), 12)

    def test_read_cap_3000(self):
        src = open(os.path.join(os.path.dirname(__file__), "..",
                                "rollback_agent/pipeline.py"),
                   encoding="utf-8").read()
        self.assertIn("body[:3000]", src)
        self.assertIn("len(seen_files) < 2", src)  # 窗口封顶 2

if __name__ == "__main__":
    unittest.main()
