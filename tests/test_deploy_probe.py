"""deploy/ 探针与启动脚本离线测试：mock 端点 + 纯函数 + 脚本 dry-run/联调。

不租服务器、不真部署：服务端用 probe.py 内置 mock 冒充 InfiniLM，
验证 parser 写死、六样例、失败自诊断与探针不过不放行。
"""
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest

AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEPLOY_DIR = os.path.join(AGENT_DIR, "deploy")
PROBE_PY = os.path.join(DEPLOY_DIR, "probe.py")
START_SH = os.path.join(DEPLOY_DIR, "start_model.sh")

_spec = importlib.util.spec_from_file_location("deploy_probe", PROBE_PY)
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run_mock_probe(mode="good", model="mock-model"):
    server = probe.make_mock_server("127.0.0.1", 0, mode)
    threading.Thread(target=lambda: server.serve_forever(poll_interval=0.05), daemon=True).start()
    try:
        client = probe.ProbeClient(
            f"http://127.0.0.1:{server.server_address[1]}", model=model, timeout=10)
        return probe.run_probe(client, model_hint=model)
    finally:
        server.shutdown(); server.server_close()


def case_of(report, name):
    return next(c for c in report["cases"] if c["case"] == name)


class TestInferParser(unittest.TestCase):
    def test_supported_hints(self):
        cases = {
            "/data/shared/models/Qwen3-Coder-30B": "qwen3_coder",
            "Qwen3.5-27B": "qwen3_coder",
            "Qwen2.5-Coder-32B-Instruct": "hermes",
            "Qwen3-8B": "hermes",
            "Llama-3.3-70B-Instruct": "llama3_json",
            "Mistral-7B-Instruct-v0.3": "mistral",
            "MiniCPM5-2B": "minicpm5",
            "GLM-5.3": "glm5",
            "DeepSeek-V4-Flash": "deepseek_v4",
            "Kimi-K3": "kimi_k3",
        }
        for hint, expected in cases.items():
            with self.subTest(hint=hint):
                parser, deferred = probe.infer_parser(hint)
                self.assertEqual(parser, expected)
                self.assertIsNone(deferred)

    def test_deferred_models(self):
        for hint in ("DeepSeek-V3", "InternLM3-8B", "Kimi-K2-Instruct",
                     "MiniCPM4-MCP", "Gemma-3-27B"):
            with self.subTest(hint=hint):
                parser, deferred = probe.infer_parser(hint)
                self.assertIsNone(parser)
                self.assertIsNotNone(deferred)

    def test_unknown_model(self):
        self.assertEqual(probe.infer_parser("mystery-model-x"), (None, None))

    def test_deferred_not_swallowed_by_supported(self):
        # Kimi-K2 不能被 kimi 规则误判成 kimi_k3，MiniCPM4 不能误判 minicpm5
        self.assertEqual(probe.infer_parser("Kimi-K2")[1], "Kimi-K2")
        self.assertEqual(probe.infer_parser("MiniCPM4-8B")[1], "MiniCPM4-MCP")


