"""Failure-review reads preserve historical verdicts and use only scoped evidence.

The bundled page runs in real Chromium. Model replies, where tested, come from an
in-process MockTransport: no provider network access or user credential is used.
"""

from __future__ import annotations

import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
from PIL import Image

from shipready.api import create_app
from shipready.model_gateway import request_triage

_CASE_ID = "order_total"
_ADVICE = {"case_id": _CASE_ID, "priority": "HIGH", "category": "CALCULATION"}
_RUNTIME = {
    "SHIPREADY_API_BASE_URL": "https://failure-review-test.invalid/v1",
    "SHIPREADY_API_KEY": "failure-review-local-test-only",
    "SHIPREADY_MODEL": "synthetic-review-test",
    "SHIPREADY_MODEL_CALL_BUDGET": "1",
    "SHIPREADY_MODEL_MAX_RETRIES": "0",
    "SHIPREADY_MODEL_TIMEOUT_S": "5",
    "SHIPREADY_MODEL_MAX_TOKENS": "320",
    "SHIPREADY_MODEL_TOKEN_FIELD": "max_tokens",
}


class FailureReviewContractTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def client(self) -> TestClient:
        return TestClient(create_app(data_dir=self.directory), base_url="http://127.0.0.1")

    def run_faulty(self, client: TestClient, mode: str) -> tuple[str, httpx.Response, dict]:
        response = client.post("/api/runs", json={"fixture": "faulty", "model_mode": mode})
        self.assertEqual(response.status_code, 202, response.text)
        path = f"/api/runs/{response.json()['id']}"
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            report = client.get(path + "/report.json")
            self.assertEqual(report.status_code, 200, report.text)
            result = report.json()
            if result["status"] not in {"QUEUED", "RUNNING"}:
                return path, report, result
            time.sleep(0.04)
        self.fail("Browser run did not finish during failure-review test")

    def assert_functional_review(self, result: dict) -> dict:
        cases = {row["id"]: row for row in result["cases"]}
        if cases and {row["status"] for row in cases.values()} == {"BLOCKED"}:
            if os.environ.get("SHIPREADY_REQUIRE_BROWSER") != "1":
                self.skipTest("Install Chromium to exercise real failure-review screenshots")
        self.assertEqual(len(cases), 7, result.get("events"))
        self.assertEqual(sum(row["status"] == "FAIL" for row in cases.values()), 6, cases)
        self.assertEqual(cases["dashboard_load"]["status"], "PASS")
        self.assertEqual(cases[_CASE_ID]["status"], "FAIL")
        self.assertTrue(cases[_CASE_ID]["actual"])
        self.assertTrue(cases[_CASE_ID]["expected"])
        return cases[_CASE_ID]

    def test_browser_artifact_link_scope_and_unavailable_evidence_do_not_rewrite_reports(self) -> None:
        with patch.dict(os.environ, {"SHIPREADY_LIVE_ENABLED": "0"}), self.client() as client:
            path, before, result = self.run_faulty(client, "mock")
            case = self.assert_functional_review(result)
            self.assertEqual(result["status"], "FAIL")
            self.assertNotIn("model_triage", result["metadata"])
            screenshot = f"{_CASE_ID}.png"
            observation = f"{_CASE_ID}.observation.json"
            files = {entry["filename"]: entry for entry in result["metadata"]["evidence_manifest"]}
            self.assertEqual(set(case["evidence"]), {screenshot, observation})
            captures = {}
            for name in case["evidence"]:
                response = client.get(f"{path}/artifacts/{name}")
                self.assertEqual(response.status_code, 200, response.text[:140])
                self.assertEqual(files[name]["bytes"], len(response.content))
                self.assertEqual(files[name]["sha256"], hashlib.sha256(response.content).hexdigest())
                captures[name] = response
            self.assertEqual(captures[screenshot].headers["content-type"], "image/png")
            self.assertIn("inline", captures[screenshot].headers["content-disposition"])
            with Image.open(BytesIO(captures[screenshot].content)) as decoded:
                self.assertEqual(decoded.format, "PNG")
                self.assertGreater(decoded.width, 1)
                self.assertGreater(decoded.height, 1)
                decoded.verify()
            observed = captures[observation].json()
            self.assertEqual(observed["case_id"], _CASE_ID)
            self.assertEqual(observed["fixture"], result["fixture"])
            self.assertEqual(observed["fixture_revision"], result["metadata"]["fixture_revision"])
            self.assertEqual(observed["actual"], case["actual"])

            blocked_path, _, blocked = self.run_faulty(client, "live")
            self.assertEqual(blocked["status"], "BLOCKED")
            self.assertEqual(blocked["cases"], [])
            self.assertNotIn("model_triage", blocked["metadata"])
            # A file name and physical presence are not an association to that run.
            (self.directory / "evidence" / blocked["id"] / screenshot).write_bytes(captures[screenshot].content)
            self.assertEqual(client.get(f"{blocked_path}/artifacts/{screenshot}").status_code, 404)

            evidence_path = self.directory / "evidence" / result["id"] / screenshot
            preserved_image = evidence_path.read_bytes()
            before_html = client.get(path + "/report.html").content
            self.assertIn(f"artifacts/{screenshot}".encode(), before_html)
            evidence_path.unlink()  # Simulate a missing file only in disposable test data.
            self.assertEqual(client.get(f"{path}/artifacts/{screenshot}").status_code, 404)
            self.assertEqual(client.get(path).content, before.content)
            self.assertEqual(client.get(path + "/report.json").content, before.content)
            self.assertEqual(client.get(path + "/report.html").content, before_html)
            evidence_path.write_bytes(preserved_image)
        with self.client() as restarted:
            self.assertEqual(restarted.get(path + "/report.json").content, before.content)
            self.assertEqual(restarted.get(f"{path}/artifacts/{screenshot}").content, preserved_image)

    def test_live_advice_and_rejected_provider_verdict_never_replace_failed_case_evidence(self) -> None:
        requests = []
        model_reply = {"issues": [_ADVICE]}

        def provider(req: httpx.Request) -> httpx.Response:
            requests.append(req.url)
            return httpx.Response(200, json={
                "choices": [{"message": {"content": json.dumps(model_reply)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 16, "completion_tokens": 12},
            })

        async def request_local(settings, cases):
            return await request_triage(settings, cases, transport=httpx.MockTransport(provider))

        with (
            patch.dict(os.environ, {**_RUNTIME, "SHIPREADY_LIVE_ENABLED": "1"}),
            patch("shipready.orchestrator.request_triage", request_local),
            self.client() as client,
        ):
            path, before, accepted = self.run_faulty(client, "live")
            case = self.assert_functional_review(accepted)
            self.assertEqual(accepted["status"], "FAIL")
            self.assertEqual(accepted["metadata"]["model_triage"], {
                "status": "COMPLETE", "functional_status": "FAIL", "calls": 1,
                "input_tokens": 16, "output_tokens": 12, "issues": [_ADVICE],
            })

            model_reply["status"] = "PASS"  # Invalid provider content, not a browser result.
            rejected_path, rejected_report, rejected = self.run_faulty(client, "live")
            self.assertEqual(self.assert_functional_review(rejected), case)
            self.assertEqual(rejected["status"], "BLOCKED")
            self.assertEqual(rejected["metadata"]["model_triage"], {
                "status": "BLOCKED", "functional_status": "FAIL",
            })
            self.assertEqual(len(requests), 2)
            self.assertTrue(all(str(url) == _RUNTIME["SHIPREADY_API_BASE_URL"] + "/chat/completions" for url in requests))
            for name in case["evidence"]:
                response = client.get(f"{rejected_path}/artifacts/{name}")
                self.assertEqual(response.status_code, 200)
            self.assertEqual(client.get(path + "/report.json").content, before.content)
            self.assertNotIn(_RUNTIME["SHIPREADY_API_KEY"], rejected_report.text)


if __name__ == "__main__":
    unittest.main()
