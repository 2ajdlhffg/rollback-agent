"""real2 strip 探针：首尾空白忽略散文合成等效探针，门禁拦不 strip 实现。"""
import os
import shutil
import tempfile
import unittest

from rollback_agent.gates import probe_functional
from rollback_agent.planner import extract_contract

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def task():
    with open(os.path.join(
            ROOT, "fixtures", "eval", "real2_human_readable_list",
            "TASK.md"), encoding="utf-8") as f:
        return f.read()


IMPL = '''
def human_readable_list(items, delimiter=',', conjunction='and', *,
                        oxford=True):
    items = list(items)
    {strip}
    if not items:
        return ''
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{{items[0]}} {{conjunction}} {{items[1]}}"
    head = (delimiter + ' ').join(items[:-1])
    sep = delimiter if oxford else ''
    return f"{{head}}{{sep}} {{conjunction}} {{items[-1]}}"
'''


class StripProbeTest(unittest.TestCase):
    def test_extraction_has_strip_equiv_probes(self):
        probes = [p for p in extract_contract(task())["extra_probes"]
                  if p["kind"] == "strip_equiv"]
        self.assertEqual(
            {(tuple(p["kwargs"].items()), p["expected"]) for p in probes},
            {((("delimiter", " ; "),), "apple; banana; and cherry"),
             ((("conjunction", " or "),), "apple, banana, or cherry"),
             ((("delimiter", " , "),), "apple, banana, and cherry"),
             ((("conjunction", " and "),), "apple, banana, and cherry")})

    def test_no_strip_prose_no_probe(self):
        c = extract_contract(
            "新增 `joiner(items, delimiter=',')`："
            "`joiner(['a', 'b', 'c'], delimiter=';')` → `'a; b; c'`。")
        self.assertFalse([p for p in c["extra_probes"]
                          if p["kind"] == "strip_equiv"])

    def _gate(self, strip_line):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        os.makedirs(os.path.join(tmp, "boltons"))
        open(os.path.join(tmp, "boltons", "__init__.py"), "w").close()
        with open(os.path.join(tmp, "boltons", "strutils.py"), "w",
                  encoding="utf-8") as f:
            f.write(IMPL.format(strip=strip_line))
        c = extract_contract(task())
        return probe_functional(
            tmp, c["identifiers"], ["boltons/strutils.py"],
            signatures=c["signatures"], contract=c,
            baseline_index={"defined": {}, "modules": {},
                            "symbol_hashes": {}, "file_ast_hashes": {}})

    def test_no_strip_impl_blocked_by_gate(self):
        gate = self._gate("")
        self.assertFalse(gate["passed"], gate)
        bad = [p for p in gate["contract_checks"]["extra_probes"]
               if not p["ok"]]
        self.assertTrue(any(p["kind"] == "strip_equiv" for p in bad), bad)

    def test_strip_impl_passes_gate(self):
        gate = self._gate(
            "delimiter = delimiter.strip()\n"
            "    conjunction = conjunction.strip()")
        self.assertTrue(gate["passed"], gate)


if __name__ == "__main__":
    unittest.main()
