#!/usr/bin/env bash
# InfiniLM 推理服务启动脚本：parser 写死必传 + 启动探针不过不放行。
#
# 坑（研究-InfiniLM与算力.md）：--tool-call-parser 默认 none，漏传则带 tools
# 的请求第一步就被拒；指定模型未公布，parser 必须按 checkpoint 的 chat
# template 选。本脚本把 parser 做成不可漏的启动项：
#   显式 --parser / TOOL_CALL_PARSER > 按模型路径自动推断（probe.py 同源逻辑）
#   > 推断不出或命中 deferred 清单直接报错并给修复提示，绝不以 none 启动。
# 启动后自动跑 deploy/probe.py 六样例探针，失败杀进程、打印诊断与日志尾部。
#
# 用法：
#   MODEL_PATH=/data/shared/models/<指定模型> ./start_model.sh [--daemon]
#   ./start_model.sh --model <路径> --port 8000 --parser hermes
#   ./start_model.sh --model <路径> --dry-run     # 只打印将执行的命令（离线可测）
# 环境变量：MODEL_PATH PORT HOST DEVICE TOOL_CALL_PARSER MAX_NEW_TOKENS TP
#           PYTHON_BIN INFINILM_SERVER LOG_FILE PID_FILE PROBE_WAIT_TIMEOUT
#           INFINILM_EXTRA_ARGS（空格分隔的额外服务端参数）
# 退出码：0 探针通过（daemon 已就绪/前台正常退出）/ 1 启动或探针失败 / 2 参数与配置错
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROBE_PY="$SCRIPT_DIR/probe.py"

MODEL_PATH="${MODEL_PATH:-}"
PORT="${PORT:-8000}"
HOST="${HOST:-127.0.0.1}"
DEVICE="${DEVICE:-nvidia}"
TOOL_CALL_PARSER="${TOOL_CALL_PARSER:-}"
MAX_NEW_TOKENS="${MAX_NEW_TOKENS:-8192}"
TP="${TP:-1}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
INFINILM_SERVER="${INFINILM_SERVER:-python/infinilm/server/inference_server.py}"
LOG_FILE="${LOG_FILE:-$SCRIPT_DIR/logs/infinilm.log}"
PID_FILE="${PID_FILE:-$SCRIPT_DIR/logs/infinilm.pid}"
PROBE_WAIT_TIMEOUT="${PROBE_WAIT_TIMEOUT:-300}"
DRY_RUN=0
DAEMON=0
EXTRA_ARGS=()

usage() {
    sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
    case "$1" in
        --model) MODEL_PATH="$2"; shift 2 ;;
        --port) PORT="$2"; shift 2 ;;
        --host) HOST="$2"; shift 2 ;;
        --device) DEVICE="$2"; shift 2 ;;
        --parser) TOOL_CALL_PARSER="$2"; shift 2 ;;
        --max-new-tokens) MAX_NEW_TOKENS="$2"; shift 2 ;;
        --tp) TP="$2"; shift 2 ;;
        --server-script) INFINILM_SERVER="$2"; shift 2 ;;
        --log-file) LOG_FILE="$2"; shift 2 ;;
        --pid-file) PID_FILE="$2"; shift 2 ;;
        --dry-run|--check-only) DRY_RUN=1; shift ;;
        --daemon) DAEMON=1; shift ;;
        -h|--help) usage; exit 0 ;;
        --) shift; EXTRA_ARGS+=("$@"); break ;;
        *) echo "[配置错] 未知参数: $1（--help 看用法）" >&2; exit 2 ;;
    esac
done
if [ -n "${INFINILM_EXTRA_ARGS:-}" ]; then
    # shellcheck disable=SC2206
    EXTRA_ARGS+=($INFINILM_EXTRA_ARGS)
fi

fail_config() { echo "[配置错] $1" >&2; echo "修复：$2" >&2; exit 2; }

# ------------------------------------------------------------ 预检
[ -n "$MODEL_PATH" ] || fail_config \
    "未给模型路径" "设 MODEL_PATH=<共享目录模型路径> 或 --model <路径>（指定模型公布后填共享目录路径，勿在私人目录下大模型）"
case "$PORT" in ''|*[!0-9]*) fail_config "端口不是数字: $PORT" "PORT 设 1-65535 的整数" ;; esac
if [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
    fail_config "端口越界: $PORT" "PORT 设 1-65535 的整数"
fi
case "$MAX_NEW_TOKENS" in ''|*[!0-9]*) fail_config "MAX_NEW_TOKENS 不是数字: $MAX_NEW_TOKENS" "设正整数，思考模型建议 >=8192" ;; esac
if [ "$MAX_NEW_TOKENS" -lt 2048 ]; then
    echo "[警告] MAX_NEW_TOKENS=$MAX_NEW_TOKENS 偏小：思考模型 reasoning 会吃掉预算、截断 tool call（finish_reason=length），建议 >=8192" >&2
