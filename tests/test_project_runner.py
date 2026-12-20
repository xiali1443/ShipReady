"""Real-browser tests for bounded offline imports; never visit a remote site."""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from shipready.project_runner import project_evidence_names, run_registered_project

_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body{max-width:100%;margin:14px;font:16px system-ui} input {max-width:100%}
</style></head><body>
<h1 data-testid="ledger.title">Local notebook</h1><p data-testid="note:display"></p>
<label>Label <input data-testid="note-input"></label>
<button data-testid="toggle">Mark ready</button>
<button data-testid="persist">Save</button>
<p data-testid="indicator">Not ready</p>
<p data-testid="context-net">Checking offline mode</p>
<script>
const text = document.querySelector('[data-testid="note:display"]');
const input = document.querySelector('input');
text.textContent = localStorage.getItem('note') || 'No entry';
document.querySelector('[data-testid="toggle"]').onclick = function () {
  document.querySelector('[data-testid="indicator"]').textContent = 'Marked ready';
};
document.querySelector('[data-testid="persist"]').onclick = function () {
  localStorage.setItem('note', input.value);
  text.textContent = input.value;
};
fetch("https://unroutable.invalid/never-fetch", {cache:"no-store"}).then(
  () => document.querySelector('[data-testid="context-net"]').textContent = "Unexpected request",
  () => document.querySelector('[data-testid="context-net"]').textContent = "Offline confirmed"
);
</script></body></html>"""
_CHECKS = [
    {"id": "title", "title": "Title", "type": "visible", "test_id": "ledger.title"},
    {"id": "initial", "title": "New context", "type": "text_contains", "test_id": "note:display", "expected": "No entry"},
    {"id": "mark", "title": "Mark", "type": "click_then_text", "action_test_id": "toggle", "test_id": "indicator", "expected": "Marked ready"},
    {"id": "restore", "title": "Restore after reload", "type": "fill_click_reload_text", "input_test_id": "note-input",
     "action_test_id": "persist", "test_id": "note:display", "expected": "Synthetic QA label", "value": "Synthetic QA label"},
    {"id": "reset", "title": "State not reused", "type": "text_contains", "test_id": "note:display", "expected": "No entry"},
    {"id": "mobile", "title": "Mobile", "type": "no_overflow"},
    {"id": "network", "title": "Offline", "type": "text_contains", "test_id": "context-net", "expected": "Offline confirmed"},
    {"id": "never", "title": "Expected gap", "type": "text_contains", "test_id": "indicator", "expected": "not ready"},
]


def _snapshot(html=_HTML, checks=_CHECKS):
    return {
        "id": "0" * 32, "name": "Synthetic checklist", "html": html,
        "revision": hashlib.sha256(json.dumps({"html": html, "checks": checks}).encode()).hexdigest(),
        "checks": checks,
    }


class ProjectRunnerTests(unittest.IsolatedAsyncioTestCase):
    def _require_browser(self, cases):
        if cases and all(row["status"] == "BLOCKED" and "Chromium" in row["actual"] for row in cases):
            if os.environ.get("SHIPREADY_REQUIRE_BROWSER") == "1":
                self.fail(cases[0]["actual"])
            self.skipTest("A sandboxed Chromium installation is required")

    async def test_action_modes_emit_actual_artifacts_in_isolated_contexts(self):
        with tempfile.TemporaryDirectory() as temp:
            path, project = Path(temp), _snapshot()
            cases = await run_registered_project(project, path)
            self._require_browser(cases)
            self.assertEqual(
                {item["id"]: item["status"] for item in cases},
                {row["id"]: "FAIL" if row["id"] == "never" else "PASS" for row in _CHECKS},
                cases,
            )
            for item in cases:
                image, note = project_evidence_names(item["id"])
                self.assertEqual(item["evidence"], [image, note])
                self.assertTrue((path / image).read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
                observation = json.loads((path / note).read_text(encoding="utf-8"))
                self.assertEqual(observation["project_revision"], project["revision"])
                self.assertEqual(observation["fixture_revision"], project["revision"])
                self.assertEqual(observation["case_id"], item["id"])
                self.assertEqual(observation["project_id"], project["id"])
                self.assertEqual(observation["actual"], item["actual"])
                self.assertNotIn("html", observation)
                self.assertNotIn("fetch(", json.dumps(observation))

    async def test_missing_target_and_mobile_overflow_fail_with_evidence(self):
        checks = [
            {"id": "missing", "title": "Missing", "type": "visible", "test_id": "absent"},
            {"id": "overflow", "title": "Mobile", "type": "no_overflow"},
        ]
        html = _HTML.replace("body{max-width:100%", "body{min-width:680px")
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            cases = await run_registered_project(_snapshot(html, checks), path)
            self._require_browser(cases)
            self.assertEqual([item["status"] for item in cases], ["FAIL", "FAIL"], cases)
            self.assertTrue(all(item["evidence"] for item in cases))

    async def test_invalid_manifest_rejected_before_launch(self):
        good = _CHECKS[0]
        bad_checks = [
            [{**good, "id": "CON"}], [{**good, "id": "not:safe"}],
            [good, {**good, "id": good["id"].upper()}],
            [{**good, "test_id": "main h1"}], [{**good, "url": "https://example.invalid/"}],
            [{**good, "test_id": None}], [{"id": "x", "title": "x", "type": "eval"}],
            [{"id": "x", "title": "x", "type": "no_overflow", "test_id": "title"}],
            [{**good, "title": "x" * 161}], [{**good, "expected": "unused"}],
        ]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "not-created"
            for checks in bad_checks:
                with self.subTest(checks=checks):
                    with self.assertRaises(ValueError):
                        await run_registered_project(_snapshot(checks=checks), path)
                    self.assertFalse(path.exists())
            with self.assertRaises(ValueError):
                await run_registered_project(_snapshot(html="练" * (256 * 1024)), path)
            self.assertFalse(path.exists())

    async def test_missing_sandboxed_browser_is_blocked(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            with patch.dict(os.environ, {"SHIPREADY_CHROMIUM_EXECUTABLE": str(path / "missing")}):
                cases = await run_registered_project(_snapshot(), path / "evidence")
            self.assertEqual({item["status"] for item in cases}, {"BLOCKED"})
            self.assertTrue(all(not item["evidence"] for item in cases))
