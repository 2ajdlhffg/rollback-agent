#!/usr/bin/env bash
# 评审一键复现（约1分钟）：单测 -> mock冒烟 -> 隐藏验收 -> 失败样例对照。
# mock 只证明管道与证据形态，不证明真实模型能力。
set -euo pipefail
cd "$(dirname "$0")"
PY="${PYTHON:-python3}"
./install.sh
echo "== 1/4 全量单测 =="
"$PY" -m unittest discover -s tests 2>&1 | tail -n 3
OUT="$(mktemp -d)/smoke-out"
echo "== 2/4 mock 冒烟（truncate） =="
./agent run --repo fixtures/toy_repo --task fixtures/toy_repo/TASK.md --out "$OUT" --model mock
echo "== 3/4 隐藏验收（Agent 不可见，独立判分） =="
"$PY" fixtures/hidden/test_acceptance_truncate.py "$OUT/repo" 2>&1 | tail -n 3
echo "== 4/4 失败样例对照（应 incomplete / 退出码4 / 产物齐全） =="
FAIL_OUT="$(mktemp -d)/fail-out"
printf '# 功能任务\n\n为 textkit 新增函数 `frobnicate_xyz(value, scale=2)`，返回 value*scale。须可从包顶层导入。\n' > /tmp/agent-fail-task.md
set +e; ./agent run --repo fixtures/toy_repo --task /tmp/agent-fail-task.md --out "$FAIL_OUT" --model mock; code=$?; set -e
[ "$code" = "4" ] || { echo "FAIL: 失败样例退出码=$code 期望4"; exit 1; }
"$PY" - "$OUT" "$FAIL_OUT" <<'PYEOF'
import json,sys
for label,path in [("冒烟",sys.argv[1]),("失败样例",sys.argv[2])]:
    d=json.load(open(f"{path}/summary.json"))
    print(label, d["status"], "failure_class=",d.get("failure_class"),
          "mock=",d["model"].get("mock"), "calls=",d["budget"]["model_calls"],
          "new_failures=",d["tests"]["new_failures"])
PYEOF
echo "OK: 一键复现通过。真实模型跑法见 README「真实模型」与 deploy/README.md"