fi
[ -f "$PROBE_PY" ] || fail_config "找不到探针 $PROBE_PY" "deploy/ 目录须与 probe.py 同包部署"
command -v "$PYTHON_BIN" >/dev/null 2>&1 || fail_config \
    "找不到 Python: $PYTHON_BIN" "设 PYTHON_BIN=<已装 InfiniLM 的解释器路径>"

# parser 解析：显式优先；none 明确拒绝；未给则按模型路径推断（与 probe.py 同源）
SUPPORTED_PARSERS="qwen3_coder hermes llama3_json mistral minicpm5 glm5 deepseek_v4 kimi_k3"
PARSER_SOURCE="显式配置"
if [ "$TOOL_CALL_PARSER" = "none" ]; then
    fail_config "--tool-call-parser=none 会拒绝一切带 tools 的请求，Agent 第一步就报错" \
        "按 checkpoint 的 chat template 选 parser：$SUPPORTED_PARSERS（probe.py --list-parsers 看对应模型）"
fi
if [ -z "$TOOL_CALL_PARSER" ]; then
    INFERRED="$("$PYTHON_BIN" "$PROBE_PY" --infer-parser "$MODEL_PATH" 2>/dev/null)"
    INFER_RC=$?
    if [ $INFER_RC -eq 3 ]; then
        fail_config "模型路径命中 deferred 清单（${INFERRED#deferred:}），InfiniLM 无原生 tool 格式适配器" \
            "不要硬上原生 tool_calls：切 ModelAdapter 第二档 JSON 指令模式，或向组委会确认指定模型适配说明"
    elif [ $INFER_RC -eq 0 ] && [ -n "$INFERRED" ]; then
        TOOL_CALL_PARSER="$INFERRED"
        PARSER_SOURCE="按模型路径自动推断，探针实测兜底"
    else
        fail_config "无法从模型路径推断 parser: $MODEL_PATH" \
            "显式传 --parser <parser>（按 chat template 选）：$SUPPORTED_PARSERS"
    fi
fi
case " $SUPPORTED_PARSERS " in
    *" $TOOL_CALL_PARSER "*) ;;
    *) fail_config "不支持的 parser: $TOOL_CALL_PARSER" \
        "只能选：$SUPPORTED_PARSERS（DeepSeek-V3/InternLM/Kimi-K2/MiniCPM4-MCP/Gemma 为 deferred 未支持）" ;;
esac

if [ "$DRY_RUN" -eq 0 ]; then
    [ -d "$MODEL_PATH" ] || fail_config \
        "模型目录不存在: $MODEL_PATH" "核对共享目录路径（/data/shared/models 或 /mnt/moark-models），模型文件不在私人目录下载"
    [ -f "$MODEL_PATH/config.json" ] || \
        echo "[警告] $MODEL_PATH 下无 config.json，确认这是 checkpoint 目录而非父目录" >&2
    [ -f "$INFINILM_SERVER" ] || fail_config \
        "找不到 InfiniLM 服务脚本: $INFINILM_SERVER" \
        "在 InfiniLM 仓库根目录运行，或设 INFINILM_SERVER=<inference_server.py 路径>；未装先按官方链装 InfiniCore+InfiniLM（ABI 须一致）"
fi

# ------------------------------------------------------------ 组装命令（parser 写死必传）
CMD=("$PYTHON_BIN" "$INFINILM_SERVER"
     --device "$DEVICE"
     --model="$MODEL_PATH"
     --tool-call-parser "$TOOL_CALL_PARSER"
     --max-new-tokens "$MAX_NEW_TOKENS"
     --tp "$TP"
     --host "$HOST"
     --port "$PORT")
