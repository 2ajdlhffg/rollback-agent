"""ModelAdapter 三档：原生 tool_calls / JSON 指令 / 纯文本补丁。

真实端点按 OpenAI 兼容 Chat Completions 接入（InfiniLM 服务），
配置位：--model-endpoint/--model-name 或环境变量 AGENT_MODEL_ENDPOINT 等。
密钥只从环境变量 AGENT_API_KEY 读，不进日志与账本。
mock 档用于自测管道，不证明模型能力。
"""
import copy
import json
import os
import urllib.error
import urllib.request

from .budget import BudgetExhausted
from .editor import blocks_to_patch, normalize_patch_text, parse_patch


def estimate_tokens(text):
    """粗估：CJK 约 1 字 1 token，其余约 4 字符 1 token。

    旧 len//4 对中文系统性低估约 4 倍，max_tokens 封顶可被真实
    prompt 顶穿（QC 验收残留）；估算宁高勿低。
    """
    text = text or ""
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    return max(1, cjk + (len(text) - cjk) // 4)


def content_text(content):
    """content 兼容 str / 多模态分片 list / None，统一成文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                parts.append(str(part.get("text") or ""))
            elif isinstance(part, str):
                parts.append(part)
        return "".join(parts)
    return "" if content is None else str(content)

# 原生档工具集：read_file 非终结（结果回传续聊），edit 终结（提交补丁）。
# schema 扁平、无 strict、无 $ref——InfiniLM 对 strict:true / 非本地 $ref 回 502。
AGENT_TOOLS = [
    {"type": "function", "function": {
        "name": "read_file",
        "description": "读取仓库内一个文本文件的完整内容（只读）",
        "parameters": {"type": "object",
                       "properties": {"path": {"type": "string",
                                               "description": "仓库相对路径"},
                                      "start_line": {"type": "integer",
                                                     "description": "起始行(可选)"},
                                      "end_line": {"type": "integer",
                                                   "description": "结束行(可选,最多120行)"}},
                       "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "edit",
        # 结构化三字段而非单个抽象 patch 字符串：2026-12-23 实测弱模型
        # 强制 edit 时只给空 patch/不给 SEARCH/REPLACE。必填具体字段
        # + 示例把「写补丁」拆成填表动作。patch/edits 为兼容通道。
        "description": (
            "提交代码修改完成任务（终结动作，必须填满 path/search/replace）。"
            "示例：edit(path=\"pkg/mod.py\", "
            "search=\"def old():\\n    return 1\", "
            "replace=\"def old():\\n    return 2\\n\\n\\ndef new():\\n    return 3\")。"
            "search 必须是文件中逐字存在且唯一的原文片段；"
            "replace 是替换后的完整新片段（不是 diff、不要省略号）；"
            "新建文件 search 传空字符串、replace 传完整文件内容；"
            "改多个文件时另在 edits 数组里逐个给出 {path,search,replace}。"),
        "parameters": {"type": "object",
                       "properties": {
                           "path": {"type": "string",
                                    "description": "要修改文件的仓库相对路径，如 pkg/mod.py"},
                           "search": {"type": "string",
                                      "description": "文件中逐字存在且唯一的原文片段；新建文件传空字符串"},
                           "replace": {"type": "string",
                                       "description": "替换后的完整新代码片段；新建文件传完整文件内容"},
                           "edits": {"type": "array",
                                     "description": "多文件修改列表，每项 {path,search,replace}",
                                     "items": {"type": "object",
                                               "properties": {
                                                   "path": {"type": "string"},
                                                   "search": {"type": "string"},
                                                   "replace": {"type": "string"}},
                                               "required": ["path", "search",
                                                            "replace"]}},
                           "patch": {"type": "string",
                                     "description": "兼容通道：SEARCH/REPLACE 补丁块文本（优先用 path/search/replace）"}},
                       "required": ["path", "search", "replace"]}}},
]
AGENT_TOOL_NAMES = {t["function"]["name"] for t in AGENT_TOOLS}


class ToolCallRejected(ConnectionError):
    """服务端拒绝带 tools 的请求（parser 未设/schema 502/格式校验）。

    子类化 ConnectionError：未被流水线降级逻辑接住时仍按环境错收尾；
    流水线接住后切 JSON 指令档重试，不硬重试原生路径。
    """

    def __init__(self, message, status=None, code="tools_rejected"):
        super().__init__(message)
        self.status = status
        self.code = code


def sanitize_tools(tools):
    """发送前清洗工具 schema：删 strict、非本地 $ref 替换为宽松 object。

    InfiniLM 已知坑：strict:true 与非本地 $ref 触发 502。本地 $ref（#/）
    保留。返回 (清洗后 tools, 清洗说明列表)，不改入参。
    """
    notes = []

    def walk(node, path, parent_key=None):
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and not ref.startswith("#/"):
                notes.append(f"{path} 非本地 $ref {ref!r} 已替换为宽松 object")
                return {"type": "object"}
            out = {}
            for key, value in node.items():
                # 只删 schema 层 strict；properties 里名为 strict 的
                # 参数是合法参数名，误删会改工具契约（QC 残留）。
                if key == "strict" and parent_key != "properties":
                    notes.append(f"{path}.strict 已删除（InfiniLM 拒绝 strict）")
                    continue
                out[key] = walk(value, f"{path}.{key}", parent_key=key)
            return out
        if isinstance(node, list):
            return [walk(v, f"{path}[{i}]") for i, v in enumerate(node)]
        return node

    return walk(copy.deepcopy(tools or []), "tools"), notes


def validate_history_pairing(messages):
    """历史 tool_call_id 严格配对自检（发送前）。返回错误字符串列表。

    服务端在生成前拒绝孤儿/重复/缺结果的历史；客户端先查，
    避免把自家 bug 烧成一次模型调用。每个 call 必须恰有一个 tool 结果。
    """
    errors, call_ids, answered = [], [], set()
    for msg in messages or []:
        if msg.get("role") == "assistant":
            for call in msg.get("tool_calls") or []:
                cid = call.get("id")
                if not cid:
                    errors.append("assistant tool_call 缺 id")
                elif cid in call_ids:
                    errors.append(f"tool_call id 重复: {cid}")
                else:
                    call_ids.append(cid)
        elif msg.get("role") == "tool":
            tid = msg.get("tool_call_id")
            if tid not in call_ids:
                errors.append(f"tool 结果 id {tid!r} 无对应 call（孤儿）")
            elif tid in answered:
                errors.append(f"tool 结果 id {tid!r} 重复回传")
            answered.add(tid)
    for cid in call_ids:
        if cid not in answered:
            errors.append(f"call {cid!r} 缺 tool 结果")
    return errors


def parse_tool_calls(calls, allowed_names=None):
    """严格校验响应 tool_calls。返回 (parsed, errors)。

    parsed: [{id, name, arguments(dict), raw}]；errors: [{id, name, error}]。
    与 extract_patch_from_reply 的宽容解析不同：这里供流水线执行前把关，
    未知工具/非法 JSON/缺 id/重复 id 都不执行，错误回传模型重试。
    """
    allowed = AGENT_TOOL_NAMES if allowed_names is None else allowed_names
    parsed, errors, seen = [], [], set()
    for call in calls or []:
        fn = (call or {}).get("function") or {}
        name, cid = fn.get("name"), call.get("id")
        if not cid:
            errors.append({"id": None, "name": name,
                           "error": "tool call 缺 id，无法配对回传"})
            continue
        if cid in seen:
            errors.append({"id": cid, "name": name,
                           "error": f"tool call id 重复: {cid}"})
            continue
        seen.add(cid)
        if name not in allowed:
            errors.append({"id": cid, "name": name,
                           "error": f"未知工具 {name!r}，可用: {sorted(allowed)}"})
            continue
        raw = fn.get("arguments")
        if isinstance(raw, dict):
            args = raw
        else:
            try:
                args = json.loads(raw or "")
            except (json.JSONDecodeError, TypeError):
                errors.append({"id": cid, "name": name,
                               "error": f"{name} arguments 不是合法 JSON"
                                        "（可能被输出预算截断）"})
                continue
        if not isinstance(args, dict):
            errors.append({"id": cid, "name": name,
                           "error": f"{name} arguments 不是 JSON 对象"})
            continue
        parsed.append({"id": cid, "name": name, "arguments": args,
                       "raw": call})
    return parsed, errors


def _classify_tools_rejection(status, body_text):
    text = (body_text or "").lower()
    if "tool_call_parser" in text or "tool-call-parser" in text \
            or "parser is none" in text or "tools are not supported" in text:
        return "parser_not_configured"
    if any(k in text for k in ("strict", "$ref", "schema")):
        return "schema_error"
    if status == 502:
        return "malformed_call_502"
    return "tools_rejected"


_PATH_KEYS = ("path", "file", "file_path", "filename", "target")
_SEARCH_KEYS = ("search", "old", "old_text", "old_code", "original", "before")
_REPLACE_KEYS = ("replace", "new", "new_text", "new_code", "replacement", "after")
_WHOLE_KEYS = ("content", "full_content", "new_content", "file_content")


def _first_str(args, keys):
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value != "":
            return value
    return None


def _block_from_args(args):
    """单个结构化 edit 参数 -> 块 dict 或 None（空/缺字段判 None 触发纠错重试）。"""
    if not isinstance(args, dict):
        return None
    path = _first_str(args, _PATH_KEYS)
    if not path:
        return None
    whole = _first_str(args, _WHOLE_KEYS)
    if whole and whole.strip():
        return {"path": path.strip(), "search": "", "replace": whole,
                "whole": True}
    search = _first_str(args, _SEARCH_KEYS)
    replace = _first_str(args, _REPLACE_KEYS)
    # search="" 新建文件、replace="" 删除片段都合法，但两者不能同时为空
    if search is None and any(isinstance(args.get(k), str)
                              for k in _SEARCH_KEYS):
        search = ""
    if replace is None and any(isinstance(args.get(k), str)
                               for k in _REPLACE_KEYS):
        replace = ""
    if search is None or replace is None:
        return None
    if not search.strip() and not replace.strip():
        return None
    return {"path": path.strip(), "search": search, "replace": replace}


def patch_from_edit_args(args):
    """edit 工具参数（任意模型写法）-> 规范补丁文本或 None。

    接受：{path,search,replace}（及别名）/ {edits:[...]} /
    {patch: SEARCH块|markdown围栏|unified diff} / {path,content} 整文件。
    空 edit {} / 缺字段 / 全空字符串返回 None，由流水线回传示例纠错。
    """
    if not isinstance(args, dict) or not args:
        return None
    blocks = []
    edits = args.get("edits") or args.get("changes") or args.get("files")
    if isinstance(edits, list):
        blocks = [b for b in (_block_from_args(e) for e in edits) if b]
    first = _block_from_args(args)
    if first and first not in blocks:
        blocks.insert(0, first)
    if blocks:
        return blocks_to_patch(blocks)
    patch = args.get("patch") or args.get("diff")
    if isinstance(patch, str) and patch.strip():
        return normalize_patch_text(patch, path_hint=_first_str(args, _PATH_KEYS))
    return None


def extract_patch_from_reply(reply):
    """三档解析统一出口：返回 SEARCH/REPLACE 补丁文本或 None。

    档1 原生 tool_calls：reply 为 dict 且含 tool_calls，取 edit 工具的 patch 参数；
    档2 JSON 指令：reply 文本中含 {"patch": "..."}；
    档3 纯文本补丁：reply 文本直接含 SEARCH/REPLACE 块。
    """
    if isinstance(reply, dict):
        patches = []  # 同轮多个 edit 调用全合并：只取第一个会丢多文件修改
        for call in reply.get("tool_calls") or []:
            fn = (call.get("function") or {})
            if fn.get("name") not in (None, "edit"):
                continue
            raw = fn.get("arguments")  # 部分兼容服务端直接给 dict
            if isinstance(raw, dict):
                args = raw
            else:
                try:
                    args = json.loads(raw or "{}")
                except (json.JSONDecodeError, TypeError):
                    continue
            patch = patch_from_edit_args(args)
            if patch:
                patches.append(patch)
        if patches:
            return chr(10).join(patches), "native"
        reply = content_text(reply.get("content"))
    text = reply or ""
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(text[start:end + 1])
            patch = patch_from_edit_args(obj)
            if patch:
                return patch, "json"
        except json.JSONDecodeError:
            pass
    patch = normalize_patch_text(text)
    if patch:
        return patch, "text_patch"
    return None, None


class MockModel:
    """脚本化 mock：按任务关键词返回预置补丁。只证明管道通，不证明智能。"""

    name = "mock"
    mode = "text_patch"
    supports_tools = True

    def __init__(self, scripts=None):
        # scripts: [(关键词, 补丁文本)]，命中任务文本即返回
        self.scripts = scripts or DEFAULT_SCRIPTS
        self._calls = 0

    def complete(self, messages, budget, tools=None, tool_choice=None):
        budget.check()
        self._calls += 1
        prompt = "\n".join(content_text(m.get("content")) for m in messages)
        reply = ""
        for keyword, patch in self.scripts:
            if keyword in prompt:
                reply = patch
                break
        budget.record_call(estimate_tokens(prompt), estimate_tokens(reply),
                           estimated=True)
        if tools and reply:
            # 原生档离线演练：以 edit tool_call 形式提交同一补丁
            return {"content": "", "finish_reason": "tool_calls",
                    "tool_calls": [{"id": f"call_mock_{self._calls}",
                                    "type": "function",
                                    "function": {"name": "edit",
                                                 "arguments": json.dumps(
                                                     {"patch": reply})}}],
                    "usage_estimated": True}
        return {"content": reply, "finish_reason": "stop",
                "tool_calls": None, "usage_estimated": True}


# 玩具冒烟题预置补丁：给 textkit 新增 truncate 并导出
_TOY_PATCH = """<<<<<<< SEARCH textkit/core.py
def slugify(text):
=======
def truncate(text, limit=20, ellipsis="…"):
    \"\"\"把文本截断到 limit 个字符以内，超长时以 ellipsis 结尾。

    limit 必须为正整数；ellipsis 长度计入 limit。
    \"\"\"
    if limit <= 0:
        raise ValueError("limit must be positive")
    if len(text) <= limit:
        return text
    if limit <= len(ellipsis):
        return ellipsis[:limit]
    return text[: limit - len(ellipsis)] + ellipsis


def slugify(text):
>>>>>>> REPLACE
<<<<<<< SEARCH textkit/__init__.py
from .core import slugify, word_count

__all__ = ["slugify", "word_count"]
=======
from .core import slugify, truncate, word_count

__all__ = ["slugify", "truncate", "word_count"]
>>>>>>> REPLACE
"""

DEFAULT_SCRIPTS = [("truncate", _TOY_PATCH)]


class OpenAICompatibleModel:
    """真实端点适配（InfiniLM Chat Completions）。未配置端点时构造即报错，
    由流水线记环境错误退出码 5。

    tool_choice 策略：默认 "auto"。InfiniLM 的 required 只是生成后校验、
    不是约束解码，模型回文本时服务端可能直接报错而非给可解析回复；
    auto + 提示词约束 + 三档解析兜底（原生/JSON/纯文本）更稳。
    调用方显式传 tool_choice 时照传。
    """

    supports_tools = True

    def __init__(self, endpoint=None, name=None, timeout=300):
        self.endpoint = endpoint or os.environ.get("AGENT_MODEL_ENDPOINT")
        self.name = name or os.environ.get("AGENT_MODEL_NAME") or "default"
        self.timeout = timeout
        self.mode = "native"
        if not self.endpoint:
            raise ValueError("未配置模型端点（--model-endpoint 或 AGENT_MODEL_ENDPOINT）")
        base = self.endpoint.rstrip("/")
        if base.endswith("/v1"):  # 防 /v1/v1/chat/completions 双写
            base = base[:-3]
        self._url = base + "/v1/chat/completions"

    def complete(self, messages, budget, tools=None, tool_choice=None,
                 stream=False):
        budget.check()
        pairing_errors = validate_history_pairing(messages)
        if pairing_errors:
            raise ValueError("历史 tool_call_id 配对错误，拒绝发送: "
                             + "; ".join(pairing_errors))
        # P0-5：单次调用硬上限——max_tokens=剩余量扣 prompt 估算，
        # timeout=min(配置上限, 剩余时间)，不许一次长生成爆预算。
        prompt_est = estimate_tokens(json.dumps(
            {"messages": messages, "tools": tools or []},
            ensure_ascii=False))
        # 单次输出封顶 2048（优化组 12-23，原 4096）：补丁远小于此，
        # 防长思考烧 token/时间，也防一次请求带 19 万 max_tokens 打爆服务端。
        max_tokens = min(2048, budget.remaining_tokens() - prompt_est)
        if max_tokens < 256:
            raise BudgetExhausted(
                f"prompt 估算 {prompt_est} token 后剩余不足最小输出 256，剩余预算 "
                f"{budget.remaining_tokens()}")
        remaining = budget.remaining_seconds()
        if remaining <= 0:
            raise BudgetExhausted("timeout budget exhausted before model call")
        body = {"model": self.name, "messages": messages,
                "max_tokens": max_tokens}
        sanitize_notes = []
        if tools:
            clean_tools, sanitize_notes = sanitize_tools(tools)
            body["tools"] = clean_tools
            body["parallel_tool_calls"] = False
            body["tool_choice"] = tool_choice if tool_choice is not None else "auto"
        elif tool_choice is not None:
            body["tool_choice"] = tool_choice
        if stream:
            # stream_options 只在流式下合法；非流式 usage 在响应体里。
            # 此前非流式也带 stream_options，严格服务端可能 400。
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}
        req = urllib.request.Request(
            self._url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     **({"Authorization": "Bearer " + os.environ["AGENT_API_KEY"]}
                        if os.environ.get("AGENT_API_KEY") else {})})
        try:
            with urllib.request.urlopen(
                    req, timeout=min(self.timeout, remaining)) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:500]
            # 失败请求也烧资源：计入 model_calls（prompt 估算入账），
            # 降级重试的两次 HTTP 不许只记一次（QC 残留）。
            budget.record_call(prompt_est, 0, estimated=True)
            lowered = detail.lower()
            if any(k in lowered for k in (
                    "context length", "context_length", "maximum context",
                    "too many tokens", "prompt is too long")):
                # 上下文超长与 tools 无关，降级 JSON 只会掩盖根因多烧一次
                raise ConnectionError(
                    f"模型服务 HTTP {e.code}（上下文超长，非 tools 拒绝）: "
                    f"{detail}") from e
            if tools and e.code in (400, 422, 502):
                # 带 tools 被拒（parser none/schema/格式校验）：可降级信号，
                # 不当普通环境错烂尾。504 超时不在此列，降级也救不了。
                raise ToolCallRejected(
                    f"服务端拒绝带 tools 的请求 HTTP {e.code}: {detail}",
                    status=e.code,
                    code=_classify_tools_rejection(e.code, detail)) from e
            raise ConnectionError(
                f"模型服务 HTTP {e.code}: {detail}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            budget.record_call(prompt_est, 0, estimated=True)
            raise ConnectionError(f"模型服务不可达或响应异常: {e}") from e
        if stream:
            msg, finish_reason, usage, stream_error = _parse_sse(raw)
            if stream_error:
                if tools:
                    raise ToolCallRejected(
                        f"SSE error 事件: {stream_error}",
                        code="streaming_error")
                raise ConnectionError(f"SSE error 事件: {stream_error}")
        else:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as e:
                raise ConnectionError(f"模型响应非 JSON: {raw[:200]}") from e
            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            finish_reason = choice.get("finish_reason")
            usage = data.get("usage") or {}
        # usage 为 0/缺字段不许照记 0（预算永不耗尽）：逐字段估算补齐
        completion_text = content_text(msg.get("content")) + json.dumps(
            msg.get("tool_calls") or [], ensure_ascii=False)
        prompt_tok = usage.get("prompt_tokens") or 0
        completion_tok = usage.get("completion_tokens") or 0
        estimated = False
        if not prompt_tok:
            prompt_tok, estimated = prompt_est, True
        if not completion_tok:
            completion_tok = estimate_tokens(completion_text)
            estimated = True
        budget.record_call(prompt_tok, completion_tok, estimated=estimated)
        tool_calls = msg.get("tool_calls")
        # 截断识别：finish_reason=length，或 arguments JSON 不完整。
        # 思考模型 reasoning 吃预算时 tool call 会被切一半，绝不执行残片。
        truncated = finish_reason == "length"
        malformed = False
        for call in tool_calls or []:
            raw_args = (call.get("function") or {}).get("arguments")
            if isinstance(raw_args, str) and raw_args:
                try:
                    json.loads(raw_args)
                except json.JSONDecodeError:
                    malformed = True
        return {"content": content_text(msg.get("content")),
                "tool_calls": tool_calls,
                "finish_reason": finish_reason,
                "truncated": truncated,
                "malformed_tool_call": malformed,
                "sanitize_notes": sanitize_notes,
                "usage_estimated": estimated}


def _parse_sse(text):
    """重组 SSE 分片（与 deploy/probe.py 同语义的最小实现，包内自带）。

    tool_calls 按 index 累积 id/name/arguments 分片；usage 取
    include_usage 的尾 chunk。返回 (message, finish_reason, usage, error)。
    """
    content, calls_by_index = [], {}
    finish_reason, usage, error = None, {}, None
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
            error = f"SSE 分片非 JSON: {payload[:200]}"
            continue
        if chunk.get("error"):
            error = json.dumps(chunk["error"], ensure_ascii=False)[:400]
            continue
        if chunk.get("usage"):
            usage = chunk["usage"]
        for choice in chunk.get("choices") or []:
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta") or choice.get("message") or {}
            if delta.get("content"):
                content.append(delta["content"])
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
               "tool_calls": [calls_by_index[k]
                              for k in sorted(calls_by_index)] or None}
    return message, finish_reason, usage, error
