"""Contracts and real-browser checks for the bundled order fixture."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from shipready.runner import fixture_revision, run_fixture


EXPECTED = {
    "dashboard_load": "PASS",
    "save_after_reload": "FAIL",
    "duplicate_guard": "FAIL",
    "search_filter": "FAIL",
    "order_total": "FAIL",
    "export_csv": "FAIL",
    "mobile_layout": "FAIL",
}


class FixtureRunnerTests(unittest.IsolatedAsyncioTestCase):
    def test_fixture_revision_is_variant_scoped_and_newline_stable(self):
        good = fixture_revision("good")
        self.assertRegex(good, r"^[a-f0-9]{64}$")
        self.assertEqual(good, fixture_revision("good"))
        self.assertNotEqual(good, fixture_revision("faulty"))
        with tempfile.TemporaryDirectory() as parent:
            template = Path(parent) / "fixture.html"
            with patch("shipready.runner._FIXTURE_HTML", template):
                template.write_bytes(b"<p>Hello</p>\n")
                lf = fixture_revision("good")
                template.write_bytes(b"<p>Hello</p>\r\n")
                self.assertEqual(lf, fixture_revision("good"))
                template.write_bytes(b"<p>Changed</p>\n")
                self.assertNotEqual(lf, fixture_revision("good"))

    async def test_only_bundled_fixture_names_are_supported(self):
        with tempfile.TemporaryDirectory() as parent:
            for raw in ("unknown", "OTHER", "https://example.invalid/", "", None):
                with self.subTest(raw=raw):
                    location = Path(parent) / "not-created"
                    with self.assertRaisesRegex(ValueError, "good.*faulty"):
                        await run_fixture(raw, location)
                    with self.assertRaisesRegex(ValueError, "good.*faulty"):
                        fixture_revision(raw)
                    self.assertFalse(location.exists())

    async def test_missing_browser_explicitly_blocks_not_passes(self):
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent)
            with patch.dict(os.environ, {"SHIPREADY_CHROMIUM_EXECUTABLE": str(root / "not-installed")}):
                cases = await run_fixture("good", root / "evidence")
            self.assertEqual({case["id"] for case in cases}, set(EXPECTED))
            self.assertEqual({case["status"] for case in cases}, {"BLOCKED"})
            self.assertTrue(all(case["actual"] and case["expected"] and not case["evidence"] for case in cases))

    async def test_bundled_browser_execution_and_evidence(self):
        with tempfile.TemporaryDirectory() as parent:
            for fixture in ("good", "faulty"):
                with self.subTest(fixture=fixture):
                    evidence = Path(parent) / fixture
                    cases = await run_fixture(fixture, evidence)
                    if fixture == "good" and cases and all(case["status"] == "BLOCKED" for case in cases):
                        why = cases[0]["actual"]
                        if os.environ.get("SHIPREADY_REQUIRE_BROWSER") == "1":
                            self.fail(f"Release evidence requires a working browser: {why}")
                        self.skipTest(f"Install Chromium to run browser checks: {why}")
                    actual = {case["id"]: case["status"] for case in cases}
                    expected = dict.fromkeys(EXPECTED, "PASS") if fixture == "good" else EXPECTED
                    self.assertEqual(actual, expected, [case["actual"] for case in cases])
                    for case in cases:
                        self.assertIn(f"{case['id']}.png", case["evidence"])
                        self.assertIn(f"{case['id']}.observation.json", case["evidence"])
                        screenshot = evidence / f"{case['id']}.png"
                        self.assertTrue(screenshot.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
                        observation = json.loads((evidence / f"{case['id']}.observation.json").read_text("utf-8"))
                        self.assertEqual(observation["fixture"], fixture)
                        self.assertEqual(observation["fixture_revision"], fixture_revision(fixture))
                        self.assertEqual(observation["case_id"], case["id"])
                        self.assertTrue(observation["observed"])
                        self.assertEqual(observation["actual"], case["actual"])
                    saved_csv = evidence / "actual-export.csv"
                    if fixture == "good":
                        self.assertIn("QA-002", saved_csv.read_text(encoding="utf-8"))
                    else:
                        self.assertFalse(saved_csv.exists())
                        export_verdict = next(case for case in cases if case["id"] == "export_csv")
                        self.assertIn("0 字节", export_verdict["actual"])
