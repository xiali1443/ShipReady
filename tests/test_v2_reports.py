"""Integration-owner v2 additive contract and export tests (no browser or model)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException

from shipready.api import create_app
from shipready.v2_common import connect, data_dir, request_scope, error
from shipready import v2_reports


def fixture():
    return {
        "run_id": "run_test", "project_id": "project_test", "revision": "a" * 64,
        "functional_status": "FAIL", "created_at": "2026-12-26T00:00:00Z",
        "cases": [
            {"case_id": "sum", "title": "<script>not markup</script>", "status": "FAIL",
             "expected": 5500, "actual": 2125, "evidence_ids": ["proof_a"]},
            {"case_id": "persist", "title": "持续保存", "status": "PASS",
             "expected": "kept", "actual": "kept", "evidence_ids": ["proof_b"]},
        ],
        "observations": [], "events": [],
        "evidence": [{"evidence_id": "proof_a", "filename": "a.png", "case_id": "sum", "kind": "screenshot"},
                     {"evidence_id": "proof_b", "filename": "b.png", "case_id": "persist", "kind": "screenshot"}],
    }


def diagnostics():
    return {"source": None, "impact": None, "analysis": [], "limitations": ["local model not requested"]}


class AdditiveContractTests(unittest.TestCase):
    def test_isolated_sidecar_and_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            with request_scope(directory, "request_example"):
                self.assertEqual(data_dir(), directory.resolve())
                con = connect()
                try:
                    with con:
                        con.execute("CREATE TABLE v2_contract_test (id INTEGER PRIMARY KEY)")
                        con.execute("INSERT INTO v2_contract_test VALUES (1)")
                    self.assertEqual(con.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                    self.assertEqual(con.execute("SELECT id FROM v2_contract_test").fetchone()["id"], 1)
                finally:
                    con.close()
                with self.assertRaises(HTTPException) as raised:
                    error(409, "STALE_REVISION", "base changed", "revision")
                self.assertEqual(raised.exception.detail["request_id"], "request_example")
            self.assertTrue((directory / "upgrade.sqlite3").is_file())
            self.assertFalse((directory / "runs.sqlite3").exists())

    def test_v2_errors_and_v1_response_are_distinct(self):
        with tempfile.TemporaryDirectory() as tmp:
            with TestClient(create_app(data_dir=Path(tmp))) as client:
                bad = client.get("/api/v2/this-route-does-not-exist")
                self.assertEqual(bad.status_code, 404)
                self.assertEqual(bad.json()["code"], "HTTP_404")
                self.assertEqual(bad.json()["request_id"], bad.headers["x-request-id"])
                cross = client.post("/api/v2/cases", json={}, headers={"Origin":"https://outside.invalid"})
                self.assertEqual(cross.status_code, 403)
                self.assertEqual(cross.json()["code"], "ORIGIN_NOT_ALLOWED")
                oversized = client.post("/api/v2/cases", content=b"{}", headers={"Content-Type":"application/json", "Content-Length":str(3*1024*1024)})
                self.assertEqual(oversized.status_code, 413)
                self.assertEqual(oversized.json()["code"], "BODY_TOO_LARGE")
                duplicate = client.post("/api/v2/cases", content=b'{"title":"one","title":"two"}', headers={"Content-Type":"application/json"})
                self.assertEqual(duplicate.status_code, 422)
                self.assertEqual(duplicate.json()["code"], "INVALID_JSON")
                old = client.post("/api/runs", json={"fixture": "unknown"})
                self.assertEqual(old.status_code, 422)
                self.assertIsInstance(old.json()["detail"], list)
                self.assertNotIn("code", old.json())
                self.assertEqual(client.get("/api/health").json()["fixture_ids"], ["good", "faulty"])
                ready = client.get("/api/v2/health").json()
                self.assertEqual(ready["status"], "ok")
                self.assertEqual(set(ready["components"]), {"v2_projects","v2_cases","v2_runs","v2_source","v2_analysis","v2_reports"})
                self.assertEqual(ready["missing"], [])

    def test_report_evidence_qualification_and_export_escaping(self):
        saved = fixture()
        def resolve(run_id, ident):
            self.assertEqual(run_id, "run_test")
            if ident == "proof_a":
                raise HTTPException(409, "tampered")
            return Path("unused")
        services = SimpleNamespace(get_run=lambda _id: saved, verified_evidence_path=resolve)
        with patch.object(v2_reports, "_run_services", return_value=services), patch.object(v2_reports, "_diagnostics", return_value=diagnostics()):
            report = v2_reports.report_snapshot("run_test")
            self.assertEqual(report["saved_functional_status"], "FAIL")
            self.assertEqual(report["report_functional_status"], "PARTIAL")
            self.assertEqual(report["case_qualifications"][0]["report_status"], "UNVERIFIED")
            self.assertEqual(saved["cases"][0]["status"], "FAIL")  # no mutation
            html = v2_reports._render_html(report)
            self.assertIn("&lt;script&gt;not markup&lt;/script&gt;", html)
            self.assertNotIn("<script>not markup</script>", html)
            self.assertNotIn('href="evidence/proof_a"', html)
            self.assertIn('href="evidence/proof_b"', html)
            self.assertNotIn("(evidence/proof_a)", v2_reports._render_fix_tasks(report))
            self.assertTrue(v2_reports.report_pdf(v2_reports._compat_run(report)).startswith(b"%PDF"))

    def test_intact_failure_export_is_actionable(self):
        services = SimpleNamespace(get_run=lambda _id: fixture(), verified_evidence_path=lambda _id, _ev: Path("unused"))
        with patch.object(v2_reports, "_run_services", return_value=services), patch.object(v2_reports, "_diagnostics", return_value=diagnostics()):
            report = v2_reports.report_snapshot("run_test")
            self.assertEqual(report["report_functional_status"], "FAIL")
            fix = v2_reports._render_fix_tasks(report)
            self.assertIn("(evidence/proof_a)", fix)
            self.assertNotIn("(evidence/proof_b)", fix)
            self.assertIn("5500", fix)
            self.assertIn("2125", fix)

    def test_historical_status_when_run_read_already_downgraded(self):
        current = fixture()
        current["functional_status"] = "PARTIAL"
        current["recorded_status"] = "FAIL"
        current["cases"][0]["status"] = "UNVERIFIED"
        current["cases"][0]["recorded_status"] = "FAIL"
        def resolve(_run, eid):
            if eid == "proof_a":
                raise HTTPException(409, "tampered")
            return Path("unused")
        services = SimpleNamespace(get_run=lambda _id: current, verified_evidence_path=resolve)
        with patch.object(v2_reports, "_run_services", return_value=services), patch.object(v2_reports, "_diagnostics", return_value=diagnostics()):
            report = v2_reports.report_snapshot("run_test")
        self.assertEqual(report["saved_functional_status"], "FAIL")
        self.assertEqual(report["report_functional_status"], "PARTIAL")
        self.assertEqual(report["case_qualifications"][0]["saved_status"], "FAIL")
        self.assertEqual(report["case_qualifications"][0]["report_status"], "UNVERIFIED")

    def test_missing_optional_components_never_call_model(self):
        with patch.dict("sys.modules", {"shipready.v2_source": None, "shipready.v2_analysis": None}):
            d = v2_reports._diagnostics(fixture())
        self.assertIsNone(d["source"])
        self.assertIsNone(d["impact"])
        self.assertEqual(d["analysis"], [])
        self.assertGreaterEqual(len(d["limitations"]), 3)

    def test_comparison_markdown_links_only_verified_evidence(self):
        comparison = {"baseline_run_id":"baseline","current_run_id":"current","status":"COMPLETE",
            "cases":[{"case_id":"x","title":"<script>compare</script>","classification":"REGRESSION",
            "reason":"SAME_RULE_WITH_VERIFIED_EVIDENCE","baseline_status":"PASS","current_status":"FAIL",
            "baseline":{"evidence_ids":["base-proof"]},"current":{"evidence_ids":["bad-proof"]}}]}
        def verify(_ident, eid):
            if eid=="bad-proof":
                raise HTTPException(409,"tampered")
            return Path("unused")
        services=SimpleNamespace(compare_runs=lambda _a,_b:comparison,verified_evidence_path=verify)
        with patch.object(v2_reports,"_run_services",return_value=services):
            body=v2_reports.v2_compare_markdown("current","baseline").body.decode()
        self.assertIn("REGRESSION",body)
        self.assertIn("../baseline/evidence/base-proof",body)
        self.assertNotIn("../current/evidence/bad-proof",body)
        self.assertNotIn("<script>compare</script>",body)
