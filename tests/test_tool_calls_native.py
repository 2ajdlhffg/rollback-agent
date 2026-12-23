"""原生 tool_calls 档离线接通验证：本地假 OpenAI 兼容端点（不连真服务器）。

覆盖 InfiniLM 已知坑在 agent 侧的对策：parser none/schema 502 降级 JSON、
历史 ID 严格配对、tool_choice 策略、strict/$ref 清洗、截断残片不执行、
include_usage 计量入 budget、parallel_tool_calls=false。
"""
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
TOY = os.path.join(ROOT, "fixtures", "toy_repo")
TASK = open(os.path.join(TOY, "TASK.md"), encoding="utf-8").read()

from rollback_agent.budget import BudgetGovernor          # noqa: E402
from rollback_agent.model import (AGENT_TOOLS, DEFAULT_SCRIPTS,  # noqa: E402
                                  MockModel, OpenAICompatibleModel,
                                  ToolCallRejected, sanitize_tools,
                                  validate_history_pairing)
from rollback_agent.pipeline import Pipeline              # noqa: E402

TOY_PATCH = DEFAULT_SCRIPTS[0][1]


def call(cid, name, args):
    if not isinstance(args, str):
        args = json.dumps(args)
    return {"id": cid, "type": "function",
            "function": {"name": name, "arguments": args}}


def completion(message, finish="stop", usage=(100, 50)):
    body = {"id": "chatcmpl-fake", "object": "chat.completion",
            "model": "fake",
            "choices": [{"index": 0, "message": message,
                         "finish_reason": finish}]}
    if usage:
        body["usage"] = {"prompt_tokens": usage[0],
                         "completion_tokens": usage[1],
                         "total_tokens": usage[0] + usage[1]}
    return body


