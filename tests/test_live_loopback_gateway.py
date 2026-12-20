"""Exercise the real Gateway HTTP transport against a local synthetic provider.

This confirms integration behavior only; it does not validate an LLM provider's
compatibility, model behavior, reasoning quality, tokens, cost, or latency.
"""
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from shipready.api import create_app

_SYNTHETIC_CREDENTIAL = "shipready-loopback-fixture-credential"
_EXPECTED_ISSUE = {"case_id": "save_after_reload", "priority": "HIGH", "category": "PERSISTENCE"}


class LoopbackGatewayTests(unittest.TestCase):
    def test_http_transport_advisory_cannot_change_browser_verdict(self):
        requests = []

        class Provider(BaseHTTPRequestHandler):
            def do_POST(self):
                if self.path != "/v1/chat/completions":
                    self.send_error(404)
                    return
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 8192:
                    self.send_error(400)
                    return
                body = json.loads(self.rfile.read(size))
                requests.append((self.path, self.headers.get("Authorization"), body))
                content = json.dumps({"issues": [_EXPECTED_ISSUE]})
                response = json.dumps({
                    "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 31, "completion_tokens": 12},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, *_args):
                # Do not log request information, even for the synthetic server.
                pass

        try:
            provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        except OSError as exc:
            if os.environ.get("SHIPREADY_REQUIRE_LOOPBACK") == "1":
                self.fail(f"Loopback evidence requires a local test socket: {exc}")
            self.skipTest("Loopback fixture HTTP needs a local test socket")
        serve = threading.Thread(target=provider.serve_forever, daemon=True)
        serve.start()
        self.addCleanup(provider.server_close)
        self.addCleanup(serve.join, 3)
        self.addCleanup(provider.shutdown)

        base = f"http://127.0.0.1:{provider.server_port}/v1"
        env = {
            "SHIPREADY_LIVE_ENABLED": "0",
            "SHIPREADY_MODEL_ALLOW_LOOPBACK_HTTP": "1",
            "SHIPREADY_API_BASE_URL": base,
            "SHIPREADY_MODEL": "synthetic-loopback-model",
            "SHIPREADY_API_KEY": _SYNTHETIC_CREDENTIAL,
            "SHIPREADY_MODEL_TOKEN_FIELD": "max_tokens",
            "SHIPREADY_MODEL_MAX_TOKENS": "320",
            "SHIPREADY_MODEL_TIMEOUT_S": "4",
            "SHIPREADY_MODEL_MAX_RETRIES": "0",
            "SHIPREADY_MODEL_CALL_BUDGET": "1",
        }
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, env), TestClient(
            create_app(data_dir=Path(temp)), base_url="http://127.0.0.1"
        ) as api:
            def run(fixture, mode):
                created = api.post("/api/runs", json={"fixture": fixture, "model_mode": mode})
                self.assertEqual(created.status_code, 202)
                url = "/api/runs/" + created.json()["id"]
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    result = api.get(url + "/report.json")
                    self.assertEqual(result.status_code, 200)
                    if result.json()["status"] not in {"QUEUED", "RUNNING"}:
                        return url, result
                    time.sleep(0.05)
                self.fail("Local verification did not complete before the test deadline")

            self.assertFalse(api.get("/api/health").json()["live_configured"])
            _, blocked_response = run("faulty", "live")
            self.assertEqual(blocked_response.json()["status"], "BLOCKED")
            self.assertEqual(requests, [])

            os.environ["SHIPREADY_LIVE_ENABLED"] = "1"
            self.assertTrue(api.get("/api/health").json()["live_configured"])
            _, mock_response = run("faulty", "mock")
            self.assertEqual(requests, [])
            mock_result = mock_response.json()
            if mock_result["status"] == "BLOCKED":
                if os.environ.get("SHIPREADY_REQUIRE_BROWSER") == "1":
                    self.fail(f"Release QA requires Chromium: {mock_result['cases'][:1]}")
                self.skipTest("Install Chromium to run end-to-end loopback QA")
            self.assertEqual(mock_result["status"], "FAIL")

            url, live_response = run("faulty", "live")
            result = live_response.json()
            self.assertEqual(result["status"], "FAIL")
            self.assertEqual(result["model_mode"], "live")
            self.assertEqual(len(requests), 1)
            path, authorization, outbound = requests[0]
            self.assertEqual(path, "/v1/chat/completions")
            self.assertEqual(authorization, "Bearer " + _SYNTHETIC_CREDENTIAL)
            self.assertEqual(set(outbound), {"model", "messages", "response_format", "max_tokens", "stream"})
            self.assertEqual(outbound["model"], "synthetic-loopback-model")
            self.assertFalse(outbound["stream"])
            self.assertEqual(outbound["response_format"], {"type": "json_object"})
            self.assertEqual([row["role"] for row in outbound["messages"]], ["system", "user"])
            payload = json.loads(outbound["messages"][1]["content"])
            self.assertEqual(set(payload), {"cases"})
            self.assertTrue(all(set(case) == {"case_id", "verdict"} for case in payload["cases"]))
            self.assertEqual(
                {case["case_id"]: case["verdict"] for case in payload["cases"]},
                {case["id"]: case["status"] for case in mock_result["cases"]},
            )
            self.assertEqual(
                {case["id"]: case["status"] for case in result["cases"]},
                {case["id"]: case["status"] for case in mock_result["cases"]},
            )
            triage = result["metadata"]["model_triage"]
            self.assertEqual(triage["issues"], [_EXPECTED_ISSUE])
            self.assertEqual(triage["functional_status"], "FAIL")
            self.assertEqual(triage["calls"], 1)
            self.assertEqual(triage["input_tokens"], 31)
            self.assertEqual(triage["output_tokens"], 12)
            for path in (url + "/report.json", url + "/report.html", url + "/FIX_TASKS.md"):
                rendered = api.get(path)
                self.assertEqual(rendered.status_code, 200)
                self.assertNotIn(base, rendered.text)
                self.assertNotIn(_SYNTHETIC_CREDENTIAL, rendered.text)
