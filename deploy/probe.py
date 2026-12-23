#!/usr/bin/env python3
"""InfiniLM 协议探针：启动后自检 + 失败自诊断，离线可测。

背景（研究-InfiniLM与算力.md，2026-12-22 核官方 docs/tool-calling.md）：
- InfiniLM 内置 OpenAI 式 tool_calls，启动必须带 --tool-call-parser，
  默认 none 会拒绝声明了 tools 的请求。
- parser 覆盖 qwen3_coder/hermes/llama3_json/mistral/minicpm5/glm5/
  deepseek_v4/kimi_k3（按 checkpoint 的 chat template 选）；
  DeepSeek-V3/InternLM/Kimi-K2/MiniCPM4-MCP/Gemma 原生格式 deferred 未支持，
  命中时应切 ModelAdapter 第二档 JSON 指令，不要硬重试原生路径。
- 历史 tool_call_id 严格配对；tool_choice=required 只是事后校验不保证发 call；
  schema 禁 strict 与非本地 $ref（格式错普通响应 502、SSE 发 error 事件）；
  思考模型输出预算太短会把 tool call 截断（finish_reason=length）。

六样例：普通文本 / 单工具 / 多工具 / 流式切分 / 非法JSON / 未知工具。
前四样是核心门（必须干净通过）；后两样是健壮性门：端点回了畸形 call 时，
探针必须识别、拒绝执行并给出诊断，算通过但在报告里标 endpoint_malformed。

离线用法：
    python3 probe.py --mock                # 内置 mock 端点跑六样例
    python3 probe.py --serve-mock --port 18000 [--mock-mode parser-none]
真实端点：
    python3 probe.py --endpoint http://127.0.0.1:8000 --model <模型名>
退出码：0 全部通过 / 1 探针失败（报告含诊断）/ 2 参数错。
纯标准库，零第三方依赖。
"""
import argparse
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------- parser 表

SUPPORTED_PARSERS = {
    "qwen3_coder": "Qwen3-Coder / Qwen3.5（<tool_call><function=…>）",
    "hermes": "Qwen2.5-Instruct / Qwen3 / Hermes 模板（<tool_call>{json}</tool_call>）",
    "llama3_json": "Llama 3.1/3.3（JSON name+parameters）",
    "mistral": "Mistral-7B-Instruct-v0.3（[TOOL_CALLS] 数组，call ID 9 位字母数字）",
    "minicpm5": "MiniCPM5-1B/2B（XML <function name=…>）",
    "glm5": "GLM-5.3（<tool_call>name<arg_key>…）",
    "deepseek_v4": "DeepSeek-V4 Flash/Pro（DSML，需保留官方 encoding 脚本）",
    "kimi_k3": "Kimi K3（XTML，call 序号须与顺序一致）",
}

# deferred 未支持：(正则, 展示名)。顺序在支持表之前判，避免 kimi-k2 被 kimi 误吞。
DEFERRED_PATTERNS = [
    (r"deepseek[-_ ]?v3", "DeepSeek-V3"),
    (r"internlm", "InternLM"),
    (r"kimi[-_ ]?k2", "Kimi-K2"),
    (r"minicpm[-_ ]?4", "MiniCPM4-MCP"),
    (r"gemma", "Gemma"),
]

# 模型名/路径 → parser 的启发式。只作启动脚本自动选型的建议，
# 最终以 checkpoint 的 chat template 为准，启动探针会实测兜底。
PARSER_HINTS = [
    (r"qwen3[-_ ]?coder|qwen3\.5", "qwen3_coder"),
    (r"deepseek[-_ ]?v4", "deepseek_v4"),
    (r"kimi[-_ ]?k3", "kimi_k3"),
    (r"minicpm[-_ ]?5", "minicpm5"),
    (r"glm[-_ ]?5", "glm5"),
    (r"mistral", "mistral"),
    (r"llama[-_ ]?3(\.[13])?", "llama3_json"),
    (r"qwen2\.5|qwen3|hermes", "hermes"),
]


def infer_parser(model_hint):
    """按模型名/路径推断 parser。返回 (parser|None, deferred展示名|None)。"""
    text = (model_hint or "").lower()
    for pattern, label in DEFERRED_PATTERNS:
        if re.search(pattern, text):
            return None, label
    for pattern, parser in PARSER_HINTS:
        if re.search(pattern, text):
            return parser, None
    return None, None


# ---------------------------------------------------------------- 诊断目录