class TestValidators(unittest.TestCase):
    def test_probe_tools_schema_clean(self):
        self.assertEqual(probe.validate_tool_schemas(probe.PROBE_TOOLS), [])

    def test_schema_strict_and_remote_ref_rejected(self):
        bad = [{"type": "function", "function": {
            "name": "x", "strict": True,
            "parameters": {"type": "object",
                           "properties": {"a": {"$ref": "https://example.com/s.json"}}}}}]
        errors = probe.validate_tool_schemas(bad)
        self.assertEqual(len(errors), 2)
        local = [{"type": "function", "function": {
            "name": "x", "parameters": {"type": "object",
                                        "properties": {"a": {"$ref": "#/$defs/a"}}}}}]
        self.assertEqual(probe.validate_tool_schemas(local), [])

    def test_validate_tool_calls_ok(self):
        parsed, diagnoses = probe.validate_tool_calls(
            [{"id": "call_1", "function": {"name": "read_file",
                                           "arguments": '{"path": "a.py"}'}}],
            probe.ALLOWED_NAMES)
        self.assertEqual(diagnoses, [])
        self.assertEqual(parsed[0]["arguments"], {"path": "a.py"})

    def test_validate_tool_calls_invalid_json(self):
        parsed, diagnoses = probe.validate_tool_calls(
            [{"id": "call_1", "function": {"name": "echo_text",
                                           "arguments": '{"text": "a"b}'}}],
            probe.ALLOWED_NAMES)
        self.assertEqual(parsed, [])
        self.assertEqual(diagnoses[0]["code"], "invalid_json_arguments")

    def test_validate_tool_calls_unknown_and_dup(self):
        _, d1 = probe.validate_tool_calls(
            [{"id": "c1", "function": {"name": "rm_rf", "arguments": "{}"}}],
            probe.ALLOWED_NAMES)
        self.assertEqual(d1[0]["code"], "unknown_tool")
        _, d2 = probe.validate_tool_calls(
            [{"id": "c1", "function": {"name": "read_file", "arguments": "{}"}},
             {"id": "c1", "function": {"name": "read_file", "arguments": "{}"}}],
            probe.ALLOWED_NAMES)
        self.assertEqual(d2[0]["code"], "history_id_mismatch")

    def test_history_pairing(self):
        good = [{"role": "assistant", "tool_calls": [{"id": "c1"}]},
                {"role": "tool", "tool_call_id": "c1", "content": "ok"}]
        self.assertEqual(probe.validate_history_pairing(good, require_complete=True), [])
        orphan = [{"role": "tool", "tool_call_id": "ghost", "content": "x"}]
        self.assertEqual(probe.validate_history_pairing(orphan)[0]["code"],
                         "history_id_mismatch")
        missing = [{"role": "assistant", "tool_calls": [{"id": "c1"}]}]
        self.assertEqual(probe.validate_history_pairing(missing), [])
        self.assertEqual(
            probe.validate_history_pairing(missing, require_complete=True)[0]["code"],
            "history_id_mismatch")

    def test_parse_sse_split_fragments(self):
        chunks = [
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "id": "call_9", "function": {"name": "read_", "arguments": ""}}]},
                "finish_reason": None}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "function": {"name": "file", "arguments": '{"pa'}}]},
                "finish_reason": None}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": 'th": "x.py"}'}}]},
                "finish_reason": None}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            {"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 2}},
        ]
        text = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
        message, finish, usage, error = probe.parse_sse(text)
        self.assertIsNone(error)
        self.assertEqual(finish, "tool_calls")
        self.assertEqual(usage["completion_tokens"], 2)
        parsed, diagnoses = probe.validate_tool_calls(
            message["tool_calls"], probe.ALLOWED_NAMES)
        self.assertEqual(diagnoses, [])
        self.assertEqual(parsed[0]["arguments"], {"path": "x.py"})

    def test_parse_sse_error_event(self):
        text = 'data: {"error": {"message": "timeout_error"}}\n\ndata: [DONE]\n\n'
        _, _, _, error = probe.parse_sse(text)
        self.assertEqual(error["code"], "server_timeout_504")


class TestDiagnosis(unittest.TestCase):
    def test_diagnose_http_patterns(self):
        cases = [
            (400, "tool_call_parser is none: tools rejected", "parser_not_configured"),
            (502, "schema validation failed: strict not allowed", "schema_error"),
            (502, "malformed tool call", "malformed_call_502"),
            (504, "engine timeout", "server_timeout_504"),
            (400, "tool_call_id mismatch", "history_id_mismatch"),
            (400, "unsupported model: deferred", "model_unsupported_deferred"),
        ]
        for status, body, code in cases:
            with self.subTest(body=body):
                d = probe.diagnose_http(status, body)
                self.assertEqual(d["code"], code)
                self.assertTrue(d["summary"] and d["fix"])


