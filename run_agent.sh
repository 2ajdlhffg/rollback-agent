#!/usr/bin/env bash
# 赛题一统一接口：./run_agent.sh --repo-path /workspace/repo --task-file /workspace/task.md --output-dir /workspace/output
# 代码修改最终保留在 repo-path，output-dir 生成 agent.log+summary等，退出码反映状态。
set -u
cd "$(dirname "$0")"
REPO=""; TASK=""; OUT=""; EXTRA=()
while [ $# -gt 0 ]; do case "$1" in
 --repo-path) REPO="$2"; shift 2;;
 --task-file) TASK="$2"; shift 2;;
 --output-dir) OUT="$2"; shift 2;;
 *) EXTRA+=("$1"); shift;;
esac; done
[ -n "$REPO" ] && [ -n "$TASK" ] && [ -n "$OUT" ] || { echo "参数错误: 须 --repo-path --task-file --output-dir" >&2; exit 2; }
mkdir -p "$OUT"
PY="${PYTHON:-python3}"
# pipeline产物先落output-dir/run，完成后同步回repo并生成agent.log
"$PY" ./agent run --repo "$REPO" --task "$TASK" --out "$OUT/run" "${EXTRA[@]}" >"$OUT/agent.log" 2>&1
CODE=$?
"$PY" - "$REPO" "$OUT" "$CODE" <<'PYEOF'
import os,shutil,sys,json
repo,out,code=os.path.abspath(sys.argv[1]),os.path.abspath(sys.argv[2]),sys.argv[3]
work=os.path.join(out,"run","repo")
log=open(os.path.join(out,"agent.log"),"a",encoding="utf-8")
if os.path.isdir(work):
    # 同步修改/新增/删除回repo（保留.git）
    for root,dirs,files in os.walk(work):
        dirs[:]=[d for d in dirs if d not in (".git","__pycache__")]
        rel=os.path.relpath(root,work); dest=os.path.join(repo,rel) if rel!="." else repo
        os.makedirs(dest,exist_ok=True)
        for f in files: shutil.copy2(os.path.join(root,f),os.path.join(dest,f))
    for root,dirs,files in os.walk(repo):
        dirs[:]=[d for d in dirs if d not in (".git","__pycache__")]
        rel=os.path.relpath(root,repo)
        for f in files:
            if not os.path.exists(os.path.join(work,rel,f)):
                os.remove(os.path.join(root,f)); log.write(f"deleted {os.path.join(rel,f)}\n")
    log.write("code changes synced back to repo-path\n")
for name in ("summary.json","report.md","changes.patch","ledger.jsonl","budget.json"):
    src=os.path.join(out,"run",name)
    if os.path.exists(src): shutil.copy2(src,os.path.join(out,name))
log.write(f"exit_code={code}\n"); log.close()
PYEOF
cat "$OUT/agent.log"
exit $CODE