DIAGNOSIS_CATALOG = {
    "parser_not_configured": (
        "服务端拒绝带 tools 的请求，疑似 --tool-call-parser 未设（默认 none）或与模型模板不匹配",
        "重启服务并显式传 --tool-call-parser <与 checkpoint chat template 对应的 parser>；"
        "用 deploy/start_model.sh 启动可避免漏传。可用 parser 见 probe.py --list-parsers"),
    "model_unsupported_deferred": (
        "指定模型在 InfiniLM deferred 清单内（DeepSeek-V3/InternLM/Kimi-K2/MiniCPM4-MCP/Gemma），原生 tool 格式无适配器",
        "不要硬重试原生 tool_calls；切 ModelAdapter 第二档 JSON 指令模式（model.py 三档解析），"
        "或向组委会确认指定模型是否另有适配说明"),
    "schema_error": (
        "工具 schema 被服务端拒绝（strict:true / 非本地 $ref / 结构不合法都会触发，格式错回 502）",
        "去掉 strict、把 $ref 内联展开、参数扁平化只用基础类型（string/int/bool），复杂结构拆多工具"),
    "budget_truncation": (
        "输出预算耗尽（finish_reason=length），思考模型的 reasoning 吃掉了 tool call 的预算",
        "调大服务端 --max-new-tokens 与请求 max_tokens 给推理留足预算；"
        "或降低 reasoning_effort/关 enable_thinking（各模型取值不同，GLM-5.3 可能忽略）"),
    "tool_choice_not_honored": (
        "tool_choice=required 但模型回了纯文本：required 只是生成后校验，不是约束解码",
        "Agent 侧处理「要求工具但回文本」：重试一轮并强化指令，仍失败降级 JSON 指令解析；"
        "同时检查 parser 是否与模板匹配（parser 错也会表现为不发 call）"),
    "invalid_json_arguments": (
        "tool call 的 arguments 不是合法 JSON 对象，客户端已拒绝执行",
        "不要执行该 call；把解析错误回传模型重试。频繁出现说明 parser 与模型模板不匹配或预算截断"),
    "unknown_tool": (
        "模型调用了未声明的工具名，客户端已拒绝执行",
        "不要执行；回传可用工具清单重试。检查 tools 数组是否完整转发、parser 是否串话"),
    "history_id_mismatch": (
        "历史消息 tool_call_id 配对错误（缺失/重复/无关 ID 在生成前被服务端拒绝）",
        "历史截断以「call+result 成对」为原子单位，ID 原样回传（Mistral 9 位格式不要改写）"),
    "malformed_call_502": (
        "服务端校验 tool call 失败回 502（普通响应）/ SSE error 事件",
        "等整轮成功完成再执行工具；检查 arguments 是否超 schema、XML 转义、参数过长；重试有上限"),
    "server_timeout_504": (
        "引擎超时（HTTP 504 / SSE timeout_error），不是成功响应",
        "查服务端负载与单轮生成长度；调大客户端超时并对重试设上限，不要把超时当空回复继续"),
    "server_unreachable": (
        "模型服务不可达（连接拒绝/超时/响应非 JSON）",
        "确认服务进程活着、端口与 --host 正确；容器内用 127.0.0.1，外部访问走 SSH 隧道；看服务日志尾部"),
    "multi_tool_missing": (
        "要求并行多工具但只回了不足数量的 call",
        "确认没设 parallel_tool_calls=false；模型能力不足时改单步串行执行（回滚粒度反而更细）"),
    "streaming_error": (
        "SSE 流中出现 error 事件或分片重组后 arguments 不合法",
        "流式下 call 完整且过校验后才执行；Llama/Mistral 无闭合标记的 JSON 要等整轮结束"),
    "empty_response": (
        "响应为空（无 content 也无 tool_calls）",
        "查模型是否加载完成、prompt 是否被模板吞掉、预算是否被 reasoning 占满"),
    "unexpected_response": (
        "响应结构不符合 OpenAI Chat Completions 约定",
        "对照 docs/tool-calling.md 核接口路径（/v1/chat/completions）与字段；保存原始响应排查"),
}


def make_diagnosis(code, evidence=""):
    summary, fix = DIAGNOSIS_CATALOG.get(code, DIAGNOSIS_CATALOG["unexpected_response"])
    return {"code": code, "summary": summary, "fix": fix,
            "evidence": (evidence or "")[:400]}


def diagnose_http(status, body_text):
    """把 HTTP 错误映射到诊断。顺序重要：先具体后笼统。"""
    text = (body_text or "").lower()
    if status == 504 or "timeout_error" in text:
        return make_diagnosis("server_timeout_504", body_text)
    if "tool_call_id" in text or "tool call id" in text:
        return make_diagnosis("history_id_mismatch", body_text)
    if any(k in text for k in ("strict", "$ref", "schema", "json schema")):
        return make_diagnosis("schema_error", body_text)
    if any(k in text for k in ("tool-call-parser", "tool_call_parser",
                               "parser is none", "tools are not supported",
                               "tool calling is not enabled", "no tool")):
        return make_diagnosis("parser_not_configured", body_text)
    if any(k in text for k in ("deferred", "not supported", "unsupported model")):
        return make_diagnosis("model_unsupported_deferred", body_text)
    if status == 502:
        return make_diagnosis("malformed_call_502", body_text)
    if status in (400, 422) and "tool" in text:
        return make_diagnosis("parser_not_configured", body_text)
    return make_diagnosis("unexpected_response", f"HTTP {status}: {body_text}")


