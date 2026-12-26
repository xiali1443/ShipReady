"""Independent deterministic advisory safety checks; no actual model calls."""
from __future__ import annotations

import base64
import copy
import json
import os
import tempfile
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

from shipready import local_analysis as la, v2_analysis as api
from shipready.model_gateway import GatewayError

# The approved model adapter is reached only with a MockTransport; invalid
# loopback port also prevents an accidental real Ollama invocation.
ENV = {"SHIPREADY_LIVE_ENABLED": "1", "SHIPREADY_API_BASE_URL": "http://127.0.0.1:1/v1",
       "SHIPREADY_MODEL_ALLOW_LOOPBACK_HTTP": "1", "SHIPREADY_MODEL": la.MODEL,
       "SHIPREADY_API_KEY": "synthetic-test-key", "SHIPREADY_MODEL_MAX_TOKENS": "896",
       "SHIPREADY_MODEL_TIMEOUT_S": "2", "SHIPREADY_MODEL_TOKEN_FIELD": "max_tokens"}

def observed(a, expected, actual, evidence, step=None):
    return {"assertion_id": a, "step_id": step or "s1", "kind": "money_cents",
            "expected": expected, "actual": actual, "difference": actual-expected,
            "status": "FAIL", "evidence_ids": evidence}


class DeterministicSafety(unittest.TestCase):
    def test_numeric_witness_deduplicates_combinations_per_observation(self):
        rule = {"independent_numeric_inputs": [{"units": 2, "rate": 100}, {"units": 3, "rate": 200}]}
        a = observed("a1", 800, 300, ["e1"])
        b = observed("a2", 800, 300, ["e2"], step="s2")
        witnesses = api._numeric_witnesses([rule, copy.deepcopy(rule)], [a, copy.deepcopy(a), b])
        self.assertEqual(len(witnesses), 2)
        self.assertEqual([row["evidence_ids"] for row in witnesses], [["e1"], ["e2"]])
        self.assertTrue(all(not row.get("ambiguous", False) for row in witnesses), witnesses)
        self.assertEqual({row["expected_expression"] for row in witnesses}, {"sum(rate * units)"})
        c = observed("a3", 2300, 500, ["e3"])
        alternate = {"independent_numeric_inputs": [{"factor": 4, "alternate": 4, "rate": 200},
                                                {"factor": 5, "alternate": 5, "rate": 300}]}
        mixed = api._numeric_witnesses([rule, alternate, copy.deepcopy(alternate)], [a, c])
        self.assertEqual(len(mixed), 2)
        self.assertFalse(mixed[0].get("ambiguous", False))
        self.assertTrue(mixed[1]["ambiguous"])
        self.assertEqual(mixed[1]["evidence_ids"], ["e3"])

    def test_facts_are_only_program_observations_but_original_model_validation_stays_strict(self):
        data = {"observations": [observed("a1", 5500, 2125, ["e1", "invalid", "e1"]),
                                observed("a2", 125, 100, ["e2"]),
                                observed("ignored", 1, 2, ["not_verified"]),
                                {**observed("passed", 3, 3, ["e1"]), "status": "PASS"}],
                "evidence": [{"id": "e1", "kind": "screenshot"}, {"id": "e2", "kind": "observation"}],
                "candidates": [{"ref_id": "s1", "snippet": "return total"}]}
        wrong_fact = {"facts": [{"text": "模型错误声称页面通过", "evidence_ids": ["e1"]}],
                      "hypotheses": [{"cause": "候选金额需要检查", "evidence_ids": ["e1"],
                                      "source_ref_ids": ["s1"], "verify": "用相同用例复测"}],
                      "limitations": []}
        validated = la.validate_output("T3", data, la.canonical(wrong_fact))
        result = api._postvalidate("T3", data, validated, "project")
        self.assertEqual(result["hypotheses"], wrong_fact["hypotheses"])
        self.assertEqual(len(result["facts"]), 2)
        self.assertEqual(result["facts"][0]["evidence_ids"], ["e1"])
        self.assertEqual(result["facts"][1]["evidence_ids"], ["e2"])
        self.assertIn("5500", result["facts"][0]["text"])
        self.assertIn("2125", result["facts"][0]["text"])
        self.assertIn("-3375", result["facts"][0]["text"])
        self.assertNotIn("模型错误声称", json.dumps(result["facts"], ensure_ascii=False))
        forged = copy.deepcopy(wrong_fact)
        forged["facts"][0]["evidence_ids"] = ["invalid"]
        with self.assertRaises(GatewayError):
            la.validate_output("T3", data, la.canonical(forged))

    def test_program_signed_numeric_difference_is_exact_and_never_coerces_values(self):
        # row_count has no stored difference in the real runner. Test that
        # program facts derive it and disregard stale/forged difference fields.
        cases = [
            ("row_count", 68, 48, "-20（条）"),
            ("row_count", 48, 68, "20（条）"),
            ("row_count", 68, 68, "0（条）"),
            ("money_cents", 5500, 2125, "-3375（分）"),
            ("api_field", 0.1, 0.3, "0.2（与原值同单位）"),
            ("api_field", -1e308, 1e308, "2E+308（与原值同单位）"),
            ("api_field", 1e-300, 2e-300, "1E-300（与原值同单位）"),
        ]
        for kind, expected, actual, delta in cases:
            with self.subTest(kind=kind, expected=expected, actual=actual):
                obs = {"assertion_id":"a1", "kind":kind, "status":"FAIL",
                       "expected":expected, "actual":actual, "evidence_ids":["e1"]}
                payload = {"observations":[obs], "evidence":[{"id":"e1"}]}
                result = api._program_facts(payload)[0]["text"]
                self.assertIn("差额（实际-预期）="+delta, result)
                obs["difference"] = "stale-or-forged"
                self.assertEqual(api._program_facts(payload)[0]["text"], result)
        for expected, actual in [(True, False), (False, 0), ("68", "48"), (68, "48"),
                                 (None, 1), ([1], [2]), (float("nan"), 1),
                                 (1, float("inf")), (float("-inf"), 0)]:
            with self.subTest(expected=expected, actual=actual):
                obs = {"assertion_id":"a1", "kind":"api_field", "status":"FAIL",
                       "expected":expected, "actual":actual, "difference":123,
                       "evidence_ids":["e1"]}
                data = {"observations":[obs], "evidence":[{"id":"e1"}]}
                self.assertNotIn("差额", api._program_facts(data)[0]["text"])

    def prepare_impact(self, impact, fits=lambda task, data: True):
        req = api.AnalysisRequest(project_id="p", revision="r", run_id="run", task="T5")
        case_rows = [{"case_id":"c", "case_version":1, "rule_digest":"rule", "title":"合成用例"}]
        with patch.object(api, "_project", return_value={"content_digest":"digest"}), \
             patch("shipready.v2_runs.get_run", return_value={"project_id":"p","revision":"r"}), \
             patch("shipready.v2_source.get_impact", return_value=impact), \
             patch.object(api, "_case_rows", return_value=case_rows), \
             patch.object(la, "fits", side_effect=fits), \
             patch.object(la.LocalSettings, "configured", side_effect=GatewayError("fixture")):
            data, _, _, digest, _, _, policy = api._prepare(req)
        return data, policy, digest

    @staticmethod
    def impact():
        return {"source_binding":"verified", "expand_regression":False, "unknowns":[],
                "recommended_case_versions":{"c":1},
                "edges":[{"edge_id":"path", "relation":"call", "basis":"static",
                          "from_symbol":"a","to_symbol":"b"}],
                "affected_features":[{"feature_id":"feature1","name":"合成","path_ids":["path"],
                                      "case_ids":["c"],"relationship":"direct","basis":"static"}]}

    def assert_forced_expand(self, impact, fits=lambda task,data: True):
        data, policy, _ = self.prepare_impact(impact, fits)
        wire, _ = la.compact_payload("T5", data)
        self.assertEqual(set(wire), {"source_binding","features","verified_paths","cases","unknowns"})
        advice = api._postvalidate("T5", data, {"impacts":[], "expand_regression":False,
                                                "limitations":[]}, "p", policy)
        self.assertTrue(advice["expand_regression"], policy)
        self.assertEqual(advice["impacts"], [])  # no invented program/model relations
        return data, policy

    def test_t5_preserves_engine_expand_even_without_unknown_strings(self):
        impact = self.impact(); impact["expand_regression"] = True
        data, policy = self.assert_forced_expand(impact)
        self.assertEqual(data["unknowns"], [])
        self.assertTrue(policy["original_expand"])

    def test_t5_unknown_and_truncation_survive_budget_clipping(self):
        impact = self.impact(); impact["unknowns"] = ["动态调用未核实"]
        data, policy = self.assert_forced_expand(impact, lambda task,data: not data["unknowns"])
        self.assertEqual(data["unknowns"], [])
        self.assertTrue(policy["original_unknowns"])
        explicit = self.impact(); explicit["relations_truncated"] = True
        self.assertTrue(self.assert_forced_expand(explicit)[1]["relations_truncated"])
        preclip = self.impact()
        preclip["affected_features"] = [{**preclip["affected_features"][0], "feature_id":f"f{i}"} for i in range(9)]
        self.assertTrue(self.assert_forced_expand(preclip)[1]["relations_truncated"])
        budget = self.impact()
        budget["affected_features"].append({**budget["affected_features"][0],"feature_id":"feature2"})
        d,p = self.assert_forced_expand(budget, lambda task,data: len(data["features"])<=1)
        self.assertEqual(len(d["features"]),1)
        self.assertTrue(p["relations_truncated"])

    def test_t5_model_expand_stays_true_and_complete_clean_remains_false(self):
        data, policy, _ = self.prepare_impact(self.impact())
        self.assertFalse(policy["original_expand"] or policy["original_unknowns"] or policy["relations_truncated"])
        for choice in (True,False):
            out=api._postvalidate("T5",data,{"impacts":[],"expand_regression":choice,"limitations":[]},"p",policy)
            self.assertEqual(out["expand_regression"], choice)


