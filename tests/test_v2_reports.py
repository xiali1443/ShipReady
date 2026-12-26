"""Integration-owner v2 additive contract and export tests (no browser or model)."""
from __future__ import annotations

import tempfile
import unittest
import json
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
                self.assertEqual(set(ready["components"]), {"v2_projects","v2_cases","v2_runs","v2_source","v2_analysis","v2_knowledge","v2_api_coverage","v2_reports"})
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

    def test_runtime_diagnostics_are_scope_checked_metadata_only_and_not_verdicts(self):
        original = fixture()
        scope = {k: original[k] for k in ("run_id", "project_id", "revision")}
        coverage = {**scope, "counts": {"approved_total": 2, "mapped_total": 1, "PASS": 0, "FAIL": 1,
            "NOT_TESTED": 1, "UNKNOWN": 0}, "rows": [{"requirement_id": "req_a", "requirement_version": 1,
            "reference": "req_a@1", "title": "独立需求", "status": "FAIL", "raw_source": "SECRET_SENTINEL",
            "mapped_cases": [{"case_id": "sum", "case_version": 1, "status": "FAIL", "observation_refs": [
                {"case_id": "sum", "assertion_id": "a1", "status": "FAIL", "evidence_ids": ["proof_a"],
                 "raw": "SECRET_SENTINEL"}]}]}], "limitations": []}
        trace = {**scope, "events": [{"event_id": "tr_a", "seq": 1, "kind": "request_start", "case_id": "sum",
            "path": "/qa", "method": "GET", "evidence_id": "trace-proof", "summary": "synthetic metadata",
            "headers": {"authorization": "SECRET_SENTINEL"}, "query": {"key": "SECRET_SENTINEL"},
            "response_fields": {"data": "SECRET_SENTINEL"}, "value": "SECRET_SENTINEL", "value_available": True}],
            "limitations": [], "evidence_ids": ["trace-proof"], "truncated": False}
        links = {**scope, "candidate_only": False, "source_binding": "verified", "links": [{"event_id": "tr_a",
            "source_ref_id": "ref_a", "path": "src/fixture.js", "symbol": "candidate", "start_line": 1,
            "end_line": 2, "basis": "static", "confidence": "candidate", "raw_stack": "SECRET_SENTINEL",
            "coverage_confirmed": True, "backend_execution": "yes"}], "unknowns": [],
            "runtime_relations": [{"relation_id": "order_1", "kind": "out_of_order_response", "request_seq": 1,
                "later_request_seq": 2, "later_response_seq": 3, "response_seq": 4,
                "coverage_confirmed": True, "backend_execution": "yes", "raw": "SECRET_SENTINEL"}]}
        agent = {**scope, "job_id": "agent_a", "case_id": "sum", "status": "complete", "provider": "sol_agent",
            "worker_model": "declared", "model_verified": False, "facts": [], "hypotheses": [], "suggestions": [],
            "claim_capability": "SECRET_SENTINEL", "input": "SECRET_SENTINEL", "limitations": [],
            "trace_status": "included", "trace_evidence_ids": ["trace-proof", "missing-trace"]}
        modules = {
            "shipready.v2_source": SimpleNamespace(analyze_run=lambda _id: {**scope, "source_refs": []},
                get_impact=lambda _id: {**scope, "unknowns": []}, get_trace_links=lambda _id: links),
            "shipready.v2_analysis": SimpleNamespace(list_analysis=lambda _id: []),
            "shipready.v2_knowledge": SimpleNamespace(get_coverage=lambda *_args: coverage),
            "shipready.v2_runs": SimpleNamespace(get_trace=lambda _id: trace),
            "shipready.v2_agent_analysis": SimpleNamespace(list_agent_analysis_readonly=lambda _id: [agent,
                {**agent, "project_id": "other", "job_id": "wrong_project"}]),
        }
        services = SimpleNamespace(get_run=lambda _id: original, verified_evidence_path=lambda *_args: Path("unused"))
        with patch.dict("sys.modules", modules), patch.object(v2_reports, "_run_services", return_value=services):
            report = v2_reports.report_snapshot("run_test")
        diag = report["diagnostics"]
        self.assertEqual(report["report_functional_status"], "FAIL")
        self.assertEqual(original["functional_status"], "FAIL")
        self.assertEqual(diag["coverage"]["counts"]["NOT_TESTED"], 1)
        self.assertEqual(diag["coverage"]["rows"][0]["mapped_cases"][0]["observation_refs"][0]["evidence_ids"], ["proof_a"])
        self.assertEqual(diag["runtime_trace"]["events"][0]["evidence_id"], "trace-proof")
        self.assertTrue(diag["runtime_trace"]["metadata_only"])
        self.assertTrue(diag["trace_links"]["candidate_only"])
        self.assertFalse(diag["trace_links"]["links"][0]["coverage_confirmed"])
        self.assertEqual(diag["trace_links"]["runtime_relations"][0]["response_seq"], 4)
        self.assertEqual(diag["trace_links"]["runtime_relations"][0]["backend_execution"], "unknown")
        self.assertEqual([job["job_id"] for job in diag["agent_analysis"]], ["agent_a"])
        self.assertFalse(diag["agent_analysis"][0]["model_verified"])
        self.assertEqual(diag["agent_analysis"][0]["verified_trace_evidence_ids"], ["trace-proof"])
        self.assertEqual(diag["agent_analysis"][0]["trace_evidence_status"], "unverified")
        self.assertNotIn("SECRET_SENTINEL", json.dumps(diag, ensure_ascii=False))
        self.assertIn("运行态 Trace", v2_reports._render_html(report))
        self.assertIn("已批准需求", v2_reports._render_fix_tasks(report))
        self.assertIn("独立 SOL Agent", v2_reports._render_fix_tasks(report))
        with self.assertRaises(ValueError):
            v2_reports._trace_summary({**trace, "revision": "wrong"}, original)
        with self.assertRaises(ValueError):
            v2_reports._coverage_summary({**coverage, "run_id": "wrong"}, original)
        with self.assertRaises(ValueError):
            v2_reports._trace_link_summary({**links, "project_id": "wrong"}, original)

    def test_backend_self_report_and_api_http_coverage_are_not_functional_verdicts(self):
        original = fixture()
        scope = {k: original[k] for k in ("run_id", "project_id", "revision")}
        trace = {**scope, "trace_available": True, "evidence_ids": ["trace-proof"], "backend_trace_enabled_case_ids": ["sum"],
            "backend_trace_received_case_ids": ["sum"], "events": [
                {"kind": "upstream_response", "event_id": "client-response", "case_id": "sum", "seq": 1,
                 "path": "/qa", "status": 200, "evidence_id": "trace-proof"},
                {"kind": "backend_trace_received", "basis": "service_reported", "event_id": "backend-received",
                 "seq": 2, "request_id": "rq_fixture", "case_id": "sum", "status": "RECEIVED", "span_count": 1,
                 "service_truncated": False, "evidence_id": "trace-proof", "raw_header": "SECRET_SENTINEL"},
                {"kind": "backend_span", "basis": "service_reported", "event_id": "backend-span", "seq": 3,
                 "request_id": "rq_fixture", "case_id": "sum", "span_id": "s1", "parent_id": None,
                 "name": "handler.list", "span_kind": "handler", "start_offset_ms": 0, "end_offset_ms": 4,
                 "status": "ok", "independently_verified_execution": True, "coverage_confirmed": True,
                 "backend_execution": "executed", "raw_body": "SECRET_SENTINEL", "evidence_id": "trace-proof"},
                {"kind": "backend_trace_missing", "basis": "client_observed", "event_id": "client-missing",
                 "seq": 4, "request_id": "rq_absent", "status": "MISSING", "reason": "header_absent"},
                {"kind": "backend_span", "basis": "forged", "event_id": "not-a-valid-span",
                 "raw": "SECRET_SENTINEL"}], "limitations": []}
        coverage = {**scope, "trace_available": True, "trace_truncated": False, "counts": {"approved_total": 2,
            "OBSERVED_HTTP_SUCCESS": 1, "NOT_TESTED": 1, "PASS": 999}, "rows": [
            {"inventory_id": "inv", "version": 1, "endpoint_id": "endpoint_a", "method": "GET",
             "path_template": "/qa", "status": "OBSERVED_HTTP_SUCCESS", "requests": [{"request_id": "rq_fixture",
                 "case_id": "sum", "http_status": 200, "completed": True, "forwarded": True,
                 "path": "/qa?token=SECRET_SENTINEL", "raw_response": "SECRET_SENTINEL",
                 "trace_refs": [{"event_id": "client-response", "evidence_id": "trace-proof", "kind": "upstream_response", "seq": 1}]}]},
            {"inventory_id": "inv", "version": 1, "endpoint_id": "wrong-status", "status": "PASS", "requests": []}],
             "limitations": []}
        links = {**scope,"links":[],"runtime_relations":[{"relation_id":"rel-span","kind":"service_reported_span",
            "basis":"service_reported","event_id":"backend-span","request_event_id":"client-request",
            "response_event_id":"client-response","span_id":"s1","parent_id":None,"name":"handler.list",
            "source_ref_id":"forged-reference","coverage_confirmed":True,"backend_execution":"executed",
            "raw_stack":"SECRET_SENTINEL"}], "backend_observation":{"authorized":True,"linked_span_count":1,
            "coverage_confirmed":True,"raw":"SECRET_SENTINEL"}}
        modules = {"shipready.v2_source": SimpleNamespace(analyze_run=lambda _id: {**scope,"source_refs": []},
                       get_impact=lambda _id: {**scope,"unknowns": []}, get_trace_links=lambda _id: links),
                   "shipready.v2_analysis": SimpleNamespace(list_analysis=lambda _id: []),
                   "shipready.v2_agent_analysis": SimpleNamespace(list_agent_analysis_readonly=lambda _id: []),
                   "shipready.v2_knowledge": SimpleNamespace(get_coverage=lambda *_a: {**scope,"rows":[],"counts":{}}),
                   "shipready.v2_runs": SimpleNamespace(get_trace=lambda _id: trace),
                   "shipready.v2_api_coverage": SimpleNamespace(get_api_coverage=lambda *_a: coverage)}
        services = SimpleNamespace(get_run=lambda _id: original, verified_evidence_path=lambda *_a: Path("unused"))
        with patch.dict("sys.modules", modules), patch.object(v2_reports, "_run_services", return_value=services):
            report = v2_reports.report_snapshot("run_test")
        d = report["diagnostics"]
        self.assertEqual([x["event_id"] for x in d["runtime_trace"]["events"]], ["client-response"])
        self.assertEqual([x["event_id"] for x in d["backend_trace"]["events"]], ["backend-received", "backend-span", "client-missing"])
        self.assertEqual(d["backend_trace"]["withheld_event_count"], 1)
        self.assertFalse(d["backend_trace"]["independently_verified_execution"])
        span = d["backend_trace"]["events"][1]
        self.assertEqual(span["basis"], "service_reported")
        self.assertFalse(span["coverage_confirmed"])
        self.assertEqual(span["backend_execution"], "unknown")
        self.assertEqual(d["backend_trace"]["events"][2]["basis"], "client_observed")
        linked = d["trace_links"]["runtime_relations"][0]
        self.assertEqual(linked["span_id"], "s1")
        self.assertEqual(linked["backend_execution"], "service_reported_not_independently_verified")
        self.assertFalse(linked["coverage_confirmed"])
        self.assertIsNone(linked["source_ref_id"])
        self.assertFalse(d["trace_links"]["backend_observation"]["coverage_confirmed"])
        self.assertEqual(d["api_coverage"]["rows"][0]["status"], "OBSERVED_HTTP_SUCCESS")
        self.assertEqual(d["api_coverage"]["rows"][0]["requests"][0]["path"], "[path-withheld]")
        self.assertEqual(d["api_coverage"]["rows"][1]["status"], "UNKNOWN")
        self.assertNotIn("PASS", d["api_coverage"]["counts"])
        self.assertFalse(d["api_coverage"]["business_verdict_inferred"])
        self.assertNotIn("SECRET_SENTINEL", json.dumps(d, ensure_ascii=False))
        self.assertEqual(report["report_functional_status"], "FAIL")
        self.assertIn("服务自报 Span", v2_reports._render_html(report))
        self.assertIn("HTTP 观察，不是业务 PASS", v2_reports._render_fix_tasks(report))
        with self.assertRaises(ValueError):
            v2_reports._backend_trace_summary({**trace,"project_id":"wrong"}, original)
        with self.assertRaises(ValueError):
            v2_reports._api_coverage_summary({**coverage,"revision":"wrong"}, original)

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