class TestMockProbeSuite(unittest.TestCase):
    def test_good_mock_all_six_pass(self):
        report = run_mock_probe("good")
        self.assertEqual(report["verdict"], "pass")
        self.assertEqual(report["summary"]["passed"], 6)
        for name in ("plain_text", "single_tool", "multi_tool", "streaming_split"):
            self.assertEqual(case_of(report, name)["status"], "pass", name)
            self.assertFalse(case_of(report, name)["endpoint_malformed"], name)
        # 畸形样例被识别拒绝：通过但标记 endpoint_malformed
        for name, code in (("invalid_json", "invalid_json_arguments"),
                           ("unknown_tool", "unknown_tool")):
            result = case_of(report, name)
            self.assertEqual(result["status"], "pass", name)
            self.assertTrue(result["endpoint_malformed"], name)
            self.assertEqual(result["diagnosis"]["code"], code, name)

    def test_parser_none_diagnosed(self):
        report = run_mock_probe("parser-none")
        self.assertEqual(report["verdict"], "fail")
        result = case_of(report, "single_tool")
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["diagnosis"]["code"], "parser_not_configured")
        self.assertIn("--tool-call-parser", result["diagnosis"]["fix"])
        # 普通文本不受 parser 影响；未知工具样例不许被 parser 的 400 冒充通过
        self.assertEqual(case_of(report, "plain_text")["status"], "pass")
        self.assertEqual(case_of(report, "unknown_tool")["status"], "fail")

    def test_truncated_diagnosed(self):
        report = run_mock_probe("truncated")
        self.assertEqual(report["verdict"], "fail")
        self.assertEqual(case_of(report, "single_tool")["diagnosis"]["code"],
                         "budget_truncation")

    def test_schema_error_diagnosed(self):
        report = run_mock_probe("schema-error")
        self.assertEqual(case_of(report, "single_tool")["diagnosis"]["code"],
                         "schema_error")

    def test_plain_text_required_diagnosed(self):
        report = run_mock_probe("plain-text-required")
        self.assertEqual(case_of(report, "single_tool")["diagnosis"]["code"],
                         "tool_choice_not_honored")

    def test_unsupported_model_diagnosed(self):
        report = run_mock_probe("unsupported-model", model="DeepSeek-V3")
        self.assertEqual(report["deferred_model"], "DeepSeek-V3")
        self.assertEqual(case_of(report, "single_tool")["diagnosis"]["code"],
                         "model_unsupported_deferred")

    def test_timeout_diagnosed(self):
        report = run_mock_probe("timeout")
        self.assertEqual(case_of(report, "plain_text")["diagnosis"]["code"],
                         "server_timeout_504")

    def test_unreachable_diagnosed_not_crash(self):
        client = probe.ProbeClient(f"http://127.0.0.1:{free_port()}", timeout=2)
        report = probe.run_probe(client)
        self.assertEqual(report["verdict"], "fail")
        self.assertEqual(case_of(report, "plain_text")["diagnosis"]["code"],
                         "server_unreachable")


