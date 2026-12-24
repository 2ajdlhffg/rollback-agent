"""real1 教训：定义在 recipes.py 未导出/实现错曾假过双门。

功能门须真跑任务契约：顶层导入、示例断言、异常契约、__all__/pyi。
"""
import os
import shutil
import tempfile
import unittest

from rollback_agent.gates import collect_symbol_index, probe_functional
from rollback_agent.planner import extract_contract, make_plan

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIX = os.path.join(ROOT, "fixtures", "eval", "real1_subfactorial")
TASK = open(os.path.join(FIX, "TASK.md"), encoding="utf-8").read()

GOOD = '''
def subfactorial(n):
    if not isinstance(n, int) or isinstance(n, bool):
        raise TypeError
    if n < 0:
        raise ValueError
    sf = adj = 1
    for i in range(n + 1):
        sf = sf * i + adj
        adj = -adj
    return sf
'''


class ContractGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = os.path.join(self.tmp, "repo")
        shutil.copytree(os.path.join(FIX, "repo"), self.repo)
        self.plan = make_plan(TASK)
        self.baseline = collect_symbol_index(self.repo)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def probe(self, changed):
        c = self.plan["contract"]
        return probe_functional(
            self.repo, c["identifiers"], changed,
            signatures=c["signatures"], contract=c,
            baseline_index=self.baseline)

    def append(self, rel, text):
        with open(os.path.join(self.repo, rel), "a", encoding="utf-8") as f:
            f.write(text)

    def test_extract_contract_details(self):
        c = extract_contract(TASK)
        self.assertEqual(c["imports"],
                         [{"module": "more_itertools",
                           "name": "subfactorial"}])
        self.assertIn({"name": "subfactorial", "args": [4],
                       "expected": 9}, c["examples"])
        self.assertIn({"name": "subfactorial", "args": [7],
                       "expected": 1854}, c["examples"])
        self.assertTrue(c["requires_all"] and c["requires_pyi"])
        self.assertEqual({e["raises"] for e in c["error_cases"]},
                         {"ValueError", "TypeError"})

    def test_recipes_without_export_blocked(self):
        # 错文件且未进 __all__：顶层导入不可达 + 同步缺失，必须拦。
        self.append("more_itertools/recipes.py", GOOD)
        gate = self.probe(["more_itertools/recipes.py"])
        self.assertFalse(gate["passed"], gate)
        self.assertIn("顶层导入", gate["reason"])

    def test_wrong_impl_blocked_by_examples(self):
        # 导出齐全但实现错（恒返回 n!）：示例断言拦。
        self.append("more_itertools/more.py",
                    "\nimport math as _math\n"
                    "def subfactorial(n):\n"
                    "    if not isinstance(n, int):\n"
                    "        raise TypeError\n"
                    "    if n < 0:\n"
                    "        raise ValueError\n"
                    "    return _math.factorial(n)\n")
        self._sync_more()
        gate = self.probe(["more_itertools/more.py",
                           "more_itertools/more.pyi"])
        self.assertFalse(gate["passed"], gate)
        self.assertIn("示例断言", gate["reason"])

    def test_missing_type_error_blocked(self):
        # int() 强转吞类型：float/str 不抛 TypeError，异常契约拦。
        # （gold 式 range(n) 实现会自然抛 TypeError，不属此列。）
        self.append("more_itertools/more.py",
                    "\ndef subfactorial(n):\n"
                    "    n = int(n)\n"
                    "    if n < 0:\n"
                    "        raise ValueError\n"
                    "    sf = adj = 1\n"
                    "    for i in range(n + 1):\n"
                    "        sf = sf * i + adj\n"
                    "        adj = -adj\n"
                    "    return sf\n")
        self._sync_more()
        gate = self.probe(["more_itertools/more.py",
                           "more_itertools/more.pyi"])
        self.assertFalse(gate["passed"], gate)
        self.assertIn("异常契约", gate["reason"])

    def test_correct_impl_passes(self):
        self.append("more_itertools/more.py", GOOD)
        self._sync_more()
        gate = self.probe(["more_itertools/more.py",
                           "more_itertools/more.pyi"])
        self.assertTrue(gate["passed"], gate)

    def _sync_more(self):
        path = os.path.join(self.repo, "more_itertools", "more.py")
        src = open(path, encoding="utf-8").read()
        src = src.replace("'strictly_n',", "'strictly_n',\n    'subfactorial',", 1)
        open(path, "w", encoding="utf-8").write(src)
        self.append("more_itertools/more.pyi",
                    "\ndef subfactorial(n: int) -> int: ...\n")


if __name__ == "__main__":
    unittest.main()
