from __future__ import annotations

import base64
import copy
import hashlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from shipready.project_flow import run_project_verification

_PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jfZsAAAAASUVORK5CYII=")


def _source(project_id: str = "project-one", **check_updates) -> dict:
    checks = [{"id": "visibility", "type": "visible", "title": "Check note", "test_id": "note", **check_updates}]
    html = '<p data-testid="note">Synthetic text</p>'
    data = json.dumps({"html": html, "checks": checks}, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return {
        "id": project_id, "name": "Test project",
        "html": html, "checks": checks, "revision": hashlib.sha256(data.encode("utf-8")).hexdigest(),
    }


def _runner(*, wrong_revision: bool = False, missing_image: bool = False, failure: Exception | None = None):
    module = types.ModuleType("shipready.project_runner")
    module.describe_registered_check = lambda check: f'{check.get("test_id")} appears'
    module.project_evidence_names = lambda case_id: (f"check-{case_id}.png", f"check-{case_id}.observation.json")
    calls = []

    async def run_registered_project(project: dict, path: Path) -> list[dict]:
        calls.append(project)
        if failure:
            raise failure
        output = []
        for check in project["checks"]:
            check_id = check["id"]
            names = [f"check-{check_id}.observation.json"]
            revision = "9" * 64 if wrong_revision else project["revision"]
            actual = "Observed visible"
            record = {
                "case_id": check_id, "project_id": project["id"], "fixture_revision": revision,
                "actual": actual, "observed": {"visible": True},
            }
            (path / names[0]).write_text(json.dumps(record), encoding="utf-8")
            if not missing_image:
                names.insert(0, f"check-{check_id}.png")
                (path / names[0]).write_bytes(_PNG)
            output.append({"id": check_id, "status": "PASS", "actual": actual, "evidence": names})
        return output

    module.run_registered_project = run_registered_project
    return module, calls


class RegisteredFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_plan_provenance_and_snapshot_pass(self):
        original = _source(title="汉字\u2028still one JSON physical line")
        preserve = copy.deepcopy(original)
        stub, calls = _runner()
        gateway = AsyncMock()
        events = []
        with tempfile.TemporaryDirectory() as folder, patch.dict(sys.modules, {stub.__name__: stub}), patch(
            "shipready.orchestrator.request_triage", gateway
        ):
            evidence = Path(folder)
            result = await run_project_verification(original, evidence, events.append)
            plan = (evidence / "acceptance-plan.json").read_text(encoding="utf-8")
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["fixture_revision"], preserve["revision"])
        self.assertEqual(result["model_mode"], "mock")
        self.assertEqual(len(calls), 1)
        self.assertEqual(original, preserve)
        self.assertIn("acceptance-plan.json", result["cases"][0]["evidence"])
        self.assertNotIn(preserve["html"], plan)
        ref = result["requirement_refs"][0]
        row = json.loads(plan.splitlines()[ref["start_line"] - 1].rstrip(","))
        self.assertEqual(ref["source"], "acceptance-plan.json")
        self.assertEqual(row["requirement_id"], ref["requirement_id"])
        self.assertEqual(row["check"], original["checks"][0])
        self.assertEqual(json.loads(plan)["project_revision"], preserve["revision"])
        self.assertEqual(row["expected"], result["cases"][0]["expected"])
        self.assertTrue(any("no external model" in event["message"] for event in events))
        gateway.assert_not_called()

    async def test_corrupt_revision_blocks_before_browser(self):
        bad = _source()
        bad["html"] += "<div>modified after registration</div>"
        stub, calls = _runner()
        events = []
        with tempfile.TemporaryDirectory() as folder, patch.dict(sys.modules, {stub.__name__: stub}):
            result = await run_project_verification(bad, Path(folder), events.append)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(calls, [])
        self.assertNotIn("executor", {e["type"] for e in events})

    async def test_missing_screenshot_or_observation_binding_withholds_pass(self):
        for options in ({"missing_image": True}, {"wrong_revision": True}):
            stub, _ = _runner(**options)
            with tempfile.TemporaryDirectory() as folder, patch.dict(sys.modules, {stub.__name__: stub}):
                result = await run_project_verification(_source(), Path(folder), lambda _e: None)
            self.assertEqual(result["status"], "UNVERIFIED")
            self.assertEqual(result["cases"][0]["status"], "UNVERIFIED")
            self.assertEqual(len(result["requirement_refs"]), 1)

    async def test_rule_change_not_misreported_as_fixed(self):
        stub, _ = _runner()
        results = []
        for snapshot in (_source(), _source(test_id="other"), _source(project_id="project-two")):
            with tempfile.TemporaryDirectory() as folder, patch.dict(sys.modules, {stub.__name__: stub}):
                results.append(await run_project_verification(snapshot, Path(folder), lambda _e: None))
        self.assertEqual(
            results[0]["requirement_refs"][0]["requirement_id"],
            results[1]["requirement_refs"][0]["requirement_id"],
        )
        self.assertNotEqual(results[0]["cases"][0]["expected"], results[1]["cases"][0]["expected"])
        self.assertNotEqual(
            results[0]["requirement_refs"][0]["requirement_id"],
            results[2]["requirement_refs"][0]["requirement_id"],
        )

    async def test_crashed_browser_returns_neutral_blocked_and_no_exception_leak(self):
        stub, _ = _runner(failure=RuntimeError("should not be in events or report"))
        events = []
        with tempfile.TemporaryDirectory() as folder, patch.dict(sys.modules, {stub.__name__: stub}):
            result = await run_project_verification(_source(), Path(folder), events.append)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["cases"][0]["status"], "BLOCKED")
        self.assertNotIn("should not be in events or report", str(result))
        self.assertNotIn("should not be in events or report", str(events))


if __name__ == "__main__":
    unittest.main()
