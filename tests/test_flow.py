from __future__ import annotations

import base64
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from shipready.model_gateway import GatewayError, GatewaySettings, request_triage
from shipready.orchestrator import CASE_TITLES, run_verification, verify_observations, verdict_for

_PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jfZsAAAAASUVORK5CYII=")
_ENV = {
    "SHIPREADY_LIVE_ENABLED": "1",
    "SHIPREADY_API_BASE_URL": "https://provider.invalid/v1",
    "SHIPREADY_API_KEY": "demo-key-xyz",
    "SHIPREADY_MODEL": "demo/model",
}
_CASE = [{"id": "export_csv", "status": "FAIL", "actual": "should-not-leave-machine", "evidence": ["secret-path.png"]}]


def _message(content: object, **fields: object) -> dict:
    return {
        "choices": [{"message": {"content": json.dumps(content), **fields}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 42, "completion_tokens": 11},
    }


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    def test_config_is_explicit_and_secret_not_repr(self):
        with self.assertRaises(GatewayError):
            GatewaySettings.from_env({})
        settings = GatewaySettings.from_env(_ENV)
        self.assertEqual(settings.endpoint, "https://provider.invalid/v1/chat/completions")
        self.assertNotIn(_ENV["SHIPREADY_API_KEY"], repr(settings))
        for invalid in (
            "http://example.com/v1", "https://alice:foo@example.com/v1",
            "https://example.com/v1?q=x", "https://example.com/v1#x",
            "https://example.com/v1/chat/completions", "https://example.com/../else",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(GatewayError):
                GatewaySettings.from_env(_ENV | {"SHIPREADY_API_BASE_URL": invalid})
        settings = GatewaySettings.from_env(_ENV | {
            "SHIPREADY_API_BASE_URL": "http://127.0.0.1:1234/v1",
            "SHIPREADY_MODEL_ALLOW_LOOPBACK_HTTP": "1",
        })
        self.assertIn("127.0.0.1", settings.endpoint)

    async def test_authenticated_wire_request_allowlists_fields(self):
        def provider(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            self.assertEqual(str(request.url), "https://provider.invalid/v1/chat/completions")
            self.assertEqual(request.headers["Authorization"], "Bearer demo-key-xyz")
            self.assertEqual(payload["response_format"], {"type": "json_object"})
            self.assertNotIn("tools", payload)
            actual_body = payload["messages"][1]["content"]
            self.assertEqual(json.loads(actual_body), {"cases": [{"case_id": "export_csv", "verdict": "FAIL"}]})
            self.assertNotIn("demo-key-xyz", request.content.decode())
            return httpx.Response(200, json=_message({"issues": [{"case_id": "export_csv", "priority": "HIGH", "category": "EXPORT"}]}))
        result = await request_triage(GatewaySettings.from_env(_ENV), _CASE, transport=httpx.MockTransport(provider))
        self.assertEqual(result.issues[0].case_id, "export_csv")
        self.assertEqual(result.input_tokens, 42)
        self.assertEqual(result.calls, 1)

    async def test_provider_cannot_inject_actions_or_relabel_pass(self):
        for response in (
            _message({"issues": [{"case_id": "export_csv", "priority": "HIGH", "category": "EXPORT", "script": "ignored"}]}),
            _message({"issues": [{"case_id": "search_filter", "priority": "HIGH", "category": "SEARCH"}]}),
            _message({"issues": []}, tool_calls=[{"name": "invalid"}]),
            _message({"issues": [{"case_id": "export_csv", "priority": [], "category": "EXPORT"}]}),
        ):
            with self.subTest(response=response), self.assertRaises(GatewayError):
                await request_triage(
                    GatewaySettings.from_env(_ENV), _CASE,
                    transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=response)),
                )

    async def test_hard_retry_budget_and_no_error_body_leak(self):
        calls = 0

        def provider(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(429, text="demo-key-xyz provider diagnostics")

        cfg = GatewaySettings.from_env(_ENV | {
            "SHIPREADY_MODEL_MAX_RETRIES": "3",
            "SHIPREADY_MODEL_CALL_BUDGET": "2",
        })
        with self.assertRaisesRegex(GatewayError, "^Model provider returned HTTP 429$"):
            await request_triage(cfg, _CASE, transport=httpx.MockTransport(provider))
        self.assertEqual(calls, 2)

    async def test_no_redirect_or_credential_forward(self):
        calls = 0

        def redirect(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(302, headers={"Location": "https://different.invalid/"})
        with self.assertRaisesRegex(GatewayError, "HTTP 302"):
            await request_triage(GatewaySettings.from_env(_ENV), _CASE, transport=httpx.MockTransport(redirect))
        self.assertEqual(calls, 1)

    async def test_invalid_or_oversized_model_response(self):
        for content in (b"x" * 70000, b"\xffnot-json", b'{"choices":[]}'):
            with self.subTest(length=len(content)), self.assertRaises(GatewayError):
                await request_triage(
                    GatewaySettings.from_env(_ENV), _CASE,
                    transport=httpx.MockTransport(lambda _request: httpx.Response(200, content=content)),
                )


class FlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_without_opt_in_refuses_before_runner(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {}, clear=True):
            events = []
            model = await run_verification("good", "live", Path(folder), events.append)
            self.assertEqual(model["status"], "BLOCKED")
            self.assertEqual(model["model_mode"], "live")
            self.assertNotIn("executor", [ev["type"] for ev in events])

    async def test_known_fixtures_only(self):
        with tempfile.TemporaryDirectory() as folder:
            result = await run_verification("non-fixture", "mock", Path(folder), lambda _ev: None)
            self.assertEqual(result["status"], "BLOCKED")

    async def test_graph_mock_mode_routes_failure_without_external_calls(self):
        events = []
        stub = types.ModuleType("shipready.runner")

        async def runner(_fixture: str, directory: Path) -> list[dict]:
            result = []
            for case_id in CASE_TITLES:
                name = f"{case_id}.png"
                (directory / name).write_bytes(_PNG)
                result.append({
                    "id": case_id, "evidence": [name], "actual": "A measured observation",
                    "status": "FAIL" if case_id == "search_filter" else "PASS",
                })
            return result

        stub.run_fixture = runner
        gateway = AsyncMock()
        with tempfile.TemporaryDirectory() as folder, patch.dict(sys.modules, {"shipready.runner": stub}), patch(
            "shipready.orchestrator.request_triage", gateway
        ):
            result = await run_verification("faulty", "mock", Path(folder), events.append)
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(len(result["requirement_refs"]), len(CASE_TITLES))
        self.assertIn("diagnostician", [ev["type"] for ev in events])
        gateway.assert_not_called()

    async def test_failed_provider_does_not_relabel_browser_cases(self):
        events = []
        stub = types.ModuleType("shipready.runner")

        async def runner(_fixture: str, directory: Path) -> list[dict]:
            for case_id in CASE_TITLES:
                (directory / f"{case_id}.png").write_bytes(_PNG)
            return [
                {"id": i, "status": "PASS", "evidence": [f"{i}.png"], "actual": "A measured observation"}
                for i in CASE_TITLES
            ]

        stub.run_fixture = runner
        with tempfile.TemporaryDirectory() as folder, patch.dict(sys.modules, {"shipready.runner": stub}), patch.dict(
            "os.environ", _ENV, clear=True
        ), patch("shipready.orchestrator.request_triage", AsyncMock(side_effect=GatewayError("Model provider returned HTTP 401"))):
            result = await run_verification("good", "live", Path(folder), events.append)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["model_triage"]["functional_status"], "PASS")
        self.assertTrue(all(c["status"] == "PASS" for c in result["cases"]))
        self.assertNotIn("diagnostician", [ev["type"] for ev in events])

    def test_no_conclusive_verdict_without_valid_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            (d / "broken.png").write_bytes(b"invalid")
            (d / "ok.png").write_bytes(_PNG)
            (d / "data.csv").write_bytes(b"a,b\n")
            (d / "linked.png").symlink_to(d / "ok.png")
            for name in ["missing.png", "broken.png", "../ok.png", "data.csv", "linked.png"]:
                with self.subTest(name=name):
                    cases = verify_observations(
                        ["export_csv"], [{"id": "export_csv", "status": "PASS", "evidence": [name], "actual": "A measured observation"}], d
                    )
                    self.assertEqual(verdict_for(cases), "UNVERIFIED")
            cases = verify_observations(
                ["export_csv"], [{"id": "export_csv", "status": "FAIL", "evidence": ["ok.png", "data.csv"], "actual": "A measured observation"}], d
            )
            self.assertEqual(verdict_for(cases), "FAIL")
            self.assertEqual(cases[0]["evidence"], ["ok.png", "data.csv"])


if __name__ == "__main__":
    unittest.main()
