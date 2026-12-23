#!/usr/bin/env bash
# 回滚派 Agent 安装检查：零第三方依赖，只验 Python 版本与文件完整性。
set -euo pipefail
cd "$(dirname "$0")"
PY="${PYTHON:-python3}"
command -v "$PY" >/dev/null || { echo "FAIL: 找不到 $PY，请安装 Python 3.10+"; exit 5; }
"$PY" - <<'PYEOF'
import sys
print(f"python {sys.version.split()[0]}")
if sys.version_info < (3, 10):
    print("FAIL: 需要 Python >= 3.10"); sys.exit(5)
PYEOF
for f in agent rollback_agent/cli.py rollback_agent/pipeline.py fixtures/toy_repo/TASK.md; do
  [ -f "$f" ] || { echo "FAIL: 缺文件 $f"; exit 5; }
done
chmod +x agent
"$PY" -c "import rollback_agent; print('rollback_agent', rollback_agent.__version__)"
echo "OK: 零第三方依赖，无需 pip install。下一步 ./run.sh"