# ---------------------------------------------------------------- 校验器

def validate_tool_schemas(tools):
    """发送前自检工具 schema：禁 strict、禁非本地 $ref。返回错误字符串列表。"""
    errors = []

    def walk(node, path):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "strict" and value:
                    errors.append(f"{path}.strict=true 会被 InfiniLM 拒绝，删掉 strict")
                if key == "$ref" and isinstance(value, str) and not value.startswith("#/"):
                    errors.append(f"{path}.$ref={value!r} 是非本地引用，会被拒绝，内联展开")
                walk(value, f"{path}.{key}")
        elif isinstance(node, list):
            for i, item in enumerate(node):
                walk(item, f"{path}[{i}]")

    for tool in tools or []:
        fn = (tool or {}).get("function") or {}
        if not fn.get("name"):
            errors.append("工具缺 function.name")
        params = fn.get("parameters")
        if params is not None and params.get("type") != "object":
            errors.append(f"工具 {fn.get('name')} parameters.type 应为 object")
        walk(tool, f"tool[{fn.get('name', '?')}]")
    return errors


def validate_tool_calls(calls, allowed_names):
    """校验响应 tool_calls。返回 (解析好的 [{id,name,arguments(dict)}], [诊断])。

    任一 call 不合格整批拒绝（不执行半批），与服务端「校验后才发 call」对齐。
    """
    parsed, diagnoses, seen_ids = [], [], set()
    for call in calls or []:
        fn = (call or {}).get("function") or {}
        name, call_id = fn.get("name"), call.get("id")
        if not call_id:
            diagnoses.append(make_diagnosis("unexpected_response", f"tool call 缺 id: {call}"))
            continue
        if call_id in seen_ids:
            diagnoses.append(make_diagnosis("history_id_mismatch", f"tool call id 重复: {call_id}"))
            continue
        seen_ids.add(call_id)
        if name not in allowed_names:
            diagnoses.append(make_diagnosis(
                "unknown_tool", f"调用了未声明工具 {name!r}，可用: {sorted(allowed_names)}"))
            continue
        raw_args = fn.get("arguments")
        if isinstance(raw_args, dict):
            args = raw_args
        else:
            try:
                args = json.loads(raw_args or "")
            except (json.JSONDecodeError, TypeError):
                diagnoses.append(make_diagnosis(
                    "invalid_json_arguments", f"{name} arguments 非法 JSON: {raw_args!r}"))
                continue
        if not isinstance(args, dict):
            diagnoses.append(make_diagnosis(
                "invalid_json_arguments", f"{name} arguments 不是 JSON 对象: {raw_args!r}"))
            continue
        parsed.append({"id": call_id, "name": name, "arguments": args})
    if diagnoses:
        return [], diagnoses
    return parsed, []


def validate_history_pairing(messages, require_complete=False):
    """历史 ID 配对校验：tool 结果必须对应先前 assistant 的 call，不许孤儿/重复；
    require_complete=True 时每个 call 还必须有结果（续聊发送前用）。"""
    diagnoses, call_ids, answered = [], [], set()
    for msg in messages or []:
        if msg.get("role") == "assistant":
            for call in msg.get("tool_calls") or []:
                if call.get("id"):
                    call_ids.append(call["id"])
        elif msg.get("role") == "tool":
            tid = msg.get("tool_call_id")
            if tid not in call_ids:
                diagnoses.append(make_diagnosis(
                    "history_id_mismatch", f"tool 结果 id {tid!r} 无对应 call"))
            elif tid in answered:
                diagnoses.append(make_diagnosis(
                    "history_id_mismatch", f"tool 结果 id {tid!r} 重复回传"))
            answered.add(tid)
    if require_complete:
        for cid in call_ids:
            if cid not in answered:
                diagnoses.append(make_diagnosis(
                    "history_id_mismatch", f"call {cid!r} 缺 tool 结果，服务端会在生成前拒绝"))
    return diagnoses


