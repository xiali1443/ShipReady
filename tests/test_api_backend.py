"""Integration of FastAPI routes and SQLite, with a stub verification dependency.

Real browser/fixture integration lives in the independent QA suite; these tests
do not count stub evidence as evidence of browser or model functionality.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from shipready.api import create_app
from shipready.db import RunStore


async def stub_verify(fixture, model_mode, evidence_dir, emit):
    emit({"type": "case.started", "message": "Stub handoff.", "case_id": "contract"})
    (evidence_dir / "contract.json").write_text('{"test":"adapter-contract"}', encoding="utf-8")
    return {
        "status": {"good": "PASS", "faulty": "FAIL"}[fixture],
        "model_mode": model_mode,
        "cases": [{
            "id": "contract", "title": "<not markup>", "expected": "Stub route verification.",
            "actual": "<unexpected markup>", "status": "PASS" if fixture == "good" else "FAIL",
            "evidence": ["contract.json"],
        }],
    }


def wait_run(client: TestClient, run_id: str) -> dict:
    for _ in range(100):
        run = client.get(f"/api/runs/{run_id}").json()
        if run["status"] not in {"QUEUED", "RUNNING"}:
            return run
        time.sleep(0.02)
    raise AssertionError("Run did not finish in test deadline.")


class BackendTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)

    def app(self, stub=stub_verify):
        return create_app(data_dir=self.data, verifier=stub)

    def test_validation_and_origin(self):
        with TestClient(self.app()) as c:
            self.assertEqual(c.get("/api/health").json()["fixture_ids"], ["good", "faulty"])
            self.assertEqual(c.post("/api/runs", json={"fixture": "external"}).status_code, 422)
            secret = "value-that-should-not-be-in-validation-output"
            res = c.post("/api/runs", json={"fixture": "good", "unexpected": secret})
            self.assertEqual(res.status_code, 422)
            self.assertNotIn(secret, res.text)
            self.assertEqual(c.post("/api/runs", json={"fixture": "good"}, headers={"Origin": "https://example.invalid"}).status_code, 403)
            self.assertEqual(c.get("/api/runs").json(), [])

    def test_persists_result_stream_and_evidence(self):
        with TestClient(self.app()) as c:
            create = c.post("/api/runs", json={"fixture": "faulty", "model_mode": "mock"})
            self.assertEqual(create.status_code, 202)
            run_id = create.json()["id"]
            done = wait_run(c, run_id)
            self.assertEqual(done["status"], "FAIL")
            self.assertEqual(done["cases"][0]["evidence"], ["contract.json"])
            self.assertEqual(c.get(f"/api/runs/{run_id}/report.json").json(), done)
            html = c.get(f"/api/runs/{run_id}/report.html")
            self.assertIn("&lt;unexpected markup&gt;", html.text)
            self.assertNotIn("<unexpected markup>", html.text)
            self.assertIn("default-src", html.headers["content-security-policy"])
            artifact = c.get(f"/api/runs/{run_id}/artifacts/contract.json")
            self.assertEqual(artifact.json(), {"test": "adapter-contract"})
            self.assertIn("attachment", artifact.headers["content-disposition"])
            self.assertEqual(done["metadata"]["evidence_manifest"], [{
                "filename": "contract.json", "bytes": len(artifact.content),
                "sha256": hashlib.sha256(artifact.content).hexdigest(),
            }])
            self.assertEqual(c.get(f"/api/runs/{run_id}/artifacts/not-found.png").status_code, 404)
            events = c.get(f"/api/runs/{run_id}/events")
            payloads = [json.loads(row[6:]) for row in events.text.splitlines() if row.startswith("data: ")]
            self.assertEqual(payloads, done["events"])
            partial = c.get(f"/api/runs/{run_id}/events", headers={"Last-Event-ID": str(payloads[0]["seq"])})
            self.assertNotIn("run.queued", partial.text)
            self.assertEqual(c.delete(f"/api/runs/{run_id}").status_code, 409)
        with TestClient(self.app()) as c:
            self.assertEqual(c.get("/api/runs").json()[0], done)

    def test_no_evidence_cannot_pass(self):
        async def empty(fixture, mode, directory, emit):
            return {"status": "PASS", "model_mode": mode, "cases": [
                {"id": "A", "status": "PASS", "evidence": ["not-created.png"]}
            ]}
        with TestClient(self.app(empty)) as c:
            run_id = c.post("/api/runs", json={"fixture": "good"}).json()["id"]
            result = wait_run(c, run_id)
            self.assertEqual(result["status"], "UNVERIFIED")
            self.assertEqual(result["cases"][0]["status"], "UNVERIFIED")

    def test_cancels_running_and_queued(self):
        entered = threading.Event()
        interrupted = threading.Event()

        async def slow(fixture, mode, directory, emit):
            entered.set()
            try:
                await asyncio.sleep(60)
            finally:
                interrupted.set()
            raise AssertionError("Expected cancellation")

        with TestClient(self.app(slow)) as c:
            main = c.post("/api/runs", json={"fixture": "good"}).json()["id"]
            self.assertTrue(entered.wait(1))
            queued = c.post("/api/runs", json={"fixture": "good"}).json()["id"]
            self.assertEqual(c.delete(f"/api/runs/{queued}").json()["status"], "CANCELLED")
            self.assertEqual(c.delete(f"/api/runs/{main}").json()["status"], "CANCELLED")
            self.assertTrue(interrupted.wait(1))
            self.assertEqual(c.delete(f"/api/runs/{main}").json()["status"], "CANCELLED")

    def test_recovery_marks_interrupted_run_blocked(self):
        store = RunStore(self.data / "runs.sqlite3")
        store.initialize()
        store.create("old", "good", "mock")
        store.start("old")
        with TestClient(self.app()) as c:
            stale = c.get("/api/runs/old").json()
            self.assertEqual(stale["status"], "BLOCKED")
            self.assertEqual(stale["events"][-1]["status"], "BLOCKED")


if __name__ == "__main__":
    unittest.main()
