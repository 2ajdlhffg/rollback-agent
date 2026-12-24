# deploy/：InfiniLM 部署脚本 + 启动协议探针

状态（2026-12-24）：离线实物化完成，mock 端点全测通过；**InfiniLM 路径未真部署**——
指定模型未公布。练兵模型 Qwen3.8-27B 已于 2026-12-23 在 RTX 5090 上另路真部署
真跑（transformers 自写 OpenAI 兼容 API，非本目录路径，见 `docs/技术报告.md` §3.5）。
指定模型公布后按本文「公布后第一小时」走。

依据：队内研究笔记（2026-12-22 核 InfiniLM 官方
`docs/tool-calling.md`）。核心坑：`--tool-call-parser` 默认 `none` 拒绝带
tools 的请求；历史 `tool_call_id` 严格配对；`tool_choice=required` 只是
事后校验；schema 禁 `strict`/非本地 `$ref`（格式错 502）；思考模型预算
太短截断 tool call；DeepSeek-V3/InternLM/Kimi-K2/MiniCPM4-MCP/Gemma
原生格式 deferred 未支持。

## 文件

| 文件 | 职责 |
|---|---|
| `start_model.sh` | 启动 InfiniLM：parser 写死必传、模型路径/端口可配、启动探针不过不放行、失败自诊断+日志尾部 |
| `probe.py` | 协议探针六样例 + 失败自诊断 + 内置 mock 端点（离线可测）+ parser 推断（与启动脚本同源） |

## 启动

```bash
# 在 InfiniLM 仓库根目录（或设 INFINILM_SERVER 指向 inference_server.py）
MODEL_PATH=/data/shared/models/<指定模型> ./deploy/start_model.sh --daemon
# 可配：--port 8000 --host 127.0.0.1 --device nvidia --parser hermes
#       --max-new-tokens 8192 --tp 1 --log-file … --pid-file …
# 只看将执行的命令不启动：
./deploy/start_model.sh --model /data/shared/models/Qwen3-Coder-30B --dry-run
```

parser 选型顺序：显式 `--parser`/`TOOL_CALL_PARSER` > 按模型路径自动推断
> 推断不出或命中 deferred 清单直接报错（绝不以 `none` 启动）。
自动推断只是建议，最终以 checkpoint 的 chat template 为准，启动探针实测兜底；
推断错了探针会以 `parser_not_configured`/`tool_choice_not_honored` 暴露，
改 `--parser` 重启即可。

| parser | 对应模型（按 chat template） |
|---|---|
| `qwen3_coder` | Qwen3-Coder / Qwen3.5 |
| `hermes` | Qwen2.5-Instruct / Qwen3 / Hermes 模板 |
| `llama3_json` | Llama 3.1/3.3 |
| `mistral` | Mistral-7B-Instruct-v0.3（call ID 9 位，原样回传） |
| `minicpm5` | MiniCPM5-1B/2B |
| `glm5` | GLM-5.3 |
| `deepseek_v4` | DeepSeek-V4 Flash/Pro（保留官方 encoding 脚本） |
| `kimi_k3` | Kimi K3（call 序号与顺序一致） |
| — deferred | DeepSeek-V3 / InternLM / Kimi-K2 / MiniCPM4-MCP / Gemma → 切第二档 JSON 指令 |

探针通过后脚本打印 Agent 环境变量（`AGENT_MODEL_ENDPOINT`/`AGENT_MODEL_NAME`）；
探针失败杀进程、删 pid 文件、打印诊断与日志尾部，退出码 1，不进任务执行。
前台模式 Ctrl-C 停服务；`--daemon` 后台常驻，`kill $(cat logs/infinilm.pid)` 停。

## 探针六样例

