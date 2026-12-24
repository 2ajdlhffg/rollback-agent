"""建集验收四步：①基线既有测试状态在案 ②隐藏验收在基线必失败
③gold 补丁应用后隐藏验收必通过且既有测试无新增失败
④gold 补丁后自家功能门必过（契约合成与 gold 一致性，real5 P0：
场景 base 不落键时 gold 也过不了功能门，前三步查不出来）。
用法：python3 eval/verify_evalset.py（在 agent/ 目录下）

既有测试口径：manifest 任务可选 existing_tests 配置，缺省为
unittest discover -s tests -p test_*.py（冒烟题原口径不变）。
真实 PR 题按仓库布局声明 runner/dir/pattern/modules/pythonpath：
  {"runner": "unittest", "dir": "src/croniter/tests", "top": "src",
   "pattern": "test_*.py", "pythonpath": ["src"]}
  {"runner": "function", "modules": ["tests.test_strutils"]}
function runner 见 eval/run_function_tests.py（pytest 函数式测试）。"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
from rollback_agent.editor import Editor  # noqa: E402
from rollback_agent.gates import collect_symbol_index, probe_functional  # noqa: E402
from rollback_agent.planner import extract_contract  # noqa: E402

MANIFEST = os.path.join(ROOT, "fixtures", "eval", "manifest.json")


def run(argv, cwd, env_extra=None):
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, env=env)
    return p.returncode, (p.stdout + p.stderr).strip()


def run_existing_tests(task, work):
    """按 manifest existing_tests 配置跑既有测试，返回 (rc, 末行摘要)。"""
    cfg = task.get("existing_tests") or {}
    pythonpath = cfg.get("pythonpath") or []
    env = {}
    if pythonpath:
        env["PYTHONPATH"] = os.pathsep.join(
            os.path.join(work, p) for p in pythonpath)
    if cfg.get("runner") == "function":
        argv = [sys.executable,
                os.path.join(ROOT, "eval", "run_function_tests.py"), work]
        for p in pythonpath:
            argv += ["--pythonpath", p]
        argv += cfg["modules"]
        rc, out = run(argv, work, env)
    else:
        argv = [sys.executable, "-m", "unittest", "discover",
                "-s", cfg.get("dir", "tests"),
                "-p", cfg.get("pattern", "test_*.py")]
        if cfg.get("top"):
            argv += ["-t", cfg["top"]]
        rc, out = run(argv, work, env)
    lines = [ln for ln in out.splitlines() if ln.strip()]
    # unittest 摘要在倒数第二行（Ran N tests），末行是 OK/FAILED；合并展示
    detail = " / ".join(lines[-2:]) if len(lines) >= 2 else (lines[-1] if lines else "")
    return rc, detail


def verify(task):
    base = os.path.normpath(os.path.join(ROOT, "fixtures", "eval", task["repo"]))
    hidden = os.path.normpath(os.path.join(ROOT, "fixtures", "eval", task["hidden"]))
    rows = []
    with tempfile.TemporaryDirectory() as d:
        work = os.path.join(d, "repo")
        shutil.copytree(base, work, ignore=shutil.ignore_patterns("__pycache__"))
        # ① 基线既有测试
        rc, detail = run_existing_tests(task, work)
        rows.append(("baseline_existing_tests", rc == 0, detail))
        # ② 隐藏验收基线必失败
        rc, out = run([sys.executable, hidden, work], d)
        rows.append(("hidden_fails_on_baseline", rc != 0,
                     out.splitlines()[-1] if out else ""))
        # ③ gold 补丁后必通过（无 gold 的题用 mock 冒烟补丁验证，标注）
        if task.get("gold_patch"):
            gold = open(os.path.normpath(os.path.join(
                ROOT, "fixtures", "eval", task["gold_patch"])), encoding="utf-8").read()
            baseline_index = collect_symbol_index(work)
            done = Editor(work).apply_patch(gold)
            rc, out = run([sys.executable, hidden, work], d)
            rows.append(("hidden_passes_after_gold", rc == 0,
                         out.splitlines()[-1] if out else ""))
            rc, detail = run_existing_tests(task, work)
            rows.append(("existing_tests_after_gold", rc == 0, detail))
            # ④ gold 后功能门必过：契约从任务原文提取，与流水线同口径
            task_text = open(os.path.normpath(os.path.join(
                ROOT, "fixtures", "eval", task["task"])),
                encoding="utf-8").read()
            contract = extract_contract(task_text)
            gate = probe_functional(
                work, contract["identifiers"],
                [r["path"] for r in done],
                signatures=contract.get("signatures"),
                contract=contract, baseline_index=baseline_index)
            rows.append(("functional_gate_passes_after_gold",
                         bool(gate.get("passed")),
                         str(gate.get("reason") or "")[:200]))
        else:
            rows.append(("hidden_passes_after_gold", None,
                         "无gold补丁，由mock冒烟闭环覆盖（见tests/test_smoke_e2e）"))
    return rows


def main():
    manifest = json.load(open(MANIFEST, encoding="utf-8"))
    all_ok = True
    for task in manifest["tasks"]:
        print(f"== {task['id']} ({task['layer']}/{task['type']}/{task['provenance']})")
        for name, ok, detail in verify(task):
            mark = "SKIP" if ok is None else ("PASS" if ok else "FAIL")
            if ok is False:
                all_ok = False
            print(f"  [{mark}] {name}: {detail}")
    print("建集验收:", "全部通过" if all_ok else "有失败，题目不得入集")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
