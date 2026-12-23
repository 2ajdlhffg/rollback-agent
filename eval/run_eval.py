"""强基线对比跑分：同题跑 单次生成基线(--candidates off) vs 触发式全量。
首次运行计分：结果文件已存在则拒绝覆盖（防挑最好一次），--force 才重跑且标注。
用法：python3 eval/run_eval.py --model mock --out /tmp/eval-run1"""
import argparse
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MANIFEST = os.path.join(ROOT, "fixtures", "eval", "manifest.json")


def run_one(task, mode, model, workdir):
    repo = os.path.normpath(os.path.join(ROOT, "fixtures", "eval", task["repo"]))
    task_file = os.path.normpath(os.path.join(ROOT, "fixtures", "eval", task["task"]))
    hidden = os.path.normpath(os.path.join(ROOT, "fixtures", "eval", task["hidden"]))
    out = os.path.join(workdir, f"{task['id']}-{mode}")
    proc = subprocess.run(
        [sys.executable, os.path.join(ROOT, "agent"), "run", "--repo", repo,
         "--task", task_file, "--out", out, "--model", model,
         "--candidates", mode],
        capture_output=True, text=True, stdin=subprocess.DEVNULL)
    summary = {}
    sp = os.path.join(out, "summary.json")
    if os.path.exists(sp):
        summary = json.load(open(sp, encoding="utf-8"))
    acc = subprocess.run([sys.executable, hidden, os.path.join(out, "repo")],
                         capture_output=True, text=True)
    budget = summary.get("budget") or {}
    return {
        "task": task["id"], "mode": mode, "exit_code": proc.returncode,
        "status": summary.get("status"),
        "hidden_acceptance_passed": acc.returncode == 0,
        "new_failures": (summary.get("tests") or {}).get("new_failures"),
        "failure_class": summary.get("failure_class"),
        "candidates_tried": len(summary.get("candidates") or []),
        "model_calls": budget.get("model_calls"),
        "tokens": (budget.get("prompt_tokens") or 0)
        + (budget.get("completion_tokens") or 0),
        "tokens_estimated": budget.get("tokens_estimated"),
        "wall_seconds": summary.get("wall_seconds"),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="mock")
    ap.add_argument("--out", required=True, help="结果JSON路径（已存在拒绝覆盖）")
    ap.add_argument("--force", action="store_true", help="重跑并标注非首次")
    args = ap.parse_args()
    if os.path.exists(args.out) and not args.force:
        print(f"拒绝覆盖已有结果（首次运行计分）: {args.out}", file=sys.stderr)
        return 2
    manifest = json.load(open(MANIFEST, encoding="utf-8"))
    rows = []
    with tempfile.TemporaryDirectory() as d:
        for task in manifest["tasks"]:
            for mode in ("off", "triggered"):
                rows.append(run_one(task, mode, args.model, d))
    result = {"model": args.model, "first_run": not args.force, "rows": rows,
              "note": "mock只证明管道与计分口径，不证明模型能力"}
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    for r in rows:
        print(r)
    return 0


if __name__ == "__main__":
    sys.exit(main())