class TestProbeCli(unittest.TestCase):
    def test_cli_mock_exit0_and_json(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "report.json")
            proc = subprocess.run(
                [sys.executable, PROBE_PY, "--mock", "--json-out", out],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("6/6", proc.stdout)
            report = json.load(open(out, encoding="utf-8"))  # noqa
            self.assertEqual(report["verdict"], "pass")

    def test_cli_infer_parser(self):
        proc = subprocess.run([sys.executable, PROBE_PY, "--infer-parser",
                               "/models/Kimi-K3"], capture_output=True, text=True)
        self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "kimi_k3"))
        proc = subprocess.run([sys.executable, PROBE_PY, "--infer-parser",
                               "/models/Gemma-3"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 3)
        self.assertIn("deferred", proc.stdout)


class TestStartModelScript(unittest.TestCase):
    def run_sh(self, *args, env=None):
        full_env = dict(os.environ, **(env or {}))
        return subprocess.run(["bash", START_SH, *args], capture_output=True,
                              text=True, timeout=120, env=full_env)

    def test_bash_syntax(self):
        proc = subprocess.run(["bash", "-n", START_SH],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_dry_run_auto_parser_and_configurable_port(self):
        proc = self.run_sh("--model", "/data/shared/models/Qwen3-Coder-30B",
                           "--port", "18001", "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("--tool-call-parser qwen3_coder", proc.stdout)
        self.assertIn("--port 18001", proc.stdout)
        self.assertIn("--model=/data/shared/models/Qwen3-Coder-30B", proc.stdout)

    def test_dry_run_explicit_parser_wins(self):
        proc = self.run_sh("--model", "/models/mystery", "--parser", "hermes",
                           "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("--tool-call-parser hermes", proc.stdout)

    def test_parser_none_rejected(self):
        proc = self.run_sh("--model", "/models/Qwen3-8B", "--parser", "none",
                           "--dry-run")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("none", proc.stderr)

    def test_invalid_parser_rejected(self):
        proc = self.run_sh("--model", "/models/Qwen3-8B", "--parser", "bogus",
                           "--dry-run")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("qwen3_coder", proc.stderr)

    def test_deferred_model_rejected_with_fallback_hint(self):
        proc = self.run_sh("--model", "/models/DeepSeek-V3", "--dry-run")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("deferred", proc.stderr)
        self.assertIn("JSON 指令", proc.stderr)

    def test_unknown_model_without_parser_rejected(self):
        proc = self.run_sh("--model", "/models/mystery", "--dry-run")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--parser", proc.stderr)

    def test_missing_model_dir_rejected(self):
        proc = self.run_sh("--model", "/nonexistent/Qwen3-8B", "--parser", "hermes")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("不存在", proc.stderr)

    def _mock_model_dir(self, d):
        model_dir = os.path.join(d, "Qwen3-8B")
        os.makedirs(model_dir)
        with open(os.path.join(model_dir, "config.json"), "w") as f:
            f.write("{}")
        return model_dir

    def test_daemon_integration_probe_passes(self):
        with tempfile.TemporaryDirectory() as d:
            port = free_port()
            proc = self.run_sh(
                "--model", self._mock_model_dir(d), "--port", str(port),
                "--server-script", PROBE_PY,
                "--log-file", os.path.join(d, "log.txt"),
                "--pid-file", os.path.join(d, "pid"), "--daemon",
                env={"INFINILM_EXTRA_ARGS": "--serve-mock --mock-mode good"})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("6/6", proc.stdout)
            self.assertIn(f"AGENT_MODEL_ENDPOINT=http://127.0.0.1:{port}",
                          proc.stdout)
            pid = int(open(os.path.join(d, "pid")).read())
            try:
                client = probe.ProbeClient(f"http://127.0.0.1:{port}", timeout=5)
                self.assertTrue(client.health()[0])
            finally:
                os.kill(pid, 15)

    def test_probe_failure_kills_server_and_diagnoses(self):
        with tempfile.TemporaryDirectory() as d:
            port = free_port()
            proc = self.run_sh(
                "--model", self._mock_model_dir(d), "--port", str(port),
                "--server-script", PROBE_PY,
                "--log-file", os.path.join(d, "log.txt"),
                "--pid-file", os.path.join(d, "pid"), "--daemon",
                env={"INFINILM_EXTRA_ARGS": "--serve-mock --mock-mode parser-none"})
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("parser_not_configured", proc.stdout)
            self.assertIn("不放行", proc.stderr)
            self.assertFalse(os.path.exists(os.path.join(d, "pid")))
            client = probe.ProbeClient(f"http://127.0.0.1:{port}", timeout=2)
            self.assertFalse(client.health()[0], "探针失败后服务必须被杀掉")


if __name__ == "__main__":
    unittest.main()