if [ ${#EXTRA_ARGS[@]} -gt 0 ]; then
    CMD+=("${EXTRA_ARGS[@]}")
fi

echo "模型: $MODEL_PATH"
echo "parser: $TOOL_CALL_PARSER（$PARSER_SOURCE）"
echo "端点: http://$HOST:$PORT"
printf '启动命令:'
printf ' %q' "${CMD[@]}"
echo

if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] 只打印命令，未启动服务、未跑探针"
    exit 0
fi

# 端口占用预检：已有服务在听就别叠起第二个
ENDPOINT="http://$HOST:$PORT"
if "$PYTHON_BIN" "$PROBE_PY" --endpoint "$ENDPOINT" --health-check >/dev/null 2>&1; then
    echo "[启动失败] 端口 $PORT 已有服务在响应" >&2
    echo "修复：换 PORT，或先停旧进程（pid 文件 $PID_FILE）" >&2
    exit 1
fi

# ------------------------------------------------------------ 启动 + 探针门
mkdir -p "$(dirname "$LOG_FILE")" "$(dirname "$PID_FILE")"
echo "日志: $LOG_FILE"
nohup "${CMD[@]}" >>"$LOG_FILE" 2>&1 &
SERVER_PID=$!
echo "$SERVER_PID" > "$PID_FILE"

diagnose_and_kill() {
    echo "[启动失败] $1" >&2
    echo "--- 服务日志尾部（$LOG_FILE）---" >&2
    tail -n 60 "$LOG_FILE" >&2 2>/dev/null || true
    echo "--- 自诊断提示 ---" >&2
    if grep -qiE "address already in use|bind.*failed" "$LOG_FILE" 2>/dev/null; then
        echo "疑似端口占用：换 PORT 或停掉占用进程" >&2
    fi
    if grep -qiE "out of memory|cuda.*oom|显存" "$LOG_FILE" 2>/dev/null; then
        echo "疑似显存不足：调小 --max-new-tokens/KV blocks，或增大 TP，或换小量化 checkpoint" >&2
    fi
    if grep -qiE "ImportError|ModuleNotFoundError|undefined symbol|ABI" "$LOG_FILE" 2>/dev/null; then
        echo "疑似 InfiniCore/InfiniLM/PyTorch ABI 不一致或依赖未装：按官方链重装（INFINI_ROOT 同一前缀、--cxx11-abi 与 PyTorch 一致、pip install '.[server]'）" >&2
    fi
    if grep -qiE "tool.call|parser" "$LOG_FILE" 2>/dev/null; then
        echo "日志含 tool-call/parser 字样：核对 parser=$TOOL_CALL_PARSER 是否与 checkpoint chat template 对应（probe.py --list-parsers）" >&2
    fi
    kill "$SERVER_PID" 2>/dev/null || true
    sleep 1
    kill -9 "$SERVER_PID" 2>/dev/null || true
    rm -f "$PID_FILE"
    exit 1
}

echo "等待服务就绪（上限 ${PROBE_WAIT_TIMEOUT}s，冷启动计入预算）..."
DEADLINE=$(( $(date +%s) + PROBE_WAIT_TIMEOUT ))
while :; do
    if ! kill -0 "$SERVER_PID" 2>/dev/null; then
        diagnose_and_kill "服务进程已退出（pid $SERVER_PID），未通过启动探针"
    fi
    if "$PYTHON_BIN" "$PROBE_PY" --endpoint "$ENDPOINT" --health-check >/dev/null 2>&1; then
        break
    fi
    if [ "$(date +%s)" -ge "$DEADLINE" ]; then
        diagnose_and_kill "等待 ${PROBE_WAIT_TIMEOUT}s 服务仍未响应 $ENDPOINT"
    fi
    sleep 2
done

echo "服务已响应，跑协议探针六样例（普通/单工具/多工具/流式/非法JSON/未知工具）..."
MODEL_NAME="$(basename "$MODEL_PATH")"
PROBE_REPORT="$(dirname "$LOG_FILE")/probe-report.json"
if ! "$PYTHON_BIN" "$PROBE_PY" --endpoint "$ENDPOINT" --model "$MODEL_NAME" \
        --model-hint "$MODEL_PATH" --json-out "$PROBE_REPORT"; then
    diagnose_and_kill "协议探针未通过（诊断见上方探针输出，报告 $PROBE_REPORT），不放行进任务执行"
fi

echo "[就绪] 探针通过。Agent 环境变量："
echo "  export AGENT_MODEL_ENDPOINT=$ENDPOINT"
echo "  export AGENT_MODEL_NAME=$MODEL_NAME"
echo "  pid=$SERVER_PID pid文件=$PID_FILE 日志=$LOG_FILE 探针报告=$PROBE_REPORT"

if [ "$DAEMON" -eq 1 ]; then
    echo "[daemon] 服务后台运行，停止：kill \$(cat $PID_FILE)"
    exit 0
fi

echo "[前台] Ctrl-C 停止服务"
trap 'kill "$SERVER_PID" 2>/dev/null; rm -f "$PID_FILE"; exit 0' INT TERM
wait "$SERVER_PID"
RC=$?
rm -f "$PID_FILE"
if [ $RC -ne 0 ]; then
    echo "[启动失败] 服务进程退出码 $RC，日志尾部：" >&2
    tail -n 60 "$LOG_FILE" >&2 2>/dev/null || true
fi
exit $RC
