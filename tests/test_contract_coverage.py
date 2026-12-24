"""契约门覆盖修复：空提取标记、real2-5 句式、AST 同步、
异常 issubclass+单参、查表防假过额外探针。"""
import os
import tempfile
import unittest

from rollback_agent.gates import _all_names_ast, _pyi_names_ast, \
    collect_symbol_index, probe_functional
from rollback_agent.planner import extract_contract

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def task(name):
    with open(os.path.join(ROOT, "fixtures", "eval", name, "TASK.md"),
              encoding="utf-8") as f:
        return f.read()


class ExtractCoverageTest(unittest.TestCase):
    def test_real2_arrow_kwargs_and_pinned_import(self):
        c = extract_contract(task("real2_human_readable_list"))
        self.assertEqual(c["imports"], [{"module": "boltons.strutils",
                                         "name": "human_readable_list"}])
        self.assertIn({"name": "human_readable_list",
                       "args": [["apple", "banana", "cherry"]],
                       "kwargs": {"oxford": False},
                       "expected": "apple, banana and cherry"},
                      c["examples"])
        self.assertIn({"name": "human_readable_list", "args": [[]],
                       "expected": ""}, c["examples"])
        self.assertTrue(c["extra_probes"])
        # 无异常契约是真空，必须标记而非冒充已核查
        self.assertEqual(c["empty_fields"], ["error_cases"])
        self.assertTrue(c["extraction"]["error_cases"]["empty"])
        self.assertEqual(c["coverage"], "partial")

    def test_real3_dotted_import_example_precision_probe(self):
        c = extract_contract(task("real3_croniter_precision"))
        self.assertIn({"module": "croniter", "name": "match",
                       "attr": "croniter.match"}, c["imports"])
        self.assertIn({"module": "croniter", "name": "match_range",
                       "attr": "croniter.match_range"}, c["imports"])
        self.assertEqual(len(c["examples"]), 1)
        ex = c["examples"][0]
        self.assertEqual(ex["kwargs"], {"precision_in_seconds": 1})
        self.assertEqual(ex["args"][1]["__call__"], "datetime")
        self.assertFalse(ex["expected"])
        self.assertEqual(c["extra_probes"][0]["kwargs"],
                         {"precision_in_seconds": 60})
        self.assertTrue(c["extra_probes"][0]["expected"])

    def test_real4_format_examples_no_stale_error(self):
        c = extract_contract(task("real4_parse_uppercase"))
        self.assertEqual(c["imports"],
                         [{"module": "parse", "name": "parse"}])
        fmts = {e["args"][0] for e in c["examples"]}
        self.assertTrue({"{:E}", "{:G}", "{:X}"} <= fmts)
        self.assertIn(["{:X}", "FF"],
                      [p["args"] for p in c["extra_probes"]])
        # 现状 parse("{:X}","FF") 抛 ValueError 不是目标契约，不许提取
        self.assertEqual(c["error_cases"], [])
        self.assertNotIn("format", c["identifiers"][:1])

    def test_real5_scenario_contract(self):
        c = extract_contract(task("real5_addict_freeze"))
        self.assertIn({"module": "addict", "name": "freeze",
                       "attr": "Dict.freeze"}, c["imports"])
        self.assertEqual(c["coverage"], "full")
        self.assertEqual(c["empty_fields"], [])
        self.assertTrue(all(e["raises"] == "KeyError"
                            for e in c["error_cases"]))
        self.assertTrue(any("scenario" in e for e in c["examples"]))
        self.assertTrue(c["extra_probes"])

    def test_empty_extraction_marked(self):
        c = extract_contract("请优化一下性能，没有具体接口。")
        self.assertEqual(c["coverage"], "empty")
        self.assertIn("imports", c["empty_fields"])
        self.assertIn("examples", c["empty_fields"])
        self.assertTrue(c["extraction"]["examples"]["empty"])
        self.assertEqual(c["extraction"]["examples"]["count"], 0)

    def test_error_cases_single_arg_only(self):
        multi = extract_contract(
            "新增 `combine(a, b)`，负数抛出 `ValueError`，"
            "非整数 float 抛出 `TypeError`。")
        self.assertEqual(multi["error_cases"], [])
        single = extract_contract(
            "新增 `scale(n)`，负数抛出 `ValueError`，"
            "非整数 float 抛出 `TypeError`。")
        self.assertEqual({e["raises"] for e in single["error_cases"]},
                         {"ValueError", "TypeError"})

    def test_from_import_alias_and_multiline(self):
        c = extract_contract(
            "新增 `alpha(x)` 与 `beta(y)`，须可导入：\n"
            "from pkg.mod import (\n    alpha as a,\n    beta,\n)\n")
        self.assertEqual({i["name"] for i in c["imports"]},
                         {"alpha", "beta"})