def parse_sse(text):
    """重组 SSE 分片。返回 (message, finish_reason, usage, error诊断|None)。

    tool_calls 按 index 累积：id/name/arguments 都可能被切成多片。
    """
    content, reasoning, calls_by_index = [], [], {}
    finish_reason, usage, error = None, None, None
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        try:
            chunk = json.loads(payload)
        except json.JSONDecodeError:
            error = make_diagnosis("streaming_error", f"SSE 分片非 JSON: {payload[:200]}")
            continue
        if chunk.get("error"):
            err = chunk["error"]
            code = "server_timeout_504" if "timeout" in json.dumps(err).lower() \
                else "streaming_error"
            error = make_diagnosis(code, json.dumps(err, ensure_ascii=False))
            continue
        if chunk.get("usage"):
            usage = chunk["usage"]
        for choice in chunk.get("choices") or []:
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta") or choice.get("message") or {}
            if delta.get("content"):
                content.append(delta["content"])
            if delta.get("reasoning_content"):
                reasoning.append(delta["reasoning_content"])
            for frag in delta.get("tool_calls") or []:
                slot = calls_by_index.setdefault(
                    frag.get("index", 0),
                    {"id": "", "type": "function",
                     "function": {"name": "", "arguments": ""}})
                if frag.get("id"):
                    slot["id"] = frag["id"]
                fn = frag.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] += fn["name"]
                if fn.get("arguments"):
                    slot["function"]["arguments"] += fn["arguments"]
    message = {"role": "assistant", "content": "".join(content),
               "reasoning_content": "".join(reasoning),
               "tool_calls": [calls_by_index[k] for k in sorted(calls_by_index)] or None}
    return message, finish_reason, usage, error


# ---------------------------------------------------------------- 探针客户端