@unittest.skipUnless(os.environ.get("SHIPREADY_D_REAL_BROWSER")=="1", "Explicit isolated real Chromium only")
class RealAdvisorySafety(unittest.TestCase):
    @staticmethod
    def request(c, method, path, body=None, status=200):
        r=c.request(method,"/api/v2"+path,**({"json":body} if body is not None else {}))
        if r.status_code != status:
            raise AssertionError((path,r.status_code,r.text[:900]))
        return r.json()

    def wait(self,c,path,key,transient):
        for _ in range(600):
            r=self.request(c,"GET",path)
            if r[key] not in transient:return r
            time.sleep(.05)
        self.fail("Unsettled "+path)

    def new_case(self,c,p,expected,target,step,oracle):
        d={"project_id":p["project_id"],"title":"独立合成金额","requirement_refs":["D-QA"],
           "steps":[step],"assertions":[{"kind":"money_cents","target":{"test_id":target},"expected":expected}],
           "oracle_source":oracle}
        case=self.request(c,"POST","/cases",d,201)
        self.request(c,"POST",f"/cases/{case['case_id']}/approve",{})
        return case["case_id"]

    def failed_run(self,c,p,cid):
        r=self.request(c,"POST","/runs",{"project_id":p["project_id"],"revision":p["revision"],"case_ids":[cid]},202)
        record=self.wait(c,"/runs/"+r["run_id"],"functional_status",{"QUEUED","RUNNING"})
        self.assertEqual(record["functional_status"],"FAIL",record)
        return record

    def test_real_static_failure_overrides_wrong_model_fact_without_changing_hypothesis(self):
        from shipready.api import create_app
        from qa.upgrade.scenarios import files
        real=la.request_local
        received=[]
        def handler(req):
            data=json.loads(json.loads(req.content)["messages"][-1]["content"])
            received.append(data)
            self.assertNotIn("safety_policy",data)
            self.assertNotIn("program_facts",data)
            proof=data["observations"][0]["evidence_ids"][0]
            candidate=next(x for x in data["candidates"] if x["symbol"]=="calculateTotal")
            response={"facts":[{"text":"模型故意误称页面没有差额","evidence_ids":[proof]}],
                      "hypotheses":[{"cause":"可能漏乘数量","evidence_ids":[proof],"source_ref_ids":[candidate["ref_id"]],
                                      "verify":"对独立预期进行复测"}],"limitations":[]}
            return httpx.Response(200,json={"choices":[{"message":{"content":json.dumps(response,ensure_ascii=False)},
                                                        "finish_reason":"stop"}]})
        async def transport(settings,task,data,**kwargs):
            return await real(settings,task,data,transport=httpx.MockTransport(handler),**kwargs)
        with tempfile.TemporaryDirectory(prefix="shipready-D-verified-") as temp, \
             patch.dict(os.environ,{**ENV,"SHIPREADY_DATA_DIR":temp,"SHIPREADY_REQUIRE_BROWSER":"1"}), \
             TestClient(create_app(data_dir=Path(temp))) as c, \
             patch.object(la,"request_local",side_effect=transport):
            rows=[{"path":path,"content_base64":base64.b64encode(body).decode()} for path,body in files("B").items()]
            p=self.request(c,"POST","/projects/import",{"name":"D verified synthetic","mode":"static","entry":"index.html","files":rows},201)
            cid=self.new_case(c,p,5500,"dashboard-total",{"action":"open"},"独立预期 5500 分。")
            run=self.failed_run(c,p,cid)
            obs=next(o for o in run["observations"] if o.get("kind")=="money_cents" and o["status"]=="FAIL")
            self.assertEqual(obs["actual"],2125)
            self.request(c,"PUT",f"/projects/{p['project_id']}/analysis-authorization",{"authorized":True})
            body={"project_id":p["project_id"],"revision":p["revision"],"run_id":run["run_id"],"case_id":cid,"task":"T3"}
            preview=self.request(c,"POST","/analysis/preview",body)
            self.assertEqual(preview["status"],"ready",preview)
            job=self.request(c,"POST","/analysis",{**body,"preview_digest":preview["preview_digest"]},202)
            done=self.wait(c,"/analysis/"+job["job_id"],"status",{"queued","running"})
            self.assertEqual(done["status"],"complete",done)
            self.assertEqual(done["calls"],1)
            self.assertEqual(len(received),1)
            self.assertEqual(done["hypotheses"][0]["cause"],"可能漏乘数量")
            self.assertTrue(set(done["facts"][0]["evidence_ids"])<=set(obs["evidence_ids"]))
            self.assertIn("5500",done["facts"][0]["text"]); self.assertIn("2125",done["facts"][0]["text"])
            if "difference" in obs:self.assertIn(str(obs["difference"]),done["facts"][0]["text"])
            self.assertNotIn("模型故意误称",json.dumps(done["facts"],ensure_ascii=False))
            self.assertEqual(self.request(c,"GET","/runs/"+run["run_id"])["functional_status"],"FAIL")

    def test_real_unverified_combined_has_program_facts_and_no_patch_or_model_call(self):
        from shipready.api import create_app
        class Page(BaseHTTPRequestHandler):
            def do_GET(inner):
                body=b'<!doctype html><main data-testid="amount">$9.99</main>'
                inner.send_response(200);inner.send_header("Content-Type","text/html; charset=utf-8")
                inner.send_header("Content-Length",str(len(body)));inner.end_headers();inner.wfile.write(body)
            def log_message(inner,*unused):pass
        server=ThreadingHTTPServer(("127.0.0.1",0),Page)
        worker=Thread(target=server.serve_forever,daemon=True);worker.start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        # Model disabled proves program-only analysis does not rely on config.
        env={**ENV,"SHIPREADY_LIVE_ENABLED":"0"}
        model_used=AsyncMock(side_effect=AssertionError("No model allowed for unverified binding"))
        with tempfile.TemporaryDirectory(prefix="shipready-D-unverified-") as temp, \
             patch.dict(os.environ,{**env,"SHIPREADY_DATA_DIR":temp,"SHIPREADY_REQUIRE_BROWSER":"1"}), \
             TestClient(create_app(data_dir=Path(temp))) as c, \
             patch.object(la,"request_local",model_used):
            source={"path":"src/math.js","content":"export function total(rows){return rows.reduce((s,r)=>s+r.p,0) }"}
            service={"base_url":f"http://127.0.0.1:{server.server_port}","path_prefix":"/qa/","allowed_methods":["GET"],"authorized":True}
            p=self.request(c,"POST","/projects/import",{"name":"D unverified service","mode":"combined","files":[source],"service":service},201)
            self.assertEqual(p["source_binding"],"unverified")
            cid=self.new_case(c,p,700,"amount",{"action":"open","path":"/qa/page"},"独立规则 700 分。")
            run=self.failed_run(c,p,cid)
            obs=next(o for o in run["observations"] if o.get("kind")=="money_cents" and o["status"]=="FAIL")
            self.assertEqual(obs["actual"],999)
            self.request(c,"PUT",f"/projects/{p['project_id']}/analysis-authorization",{"authorized":True})
            body={"project_id":p["project_id"],"revision":p["revision"],"run_id":run["run_id"],"case_id":cid}
            preview=self.request(c,"POST","/analysis/preview",{**body,"task":"T3"})
            self.assertEqual(preview["status"],"ready",preview)
            self.assertEqual(preview["model_input"],{})
            self.assertEqual(preview["input_bytes"],0)
            self.assertEqual(preview["input"]["source_binding"],"unverified")
            t3=self.request(c,"POST","/analysis",{**body,"task":"T3","preview_digest":preview["preview_digest"]},202)
            self.assertEqual(t3["status"],"complete",t3)
            self.assertEqual(t3["calls"],0);self.assertEqual(t3["hypotheses"],[]);self.assertEqual(t3["source_ref_ids"],[])
            self.assertIn("700",t3["facts"][0]["text"]);self.assertIn("999",t3["facts"][0]["text"])
            self.assertIn("未核验"," ".join(t3["limitations"]))
            self.assertTrue(set(t3["evidence_ids"])<=set(obs["evidence_ids"]))
            # Even with a valid configured model, unverified binding is a
            # program-only T3 and a blocked T4, not a model request.
            with patch.dict(os.environ, ENV):
                enabled=self.request(c,"POST","/analysis/preview",{**body,"task":"T3"})
                self.assertEqual(enabled["status"],"ready")
                self.assertEqual(enabled["model_input"],{})
                again=self.request(c,"POST","/analysis",{**body,"task":"T3","preview_digest":enabled["preview_digest"]},202)
                self.assertEqual(again["status"],"complete")
                self.assertEqual(again["calls"],0)
                self.assertEqual(again["facts"],t3["facts"])
                t4_preview=self.request(c,"POST","/analysis/preview",{**body,"task":"T4","related_job_id":t3["job_id"]})
                self.assertEqual(t4_preview["status"],"blocked")
                self.assertEqual(t4_preview["model_input"],{})
                t4=self.request(c,"POST","/analysis",{**body,"task":"T4","related_job_id":t3["job_id"],
                                                    "preview_digest":t4_preview["preview_digest"]},202)
                self.assertEqual(t4["status"],"blocked")
                self.assertEqual(t4["calls"],0);self.assertEqual(t4["suggestions"],[])
                self.assertIn("未核验"," ".join(t4["limitations"]))
            model_used.assert_not_called()
            self.assertEqual(self.request(c,"GET","/runs/"+run["run_id"])["functional_status"],"FAIL")
            source_result=self.request(c,"GET","/runs/"+run["run_id"]+"/source")
            self.assertEqual(source_result["source_binding"],"unverified")