class AstSyncTest(unittest.TestCase):
    def test_all_ast_variants_and_comment_fake(self):
        src = ("# __all__ = ['ghost']\n"
               "__all__ = ('alpha',)\n"
               "__all__ += ['beta']\n"
               "__all__.append('gamma')\n"
               "__all__.extend(['delta'])\n"
               "s = \"__all__ = ['strfake']\"\n")
        self.assertEqual(_all_names_ast(src),
                         {"alpha", "beta", "gamma", "delta"})
        # 后赋值覆盖
        self.assertEqual(_all_names_ast(
            "__all__ = ['a']\n__all__ = ['b']\n"), {"b"})

    def test_pyi_ast_method_and_comment_fake(self):
        src = ("# def ghost(): ...\n"
               "def alpha(n: int) -> int: ...\n"
               "class Dict:\n"
               "    def freeze(self) -> None: ...\n")
        names = _pyi_names_ast(src)
        self.assertIn("alpha", names)
        self.assertIn("Dict.freeze", names)
        self.assertNotIn("ghost", names)


class GateProbeTest(unittest.TestCase):
    def make_repo(self, files):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(
            tmp, ignore_errors=True))
        for rel, content in files.items():
            path = os.path.join(tmp, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
        return tmp

    def probe(self, repo, contract, changed):
        return probe_functional(
            repo, contract["identifiers"], changed,
            signatures=contract["signatures"], contract=contract,
            baseline_index={"defined": {}, "modules": {},
                            "symbol_hashes": {}, "file_ast_hashes": {}})

    def test_exception_subclass_passes(self):
        repo = self.make_repo({"pkg.py": (
            "class MyValueError(ValueError): pass\n"
            "def scale(n):\n"
            "    if n < 0: raise MyValueError\n"
            "    if not isinstance(n, int): raise TypeError\n"
            "    return n * 2\n")})
        c = extract_contract(
            "新增 `scale(n)`：`scale(2) == 4`、`scale(3) == 6`、"
            "`scale(4) == 8`。负数抛出 `ValueError`；"
            "非整数 float 抛出 `TypeError`。")
        gate = self.probe(repo, c, ["pkg.py"])
        self.assertTrue(gate["passed"], gate)
        self.assertTrue(all(e["ok"] for e in
                            gate["contract_checks"]["error_cases"]))

    def test_lookup_table_blocked_by_unseen_probe(self):
        repo = self.make_repo({"pkg.py": (
            "def subfactorial(n):\n"
            "    if not isinstance(n, int): raise TypeError\n"
            "    if n < 0: raise ValueError\n"
            "    return {0: 1, 1: 0, 2: 1, 3: 2, 4: 9, 7: 1854}.get(n, 0)\n")})
        c = extract_contract(task("real1_subfactorial"))
        # 去掉同步要求，隔离查表判定
        c["requires_all"] = c["requires_pyi"] = False
        c["imports"] = [{"module": "pkg", "name": "subfactorial"}]
        gate = self.probe(repo, c, ["pkg.py"])
        self.assertFalse(gate["passed"], gate)
        self.assertTrue(gate["contract_checks"]["lookup_suspects"])
        self.assertIn("额外探针", gate["reason"])

    def test_empty_contract_marked_in_gate(self):
        repo = self.make_repo({"pkg.py": "def alpha(x):\n    return x + 1\n"})
        c = extract_contract("新增 `alpha(x)`。")
        gate = self.probe(repo, c, ["pkg.py"])
        self.assertEqual(gate["contract_checks"]["coverage"], "empty")
        self.assertIn("examples",
                      gate["contract_checks"]["extraction_empty"])


if __name__ == "__main__":
    unittest.main()