class FakeEndpoint:
    """脚本化假端点：handler(body, n) -> (status, payload_dict|bytes)。"""

    def __init__(self, handler):
        self.requests = []          # [(path, body)]
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                outer.requests.append((self.path, body))
                status, payload = handler(body, len(outer.requests))
                raw = payload if isinstance(payload, bytes) else \
                    json.dumps(payload, ensure_ascii=False).encode()
                self.send_response(status)
                self.send_header("Content-Type",
                                 "text/event-stream" if isinstance(payload, bytes)
                                 else "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever,
                         kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class NativeBase(unittest.TestCase):
    def run_pipeline(self, handler, endpoint_suffix=""):
        fake = FakeEndpoint(handler)
        self.addCleanup(fake.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        model = OpenAICompatibleModel(endpoint=fake.url + endpoint_suffix,
                                      name="fake-model")
        budget = BudgetGovernor()
        out = os.path.join(tmp.name, "out")
        summary = Pipeline(TOY, TASK, out, model, budget).run()
        with open(os.path.join(out, "ledger.jsonl"), encoding="utf-8") as f:
            ledger = [json.loads(x) for x in f]
        return fake, summary, ledger, budget


class TestNativeEndToEnd(NativeBase):
    def test_read_then_edit_multiturn_id_pairing_and_usage(self):
        def handler(body, n):
            if n == 1:
                return 200, completion(
                    {"role": "assistant", "content": "",
                     "tool_calls": [call("call_1", "read_file",
                                         {"path": "textkit/core.py"})]},
                    finish="tool_calls")
            return 200, completion(
                {"role": "assistant", "content": "",
                 "tool_calls": [call("call_2", "edit", {"patch": TOY_PATCH})]},
                finish="tool_calls")

        fake, summary, ledger, budget = self.run_pipeline(handler)
        self.assertEqual(summary["status"], "completed", summary["notes"])
        self.assertEqual(summary["tests"]["new_failures"], [])
        # 请求体兼容细节
        body1 = fake.requests[0][1]
        self.assertEqual(fake.requests[0][0], "/v1/chat/completions")
        self.assertIs(body1["parallel_tool_calls"], False)
        self.assertEqual(body1["tool_choice"], "auto")
        self.assertNotIn("stream_options", body1)  # 非流式不带，防严格服务端 400
        dumped = json.dumps(body1)
        self.assertNotIn('"strict"', dumped)
        self.assertNotIn("$ref", dumped)
        self.assertEqual({t["function"]["name"] for t in body1["tools"]},
                         {"read_file", "edit"})
        # 第二轮历史：assistant tool_calls 原样 + tool 结果 ID 配对
        msgs = fake.requests[1][1]["messages"]
        self.assertEqual(validate_history_pairing(msgs), [])
        tool_msgs = [m for m in msgs if m["role"] == "tool"]
        self.assertEqual(len(tool_msgs), 1)
        self.assertEqual(tool_msgs[0]["tool_call_id"], "call_1")
        self.assertIn("def slugify", tool_msgs[0]["content"])
        # usage 精确入 budget（2 次调用 × 100/50），非估算
        self.assertEqual((budget.prompt_tokens, budget.completion_tokens),
                         (200, 100))
        self.assertFalse(budget.tokens_estimated)
        modes = [r["payload"].get("tool_call_mode") for r in ledger
                 if r["type"] == "model_call"]
        self.assertIn("native", modes)

    def test_parallel_calls_both_answered(self):
        def handler(body, n):
            if n == 1:
                return 200, completion(
                    {"role": "assistant", "content": "", "tool_calls": [
                        call("c_a", "read_file", {"path": "textkit/core.py"}),
                        call("c_b", "read_file",
                             {"path": "textkit/__init__.py"})]},
                    finish="tool_calls")
            return 200, completion(
                {"role": "assistant", "content": "",
                 "tool_calls": [call("c_c", "edit", {"patch": TOY_PATCH})]},
                finish="tool_calls")

        fake, summary, _, _ = self.run_pipeline(handler)
        self.assertEqual(summary["status"], "completed", summary["notes"])
        tool_msgs = [m for m in fake.requests[1][1]["messages"]
                     if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tool_msgs], ["c_a", "c_b"])

    def test_unknown_and_invalid_json_calls_answered_not_executed(self):
        def handler(body, n):
            if n == 1:
                return 200, completion(
                    {"role": "assistant", "content": "",
                     "tool_calls": [call("c_x", "delete_everything", {})]},
                    finish="tool_calls")
            if n == 2:
                return 200, completion(
                    {"role": "assistant", "content": "",
                     "tool_calls": [call("c_y", "edit", '{"patch": "半截')]},
                    finish="tool_calls")
            return 200, completion(
                {"role": "assistant", "content": "",
                 "tool_calls": [call("c_z", "edit", {"patch": TOY_PATCH})]},
                finish="tool_calls")

        fake, summary, _, _ = self.run_pipeline(handler)
        self.assertEqual(summary["status"], "completed", summary["notes"])
        results = {}
        for _, body in fake.requests:
            for m in body["messages"]:
                if m["role"] == "tool":
                    results[m["tool_call_id"]] = m["content"]
        self.assertIn("未知工具", results["c_x"])
        self.assertIn("不是合法 JSON", results["c_y"])

    def test_read_file_path_escape_refused(self):
        def handler(body, n):
            if n == 1:
                return 200, completion(
                    {"role": "assistant", "content": "",
                     "tool_calls": [call("c_1", "read_file",
                                         {"path": "../../etc/passwd"})]},
                    finish="tool_calls")
            return 200, completion(
                {"role": "assistant", "content": "",
                 "tool_calls": [call("c_2", "edit", {"patch": TOY_PATCH})]},
                finish="tool_calls")

        fake, summary, _, _ = self.run_pipeline(handler)
        self.assertEqual(summary["status"], "completed", summary["notes"])
        tool_msg = [m for m in fake.requests[1][1]["messages"]
                    if m["role"] == "tool"][0]
        self.assertIn("逃逸", tool_msg["content"])
        self.assertNotIn("root:", tool_msg["content"])


class TestDowngradeAndTruncation(NativeBase):
    def test_502_schema_error_downgrades_to_json_tier(self):
        def handler(body, n):
            if body.get("tools"):
                return 502, {"error": {"message":
                                       "tool schema validation failed: "
                                       "strict / non-local $ref not allowed"}}
            return 200, completion(
                {"role": "assistant",
                 "content": json.dumps({"patch": TOY_PATCH})})

        fake, summary, ledger, _ = self.run_pipeline(handler)
        self.assertEqual(summary["status"], "completed", summary["notes"])
        self.assertEqual(summary["model"]["tool_call_mode"], "json")
        downgrades = [r for r in ledger
                      if r["payload"].get("class")
                      == "tools_rejected_downgrade_json"]
        self.assertEqual(len(downgrades), 1)
        self.assertEqual(downgrades[0]["payload"]["code"], "schema_error")
        self.assertNotIn("tools", fake.requests[1][1])
        self.assertIn("JSON", fake.requests[1][1]["messages"][0]["content"])

    def test_parser_none_400_downgrades(self):
        def handler(body, n):
            if body.get("tools"):
                return 400, {"error": {"message":
                                       "tool_call_parser is none: requests "
                                       "declaring tools are rejected"}}
            return 200, completion(
                {"role": "assistant",
                 "content": json.dumps({"patch": TOY_PATCH})})

        _, summary, ledger, _ = self.run_pipeline(handler)
        self.assertEqual(summary["status"], "completed", summary["notes"])
        codes = [r["payload"].get("code") for r in ledger
                 if r["payload"].get("class")
                 == "tools_rejected_downgrade_json"]
        self.assertEqual(codes, ["parser_not_configured"])

    def test_always_502_no_downgrade_loop(self):
        def handler(body, n):
            return 502, {"error": {"message": "schema error"}}

        fake, summary, _, _ = self.run_pipeline(handler)
        self.assertEqual(summary["status"], "env_error")
        self.assertEqual(len(fake.requests), 2)  # tools 一次 + 降级一次，不循环

    def test_truncated_tool_call_discarded_and_retried(self):
        partial = json.dumps({"patch": TOY_PATCH})[:80]  # 残片 arguments
        def handler(body, n):
            if n == 1:
                return 200, completion(
                    {"role": "assistant", "content": "",
                     "reasoning_content": "思考" * 500,
                     "tool_calls": [call("c_t", "edit", partial)]},
                    finish="length")
            return 200, completion(
                {"role": "assistant", "content": "",
                 "tool_calls": [call("c_ok", "edit", {"patch": TOY_PATCH})]},
                finish="tool_calls")

        fake, summary, ledger, _ = self.run_pipeline(handler)
        self.assertEqual(summary["status"], "completed", summary["notes"])
        trunc = [r for r in ledger
                 if r["payload"].get("class") == "budget_truncation"]
        self.assertEqual(len(trunc), 1)
        # 重试消息说明截断，且残片 call 不进历史（无配对污染）
        msgs = fake.requests[1][1]["messages"]
        self.assertTrue(any("截断" in str(m.get("content"))
                            for m in msgs))
        self.assertFalse(any(m.get("tool_calls") for m in msgs))

    def test_plain_text_instead_of_tool_then_retry(self):
        # tool_choice=auto 下模型回纯文本（required 事后校验坑的对应场景）：
        # 不崩，外层修复轮反馈后第二轮走原生档收尾
        def handler(body, n):
            if n == 1:
                return 200, completion(
                    {"role": "assistant", "content": "我觉得应该加个函数。"})
            return 200, completion(
                {"role": "assistant", "content": "",
                 "tool_calls": [call("c_2", "edit", {"patch": TOY_PATCH})]},
                finish="tool_calls")

        _, summary, _, _ = self.run_pipeline(handler)
        self.assertEqual(summary["status"], "completed", summary["notes"])


class TestModelCompatDetails(unittest.TestCase):
    def make_model(self, handler, suffix=""):
        fake = FakeEndpoint(handler)
        self.addCleanup(fake.close)
        return fake, OpenAICompatibleModel(endpoint=fake.url + suffix,
                                           name="fake")

    def test_sanitize_strips_strict_and_remote_ref_keeps_local(self):
        dirty = [{"type": "function", "function": {
            "name": "x", "strict": True,
            "parameters": {"type": "object", "properties": {
                "a": {"$ref": "https://example.com/schema.json"},
                "b": {"$ref": "#/$defs/b"}}}}}]
        clean, notes = sanitize_tools(dirty)
        dumped = json.dumps(clean)
        self.assertNotIn('"strict"', dumped)
        self.assertNotIn("example.com", dumped)
        self.assertIn("#/$defs/b", dumped)
        self.assertEqual(len(notes), 2)
        self.assertTrue(dirty[0]["function"]["strict"])  # 入参不被改

        captured = {}
        def handler(body, n):
            captured.update(body)
            return 200, completion({"role": "assistant", "content": "ok"})
        _, model = self.make_model(handler)
        model.complete([{"role": "user", "content": "hi"}],
                       BudgetGovernor(), tools=dirty)
        self.assertNotIn('"strict"', json.dumps(captured))
        self.assertIs(captured["parallel_tool_calls"], False)

    def test_stream_include_usage_and_fragment_reassembly(self):
        args = json.dumps({"patch": TOY_PATCH})
        chunks = [
            {"choices": [{"delta": {"role": "assistant", "tool_calls": [
                {"index": 0, "id": "c_s", "type": "function",
                 "function": {"name": "ed", "arguments": ""}}]},
                "finish_reason": None}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "function": {"name": "it",
                                          "arguments": args[:50]}}]},
                "finish_reason": None}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": args[50:]}}]},
                "finish_reason": None}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            {"choices": [], "usage": {"prompt_tokens": 77,
                                      "completion_tokens": 33,
                                      "total_tokens": 110}},
        ]
        raw = ("".join(f"data: {json.dumps(c)}\n\n" for c in chunks)
               + "data: [DONE]\n\n").encode()
        captured = {}
        def handler(body, n):
            captured.update(body)
            return 200, raw
        _, model = self.make_model(handler)
        budget = BudgetGovernor()
        reply = model.complete([{"role": "user", "content": "hi"}], budget,
                               tools=AGENT_TOOLS, stream=True)
        self.assertEqual(captured["stream_options"], {"include_usage": True})
        self.assertTrue(captured["stream"])
        self.assertEqual(reply["finish_reason"], "tool_calls")
        self.assertEqual(json.loads(
            reply["tool_calls"][0]["function"]["arguments"])["patch"],
            TOY_PATCH)
        self.assertEqual((budget.prompt_tokens, budget.completion_tokens),
                         (77, 33))
        self.assertFalse(reply["usage_estimated"])

    def test_orphan_tool_history_rejected_before_send(self):
        def handler(body, n):  # 不应被调用
            return 200, completion({"role": "assistant", "content": "x"})
        fake, model = self.make_model(handler)
        with self.assertRaises(ValueError):
            model.complete(
                [{"role": "tool", "tool_call_id": "ghost",
                  "content": "x"}], BudgetGovernor(), tools=AGENT_TOOLS)
        with self.assertRaises(ValueError):  # call 缺结果同样拒发
            model.complete(
                [{"role": "assistant", "content": "",
                  "tool_calls": [call("c_1", "read_file", {"path": "a"})]}],
                BudgetGovernor(), tools=AGENT_TOOLS)
        self.assertEqual(fake.requests, [])

    def test_endpoint_v1_suffix_not_doubled(self):
        def handler(body, n):
            return 200, completion({"role": "assistant", "content": "ok"})
        fake, model = self.make_model(handler, suffix="/v1")
        model.complete([{"role": "user", "content": "hi"}], BudgetGovernor())
        self.assertEqual(fake.requests[0][0], "/v1/chat/completions")

    def test_usage_estimate_includes_tool_arguments(self):
        def handler(body, n):
            return 200, completion(
                {"role": "assistant", "content": "",
                 "tool_calls": [call("c_1", "edit", {"patch": TOY_PATCH})]},
                finish="tool_calls", usage=None)
        _, model = self.make_model(handler)
        budget = BudgetGovernor()
        reply = model.complete([{"role": "user", "content": "hi"}], budget,
                               tools=AGENT_TOOLS)
        self.assertTrue(reply["usage_estimated"])
        self.assertGreater(budget.completion_tokens, len(TOY_PATCH) // 8)

    def test_tool_choice_explicit_passthrough(self):
        captured = {}
        def handler(body, n):
            captured.update(body)
            return 200, completion({"role": "assistant", "content": "ok"})
        _, model = self.make_model(handler)
        model.complete([{"role": "user", "content": "hi"}],
                       BudgetGovernor(), tools=AGENT_TOOLS,
                       tool_choice="required")
        self.assertEqual(captured["tool_choice"], "required")

    def test_http_504_not_downgraded(self):
        def handler(body, n):
            return 504, {"error": {"message": "timeout_error"}}
        _, model = self.make_model(handler)
        with self.assertRaises(ConnectionError) as ctx:
            model.complete([{"role": "user", "content": "hi"}],
                           BudgetGovernor(), tools=AGENT_TOOLS)
        self.assertNotIsInstance(ctx.exception, ToolCallRejected)

    def test_mock_native_and_text_tiers(self):
        mock = MockModel()
        budget = BudgetGovernor()
        native = mock.complete([{"role": "user", "content": "加 truncate"}],
                               budget, tools=AGENT_TOOLS)
        self.assertEqual(native["tool_calls"][0]["function"]["name"], "edit")
        text = mock.complete([{"role": "user", "content": "加 truncate"}],
                             budget)
        self.assertIn("SEARCH", text["content"])


if __name__ == "__main__":
    unittest.main()