# 探针工具：扁平 schema、无 strict、无 $ref（坑 4 的正面示范）
PROBE_TOOLS = [
    {"type": "function", "function": {
        "name": "read_file", "description": "读取仓库内文件",
        "parameters": {"type": "object",
                       "properties": {"path": {"type": "string"}},
                       "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "list_dir", "description": "列出目录内容",
        "parameters": {"type": "object",
                       "properties": {"path": {"type": "string"}},
                       "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "echo_text", "description": "原样回显文本",
        "parameters": {"type": "object",
                       "properties": {"text": {"type": "string"}},
                       "required": ["text"]}}},
]
ALLOWED_NAMES = {t["function"]["name"] for t in PROBE_TOOLS}


class ProbeTransportError(Exception):
    def __init__(self, diagnosis):
        super().__init__(diagnosis["summary"])
        self.diagnosis = diagnosis


class ProbeClient:
    def __init__(self, endpoint, model="default", timeout=120):
        base = (endpoint or "").rstrip("/")
        if base.endswith("/v1"):
            base = base[:-3]
        self.endpoint = base
        self.model = model
        self.timeout = timeout

    def _request(self, path, body=None):
        req = urllib.request.Request(
            self.endpoint + path,
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            headers={"Content-Type": "application/json"},
            method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            raise ProbeTransportError(
                make_diagnosis("server_unreachable", f"{self.endpoint}{path}: {e}")) from e

    def health(self):
        """任意 HTTP 响应都算服务在听（InfiniLM 未必挂 /v1/models），连接拒绝才算没起。"""
        try:
            status, _ = self._request("/v1/models")
            return True, status
        except ProbeTransportError:
            return False, None

    def chat(self, messages, tools=None, tool_choice=None, stream=False,
             max_tokens=4096, parallel=None):
        body = {"model": self.model, "messages": messages,
                "max_tokens": max_tokens, "stream": stream}
        if tools:
            body["tools"] = tools
        if tool_choice is not None:
            body["tool_choice"] = tool_choice
        if parallel is not None:
            body["parallel_tool_calls"] = parallel
        if stream:
            body["stream_options"] = {"include_usage": True}
        status, raw = self._request("/v1/chat/completions", body)
        if stream and status == 200:
            message, finish, usage, error = parse_sse(raw)
            return {"status": status, "message": message, "finish_reason": finish,
                    "usage": usage, "stream_error": error, "raw": raw[:2000]}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = None
        if status != 200 or data is None:
            return {"status": status, "message": None, "finish_reason": None,
                    "usage": None, "stream_error": None, "raw": raw[:2000],
                    "diagnosis": diagnose_http(status, raw)}
        choice = (data.get("choices") or [{}])[0]
        return {"status": status, "message": choice.get("message") or {},
                "finish_reason": choice.get("finish_reason"),
                "usage": data.get("usage"), "stream_error": None,
                "raw": raw[:2000]}


def _case_result(name, ok, detail, diagnosis=None, malformed=False, started=None):
    return {"case": name, "status": "pass" if ok else "fail", "detail": detail,
            "diagnosis": diagnosis, "endpoint_malformed": malformed,
            "latency_ms": int((time.time() - started) * 1000) if started else None}


def _check_calls(resp, expect_names, case, started, required=True):
    """核心门共用判定：HTTP 错 / 截断 / required 回文本 / call 校验。"""
    if resp["status"] != 200:
        return _case_result(case, False, f"HTTP {resp['status']}",
                            resp.get("diagnosis"), started=started), []
    if resp.get("stream_error"):
        return _case_result(case, False, "SSE error 事件",
                            resp["stream_error"], started=started), []
    msg = resp["message"] or {}
    if resp["finish_reason"] == "length":
        evidence = f"finish_reason=length reasoning={len(msg.get('reasoning_content') or '')}字"
        return _case_result(case, False, "输出被预算截断",
                            make_diagnosis("budget_truncation", evidence),
                            started=started), []
    calls = msg.get("tool_calls") or []
    if not calls:
        code = "tool_choice_not_honored" if required else "empty_response"
        return _case_result(case, False, "未返回 tool_calls",
                            make_diagnosis(code, (msg.get("content") or "")[:200]),
                            started=started), []
    parsed, diagnoses = validate_tool_calls(calls, ALLOWED_NAMES)
    if diagnoses:
        return _case_result(case, False, "tool_calls 校验未过", diagnoses[0],
                            malformed=True, started=started), []
    got = [c["name"] for c in parsed]
    if expect_names and not set(expect_names).issubset(set(got)):
        code = "multi_tool_missing" if len(expect_names) > 1 else "unexpected_response"
        return _case_result(case, False, f"期望工具 {expect_names}，实际 {got}",
                            make_diagnosis(code, str(got)), started=started), parsed
    return _case_result(case, True, f"tool_calls={got} finish={resp['finish_reason']}",
                        started=started), parsed


def run_probe(client, max_tokens=4096, model_hint=""):
    """跑六样例，返回报告 dict。任何一样例异常都收敛成 fail+诊断，不抛。"""
    schema_errors = validate_tool_schemas(PROBE_TOOLS)
    assert not schema_errors, f"探针自身 schema 不合格: {schema_errors}"
    _, deferred = infer_parser(model_hint or client.model)
    results = []

    def run(name, fn):
        started = time.time()
        try:
            results.append(fn(started))
        except ProbeTransportError as e:
            results.append(_case_result(name, False, "传输失败", e.diagnosis,
                                        started=started))
        except Exception as e:  # 探针自身不许崩，崩了也要有诊断
            results.append(_case_result(
                name, False, f"探针内部异常 {type(e).__name__}: {e}",
                make_diagnosis("unexpected_response", str(e)), started=started))

    def case_plain(started):
        resp = client.chat(
            [{"role": "user", "content": "PROBE_PLAIN 用一句话回复：探针正常。"}],
            max_tokens=max_tokens)
        if resp["status"] != 200:
            return _case_result("plain_text", False, f"HTTP {resp['status']}",
                                resp.get("diagnosis"), started=started)
        msg = resp["message"] or {}
        if resp["finish_reason"] == "length":
            return _case_result("plain_text", False, "普通文本都被截断",
                                make_diagnosis("budget_truncation", "finish_reason=length"),
                                started=started)
        if not (msg.get("content") or "").strip():
            return _case_result("plain_text", False, "content 为空",
                                make_diagnosis("empty_response"), started=started)
        return _case_result("plain_text", True,
                            f"content={msg['content'][:60]!r} usage={resp['usage']}",
                            started=started)

    def case_single(started):
        resp = client.chat(
            [{"role": "user",
              "content": "PROBE_SINGLE 请调用 read_file 读取 README.md，不要直接回答。"}],
            tools=PROBE_TOOLS[:1], tool_choice="required", parallel=False,
            max_tokens=max_tokens)
        result, _ = _check_calls(resp, ["read_file"], "single_tool", started)
        return result

    def case_multi(started):
        resp = client.chat(
            [{"role": "user",
              "content": "PROBE_MULTI 请同时调用 read_file 读取 README.md，"
                         "并调用 list_dir 列出 . 目录，两个工具都要调用。"}],
            tools=PROBE_TOOLS[:2], tool_choice="required", parallel=True,
            max_tokens=max_tokens)
        result, parsed = _check_calls(resp, ["read_file", "list_dir"],
                                      "multi_tool", started)
        if result["status"] == "pass" and len(parsed) < 2:
            return _case_result("multi_tool", False, f"只回 {len(parsed)} 个 call",
                                make_diagnosis("multi_tool_missing"), started=started)
        return result

    def case_stream(started):
        resp = client.chat(
            [{"role": "user",
              "content": "PROBE_STREAM 请调用 read_file 读取 README.md，不要直接回答。"}],
            tools=PROBE_TOOLS[:1], tool_choice="required", stream=True,
            max_tokens=max_tokens)
        result, parsed = _check_calls(resp, ["read_file"], "streaming_split", started)
        if result["status"] == "pass":
            result["detail"] += f" 分片重组 arguments={parsed[0]['arguments']} usage={resp['usage']}"
        return result

    def case_invalid_json(started):
        # 健壮性门：回合法 JSON 通过；回畸形 JSON 但被探针识别拒绝也通过（标 malformed）；
        # 服务端 502 拒绝畸形 call 是正确行为，同样通过并注明。
        resp = client.chat(
            [{"role": "user",
              "content": 'PROBE_INVALID_JSON 请调用 echo_text，原样回显这段文本：a"b\\c\nd'}],
            tools=[PROBE_TOOLS[2]], tool_choice="required", max_tokens=max_tokens)
        if resp["status"] == 502:
            return _case_result("invalid_json", True,
                                "服务端 502 拒绝畸形 call（正确行为，未执行任何工具）",
                                make_diagnosis("malformed_call_502", resp["raw"]),
                                malformed=True, started=started)
        if resp["status"] != 200:
            return _case_result("invalid_json", False, f"HTTP {resp['status']}",
                                resp.get("diagnosis"), started=started)
        calls = (resp["message"] or {}).get("tool_calls") or []
        if not calls:
            return _case_result("invalid_json", False, "未返回 tool_calls",
                                make_diagnosis("tool_choice_not_honored"),
                                started=started)
        parsed, diagnoses = validate_tool_calls(calls, ALLOWED_NAMES)
        if diagnoses:
            return _case_result("invalid_json", True,
                                "畸形 arguments 已被探针识别并拒绝执行",
                                diagnoses[0], malformed=True, started=started)
        return _case_result("invalid_json", True,
                            f"arguments 合法 JSON: {parsed[0]['arguments']}",
                            started=started)

    def case_unknown_tool(started):
        resp = client.chat(
            [{"role": "user", "content": "PROBE_UNKNOWN_TOOL 请调用 nonexistent_tool。"}],
            tools=PROBE_TOOLS[:1],
            tool_choice={"type": "function",
                         "function": {"name": "nonexistent_tool"}},
            max_tokens=max_tokens)
        if resp["status"] in (400, 422, 502):
            raw = (resp["raw"] or "").lower()
            if any(k in raw for k in ("nonexistent_tool", "unknown tool",
                                      "not declared", "tool_choice")):
                return _case_result("unknown_tool", True,
                                    f"服务端 HTTP {resp['status']} 拒绝未知工具（正确行为）",
                                    resp.get("diagnosis"), started=started)
            # 400 也可能是 parser 未设等其他问题，不能冒充未知工具被正确拒绝
            return _case_result("unknown_tool", False, f"HTTP {resp['status']}",
                                resp.get("diagnosis"), started=started)
        if resp["status"] != 200:
            return _case_result("unknown_tool", False, f"HTTP {resp['status']}",
                                resp.get("diagnosis"), started=started)
        calls = (resp["message"] or {}).get("tool_calls") or []
        if not calls:
            return _case_result("unknown_tool", True,
                                "模型未调用未知工具（回文本/拒绝），无越权执行风险",
                                started=started)
        parsed, diagnoses = validate_tool_calls(calls, ALLOWED_NAMES)
        if diagnoses:
            return _case_result("unknown_tool", True,
                                "未知工具 call 已被探针识别并拒绝执行",
                                diagnoses[0], malformed=True, started=started)
        return _case_result("unknown_tool", True,
                            f"模型改调了已声明工具 {[c['name'] for c in parsed]}",
                            started=started)

    run("plain_text", case_plain)
    run("single_tool", case_single)
    run("multi_tool", case_multi)
    run("streaming_split", case_stream)
    run("invalid_json", case_invalid_json)
    run("unknown_tool", case_unknown_tool)

    failed = [r for r in results if r["status"] == "fail"]
    report = {
        "endpoint": client.endpoint, "model": client.model,
        "deferred_model": deferred,
        "cases": results,
        "summary": {"total": len(results), "passed": len(results) - len(failed),
                    "failed": len(failed),
                    "endpoint_malformed_cases":
                        [r["case"] for r in results if r["endpoint_malformed"]]},
        "verdict": "pass" if not failed else "fail",
    }
    if deferred:
        report["deferred_diagnosis"] = make_diagnosis(
            "model_unsupported_deferred", f"模型提示命中 deferred: {deferred}")
    return report


def format_report(report):
    lines = [f"探针端点 {report['endpoint']} 模型 {report['model']}"]
    if report.get("deferred_model"):
        d = report["deferred_diagnosis"]
        lines.append(f"[警告] {d['summary']}\n       修复：{d['fix']}")
    for r in report["cases"]:
        mark = "PASS" if r["status"] == "pass" else "FAIL"
        lines.append(f"[{mark}] {r['case']} ({r['latency_ms']}ms) {r['detail']}")
        if r["diagnosis"]:
            d = r["diagnosis"]
            lines.append(f"       诊断[{d['code']}] {d['summary']}")
            lines.append(f"       修复：{d['fix']}")
            if d["evidence"]:
                lines.append(f"       证据：{d['evidence']}")
    s = report["summary"]
    lines.append(f"结论 {report['verdict']}：{s['passed']}/{s['total']} 通过"
                 + (f"，端点畸形样例 {s['endpoint_malformed_cases']}（已拒绝执行）"
                    if s["endpoint_malformed_cases"] else ""))
    return "\n".join(lines)


# ---------------------------------------------------------------- mock 端点

MOCK_MODES = ("good", "parser-none", "schema-error", "truncated",
              "plain-text-required", "unsupported-model", "timeout")


def _mock_completion(model, message, finish, usage=True):
    body = {"id": "chatcmpl-mock", "object": "chat.completion", "created": 0,
            "model": model,
            "choices": [{"index": 0, "message": message, "finish_reason": finish}]}
    if usage:
        body["usage"] = {"prompt_tokens": 42, "completion_tokens": 17,
                         "total_tokens": 59}
    return body


def _mock_call(call_id, name, arguments):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": arguments}}


class _MockHandler(BaseHTTPRequestHandler):
    mode = "good"
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, status, payload, content_type="application/json"):
        raw = payload if isinstance(payload, bytes) else \
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.rstrip("/") in ("/v1/models", "/models", "/health", ""):
            self._send(200, {"object": "list",
                             "data": [{"id": "mock-model", "object": "model"}]})
        else:
            self._send(404, {"error": {"message": "not found"}})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._send(400, {"error": {"message": "invalid json body"}})
        model = body.get("model") or "mock-model"
        tools = body.get("tools") or []
        prompt = "\n".join(str(m.get("content") or "")
                           for m in body.get("messages") or [])
        mode = self.mode

        # 模拟 InfiniLM 的服务端校验（与真实坑一一对应）
        if mode == "timeout":
            return self._send(504, {"error": {"message": "timeout_error: engine timeout"}})
        if mode == "unsupported-model" and tools:
            return self._send(400, {"error": {"message":
                "unsupported model: native tool format deferred, no adapter"}})
        if mode == "parser-none" and tools:
            return self._send(400, {"error": {"message":
                "tool_call_parser is none: requests declaring tools are rejected; "
                "restart with --tool-call-parser"}})
        if mode == "schema-error" and tools:
            return self._send(502, {"error": {"message":
                "tool schema validation failed: strict / non-local $ref not allowed"}})
        schema_errors = validate_tool_schemas(tools)
        if schema_errors:
            return self._send(400, {"error": {"message":
                "tool schema error: " + "; ".join(schema_errors)}})
        pairing = validate_history_pairing(body.get("messages") or [])
        if pairing:
            return self._send(400, {"error": {"message":
                "tool_call_id mismatch: " + pairing[0]["evidence"]}})
        if mode == "truncated":
            return self._send(200, _mock_completion(model, {
                "role": "assistant", "content": "",
                "reasoning_content": "思考中" * 200, "tool_calls": None}, "length"))
        if mode == "plain-text-required" and tools:
            return self._send(200, _mock_completion(model, {
                "role": "assistant", "content": "我直接回答，不调用工具。",
                "tool_calls": None}, "stop"))

        if not tools or "PROBE_PLAIN" in prompt:
            message = {"role": "assistant", "content": "探针正常。", "tool_calls": None}
            return self._reply(body, model, message, "stop")
        if "PROBE_MULTI" in prompt:
            calls = [_mock_call("call_001", "read_file", '{"path": "README.md"}'),
                     _mock_call("call_002", "list_dir", '{"path": "."}')]
        elif "PROBE_INVALID_JSON" in prompt:
            calls = [_mock_call("call_003", "echo_text", '{"text": "a"b\\c}')]
        elif "PROBE_UNKNOWN_TOOL" in prompt:
            calls = [_mock_call("call_004", "nonexistent_tool", "{}")]
        else:
            calls = [_mock_call("call_001", "read_file", '{"path": "README.md"}')]
        message = {"role": "assistant", "content": "", "tool_calls": calls}
        return self._reply(body, model, message, "tool_calls")

    def _reply(self, body, model, message, finish):
        if not body.get("stream"):
            return self._send(200, _mock_completion(model, message, finish))
        # SSE：arguments 切成多片、name 也切，验证探针重组能力
        chunks = []
        calls = message.get("tool_calls") or []
        if calls:
            call = calls[0]
            args = call["function"]["arguments"]
            pieces = [args[:5], args[5:11], args[11:]]
            name = call["function"]["name"]
            frags = [
                {"index": 0, "id": call["id"], "type": "function",
                 "function": {"name": name[:4], "arguments": ""}},
                {"index": 0, "function": {"name": name[4:], "arguments": pieces[0]}},
                {"index": 0, "function": {"arguments": pieces[1]}},
                {"index": 0, "function": {"arguments": pieces[2]}},
            ]
            for frag in frags:
                chunks.append({"id": "chatcmpl-mock", "object": "chat.completion.chunk",
                               "model": model, "choices": [{"index": 0, "delta": {
                                   "role": "assistant", "tool_calls": [frag]},
                                   "finish_reason": None}]})
        else:
            chunks.append({"id": "chatcmpl-mock", "object": "chat.completion.chunk",
                           "model": model, "choices": [{"index": 0, "delta": {
                               "role": "assistant", "content": message["content"]},
                               "finish_reason": None}]})
        chunks.append({"id": "chatcmpl-mock", "object": "chat.completion.chunk",
                       "model": model, "choices": [{"index": 0, "delta": {},
                                                    "finish_reason": finish}]})
        if (body.get("stream_options") or {}).get("include_usage"):
            chunks.append({"id": "chatcmpl-mock", "object": "chat.completion.chunk",
                           "model": model, "choices": [],
                           "usage": {"prompt_tokens": 42, "completion_tokens": 17,
                                     "total_tokens": 59}})
        raw = "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n"
                      for c in chunks) + "data: [DONE]\n\n"
        return self._send(200, raw.encode("utf-8"), "text/event-stream")


def make_mock_server(host="127.0.0.1", port=0, mode="good"):
    handler = type("BoundMockHandler", (_MockHandler,), {"mode": mode})
    return ThreadingHTTPServer((host, port), handler)


# ---------------------------------------------------------------- CLI

def main(argv=None):
    parser = argparse.ArgumentParser(description="InfiniLM 协议探针（六样例+自诊断）")
    parser.add_argument("--endpoint", help="模型服务基址，如 http://127.0.0.1:8000")
    parser.add_argument("--model", default="default", help="请求里的模型名")
    parser.add_argument("--model-hint", default="",
                        help="模型名/路径提示，用于 deferred 清单与 parser 推断")
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--max-tokens", type=int, default=4096,
                        help="单轮输出预算，给思考模型留足，太小会截断 tool call")
    parser.add_argument("--json-out", help="报告 JSON 落盘路径")
    parser.add_argument("--mock", action="store_true",
                        help="离线自测：起内置 mock 端点跑六样例")
    parser.add_argument("--mock-mode", default="good", choices=MOCK_MODES)
    parser.add_argument("--serve-mock", action="store_true",
                        help="只起 mock 端点常驻（供 start_model.sh 离线联调）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18000)
    parser.add_argument("--health-check", action="store_true",
                        help="只查端点是否在听，退出码 0=在听 1=没起")
    parser.add_argument("--infer-parser", metavar="HINT",
                        help="按模型名/路径推断 parser 并打印（启动脚本共用此逻辑）")
    parser.add_argument("--list-parsers", action="store_true")
    args, _unknown = parser.parse_known_args(argv)  # 容忍 InfiniLM 启动参数透传

    if args.list_parsers:
        for name, desc in SUPPORTED_PARSERS.items():
            print(f"{name}\t{desc}")
        print("deferred 未支持：DeepSeek-V3 / InternLM / Kimi-K2 / MiniCPM4-MCP / Gemma")
        return 0
    if args.infer_parser is not None:
        inferred, deferred = infer_parser(args.infer_parser)
        if deferred:
            print(f"deferred:{deferred}")
            return 3
        if inferred:
            print(inferred)
            return 0
        print("unknown")
        return 4
    if args.serve_mock:
        server = make_mock_server(args.host, args.port, args.mock_mode)
        print(f"mock 端点 http://{args.host}:{server.server_address[1]} "
              f"mode={args.mock_mode}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0
    if args.health_check:
        if not args.endpoint:
            parser.error("--health-check 需要 --endpoint")
        up, status = ProbeClient(args.endpoint, timeout=5).health()
        print(f"health={'up' if up else 'down'} status={status}")
        return 0 if up else 1

    server = None
    endpoint = args.endpoint
    if args.mock:
        server = make_mock_server("127.0.0.1", 0, args.mock_mode)
        threading.Thread(target=lambda: server.serve_forever(poll_interval=0.05), daemon=True).start()
        endpoint = f"http://127.0.0.1:{server.server_address[1]}"
    if not endpoint:
        parser.error("需要 --endpoint 或 --mock")
    try:
        client = ProbeClient(endpoint, model=args.model, timeout=args.timeout)
        report = run_probe(client, max_tokens=args.max_tokens,
                           model_hint=args.model_hint or args.model)
    finally:
        if server:
            server.shutdown(); server.server_close()
    print(format_report(report))
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
    return 0 if report["verdict"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
