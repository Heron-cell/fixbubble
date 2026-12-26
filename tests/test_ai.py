import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fixbubble.ai import AIError, analyze, build_request, parse_ai_content
from fixbubble.config import AIConfig
from fixbubble.models import RISK_BLOCKED, RISK_CONFIRM


class ParseTests(unittest.TestCase):
    def test_valid_json(self):
        content = json.dumps(
            {
                "title": "缺包",
                "summary": "安装即可",
                "command": "python -m pip install foo",
                "risk": "safe",
                "confidence": 0.9,
            }
        )
        diag = parse_ai_content(content, 123.0, clean_text="ModuleNotFoundError: No module named 'foo'")
        self.assertTrue(diag.matched)
        self.assertEqual(diag.source, "ai")
        self.assertEqual(diag.command, "python -m pip install foo")
        # AI 生成的命令即使自称 safe，也必须强制为 confirm
        self.assertEqual(diag.risk, RISK_CONFIRM)
        self.assertEqual(diag.latency_ms, 123.0)

    def test_code_fence(self):
        content = '```json\n{"title":"t","summary":"s","command":null,"risk":"safe","confidence":0.4}\n```'
        diag = parse_ai_content(content, 1.0)
        self.assertIsNone(diag.command)

    def test_bad_json(self):
        with self.assertRaises(AIError):
            parse_ai_content("not json", 1.0)

    def test_multiline_command_dropped(self):
        content = json.dumps({"title": "t", "summary": "s", "command": "echo hi\nrm -rf /", "risk": "safe"})
        diag = parse_ai_content(content, 1.0)
        self.assertIsNone(diag.command)
        self.assertIn("安全校验", diag.note)

    def test_blocked_risk_kept(self):
        content = json.dumps({"title": "t", "summary": "s", "command": "rm -rf /", "risk": "safe"})
        diag = parse_ai_content(content, 1.0)
        self.assertEqual(diag.risk, RISK_BLOCKED)

    def test_build_request(self):
        cfg = AIConfig(enabled=True, base_url="https://example.com/v1/", api_key="sk-test", model="m1")
        url, headers, body = build_request(cfg, "ModuleNotFoundError: No module named 'x'")
        self.assertEqual(url, "https://example.com/v1/chat/completions")
        self.assertEqual(headers["Authorization"], "Bearer sk-test")
        payload = json.loads(body)
        self.assertEqual(payload["model"], "m1")
        self.assertIn("No module named", payload["messages"][1]["content"])

    def test_build_request_redacts_secrets(self):
        cfg = AIConfig(enabled=True, base_url="https://example.com/v1/", api_key="sk-test", model="m1")
        _url, _headers, body = build_request(cfg, "failed token=super-secret-value\nModuleNotFoundError: x")
        payload = json.loads(body)
        content = payload["messages"][1]["content"]
        self.assertNotIn("super-secret-value", content)
        self.assertIn("***", content)


class _MockHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        _ = self.rfile.read(length)
        content = json.dumps(
            {
                "title": "缺依赖",
                "summary": "安装 foo",
                "command": "python -m pip install foo",
                "risk": "safe",
                "confidence": 0.8,
            }
        )
        data = json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class AnalyzeEndToEndTests(unittest.TestCase):
    def test_mock_server(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            cfg = AIConfig(
                enabled=True,
                base_url=f"http://127.0.0.1:{port}/v1",
                api_key="sk-test",
                model="mock",
                timeout_sec=5,
            )
            diag = analyze("WeirdError: unknown failure", cfg)
            self.assertEqual(diag.source, "ai")
            self.assertEqual(diag.command, "python -m pip install foo")
            self.assertEqual(diag.risk, RISK_CONFIRM)
        finally:
            server.shutdown()
            server.server_close()

    def test_disabled_raises(self):
        with self.assertRaises(AIError):
            analyze("x", AIConfig())


if __name__ == "__main__":
    unittest.main()