```bash
python3 deploy/probe.py --endpoint http://127.0.0.1:8000 --model <模型名> \
  [--model-hint <模型路径>] [--json-out report.json]   # 退出码 0 过 / 1 败
python3 deploy/probe.py --mock                          # 离线：内置 mock 跑六样例
python3 deploy/probe.py --mock --mock-mode parser-none  # 离线演练失败诊断
python3 deploy/probe.py --list-parsers
```

| 样例 | 验什么 | 通过标准 |
|---|---|---|
| `plain_text` | 普通文本 | content 非空、非 length 截断 |
| `single_tool` | 单工具 | `tool_choice=required`+`parallel=false` 回 1 个合法 call |
| `multi_tool` | 多工具 | 并行回 ≥2 个 call、ID 不重复、参数全合法 |
| `streaming_split` | 流式切分 | SSE 分片重组（name/arguments 切片）后 call 合法、usage 到账 |
| `invalid_json` | 非法 JSON | 回合法 JSON，或畸形 arguments 被识别拒绝执行（标 `endpoint_malformed`），或服务端 502 拒绝 |
| `unknown_tool` | 未知工具 | 服务端拒绝/模型不调/未知 call 被识别拒绝，绝不越权执行 |

前四样是核心门必须干净通过；后两样是健壮性门，通过但报告会标
`endpoint_malformed` 样例——真实模型若频繁畸形，说明 parser 与模板不匹配。

## 失败自诊断（探针报告 `diagnosis.code`）

| code | 含义 | 修复方向 |
|---|---|---|
| `parser_not_configured` | parser 未设（none）或与模板不匹配，tools 被拒 | 显式传对的 `--tool-call-parser`，用本脚本启动防漏 |
| `model_unsupported_deferred` | 模型在 deferred 清单 | 切第二档 JSON 指令，不硬重试原生 |
| `schema_error` | schema 含 strict/非本地 $ref/结构错 | 去 strict、内联引用、扁平基础类型 |
| `budget_truncation` | `finish_reason=length`，reasoning 吃掉预算 | 调大 `--max-new-tokens`/请求 `max_tokens` |
| `tool_choice_not_honored` | required 回纯文本（只是事后校验） | 重试强化指令，仍败降级 JSON 解析；查 parser |
| `invalid_json_arguments` / `unknown_tool` | 畸形/未知 call 已拒绝执行 | 回传错误重试；频繁出现查 parser 匹配 |
| `history_id_mismatch` | 历史 ID 孤儿/重复/缺失 | call+result 成对截断，ID 原样回传 |
| `malformed_call_502` / `server_timeout_504` | 服务端校验失败/引擎超时 | 整轮成功再执行；查负载与超时上限 |
| `server_unreachable` | 服务没起/端口错 | 查进程、端口、容器内 127.0.0.1、日志尾部 |

启动脚本另对日志做关键词诊断：端口占用、显存不足、ABI/依赖不一致、
tool-call/parser 字样，各给一句修复提示。

## 离线测试

```bash
# 在包根目录跑（agent 为可执行文件，无 agent/ 子目录）
python3 -m unittest tests.test_deploy_probe -v
```

覆盖：parser 推断（含 deferred 不被误吞）、schema/ID 配对/call 校验、
SSE 切分重组、诊断映射、mock 六样例、七种 mock 故障模式
（parser-none/schema-error/truncated/plain-text-required/unsupported-model/
timeout/不可达）、启动脚本 dry-run 与 daemon 联调、探针失败杀进程。

## 指定模型公布后第一小时

1. 纸面核对：共享目录路径、config 的 model_type/上下文、chat template
   对照上表选 parser；命中 deferred 立刻切第二档。
2. `./deploy/start_model.sh --model <共享路径> --parser <选定> --daemon`
   ——探针六样例即 30–50 分钟段的 tool-call 链路验证（单/多/流式/畸形）。
3. 探针报告 `logs/probe-report.json` 入证据；记录冷启动时长与 usage 计量。
4. 探针全过再接 Agent 真实任务；不过按诊断表修，修不动当天切 JSON 档复测。
