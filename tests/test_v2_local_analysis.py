"""Synthetic-only local advisory checks (no real Qwen invocation)."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from shipready import local_analysis as la, v2_analysis as api
from shipready.model_gateway import GatewayError, GatewaySettings

ENV = {"SHIPREADY_LIVE_ENABLED": "1", "SHIPREADY_API_BASE_URL": "http://127.0.0.1:11434/v1",
       "SHIPREADY_MODEL_ALLOW_LOOPBACK_HTTP": "1", "SHIPREADY_MODEL": la.MODEL,
       "SHIPREADY_API_KEY": "synthetic-local-credential", "SHIPREADY_MODEL_MAX_TOKENS": "512",
       "SHIPREADY_MODEL_TIMEOUT_S": "2", "SHIPREADY_MODEL_TOKEN_FIELD": "max_tokens"}
DATA = {"case_id": "case_1", "observations": [{"expected": 5500,"actual": 2125,"status":"FAIL","evidence_ids":["e1"]}],
        "evidence": [{"id":"e1","kind":"screenshot"}], "candidates": [{"ref_id":"s1", "snippet":"return qty * price"}]}
RESULT = {"facts":[{"text":"费用少计","evidence_ids":["e1"]}],
          "hypotheses":[{"cause":"可能遗漏数量","evidence_ids":["e1"],"source_ref_ids":["s1"],"verify":"核查数量运算"}],
          "limitations":[]}


class ModelValidation(unittest.IsolatedAsyncioTestCase):
    async def test_synthetic_http_strict_json(self):
        seen = []
        def handler(request):
            seen.append(request)
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], la.MODEL)
            self.assertFalse(payload["stream"])
            self.assertEqual(payload["response_format"]["type"], "json_schema")
            self.assertTrue(payload["response_format"]["json_schema"]["strict"])
            self.assertEqual(payload["reasoning_effort"], "none")
            compact, aliases = la.compact_payload("T3", DATA)
            self.assertEqual(json.loads(payload["messages"][1]["content"]), compact)
            self.assertEqual(aliases["evidence"]["E1"], "e1")
            self.assertEqual(aliases["sources"]["S1"], "s1")
            response = {"facts":[{"text":"费用少计","evidence_ids":["E1"]}],
                        "hypotheses":[{"cause":"可能遗漏数量","evidence_ids":["E1"],"source_ref_ids":["S1"],"verify":"核查数量运算"}],
                        "limitations":[]}
            return httpx.Response(200, json={"choices":[{"message":{"content":json.dumps(response)},"finish_reason":"stop"}],
                                            "usage":{"prompt_tokens":120,"completion_tokens":80}})
        with patch.dict(os.environ, ENV):
            result = await la.request_local(la.LocalSettings.configured(), "T3", DATA,
                                            transport=httpx.MockTransport(handler))
        self.assertEqual(result.output, RESULT)
        self.assertEqual(result.input_tokens, 120)
        self.assertEqual(len(seen), 1)

    async def test_reject_redirect_timeout_and_remote(self):
        with patch.dict(os.environ, ENV):
            settings = la.LocalSettings.configured()
            calls = []
            def redirect(request):
                calls.append(request)
                return httpx.Response(302, headers={"Location":"https://invalid.example/"})
            with self.assertRaises(GatewayError):
                await la.request_local(settings,"T3",DATA,transport=httpx.MockTransport(redirect))
            self.assertEqual(len(calls),1)
            def timed_out(_):
                raise httpx.ReadTimeout("synthetic")
            with self.assertRaises(GatewayError):
                await la.request_local(settings,"T3",DATA,transport=httpx.MockTransport(timed_out))
        with patch.dict(os.environ, {**ENV,"SHIPREADY_API_BASE_URL":"https://invalid.example/v1"}):
            with self.assertRaises(GatewayError):
                la.LocalSettings.configured()

    def test_bad_json_forged_refs_extra_fields(self):
        for value in ["not json", json.dumps({**RESULT,"functional_status":"PASS"}),
                      json.dumps({**RESULT,"facts":[{"text":"伪造","evidence_ids":["outside"]}]}),
                      '{"facts":[],"facts":[],"hypotheses":[],"limitations":[]}']:
            with self.assertRaises(GatewayError):
                la.validate_output("T3", DATA, value)

    def test_patch_must_match_unique_exact_snippet(self):
        data={"evidence":[{"id":"e1"}],"source_refs":[{"ref_id":"s1","snippet":"return qty * price"}],
              "related_cases":[{"case_id":"case_1"}]}
        suggestion={"source_ref_id":"s1","evidence_ids":["e1"],"change":"检查乘法",
                    "before":"return qty * price","after":"return qty * price + fee",
                    "side_effects":[],"retest_case_ids":["case_1"]}
        self.assertIn("suggestions",la.validate_output("T4",data,json.dumps({"suggestions":[suggestion],"limitations":[]})))
        suggestion["after"]=suggestion["before"]
        with self.assertRaises(GatewayError):
            la.validate_output("T4",data,json.dumps({"suggestions":[suggestion],"limitations":[]}))
        suggestion["after"]=" \n" + suggestion["before"] + "\t "
        with self.assertRaises(GatewayError):
            la.validate_output("T4",data,json.dumps({"suggestions":[suggestion],"limitations":[]}))
        suggestion["before"]="not actual source"
        with self.assertRaises(GatewayError):
            la.validate_output("T4",data,json.dumps({"suggestions":[suggestion],"limitations":[]}))

    def test_independent_numeric_witnesses_are_data_driven(self):
        oracle = {"oracle_source":{"kind":"independent_inputs","source":"approved",
                  "inputs":[{"factor":4,"rate":200,"email":"omit@example.test","token":123},
                            {"factor":7,"rate":300,"token":456}]}}
        rules = api._confirmed_rule(oracle)
        rows = rules[0]["independent_numeric_inputs"]
        self.assertEqual(rows,[{"factor":4,"rate":200},{"factor":7,"rate":300}])
        evidence=[{"expected":2900,"actual":500,"evidence_ids":["e1"]}]
        witnesses=api._numeric_witnesses(rules,evidence)
        self.assertEqual(witnesses[0]["observed_expression"],"sum(rate)")
        self.assertEqual(witnesses[0]["expected_expression"],"sum(factor * rate)")
        self.assertEqual(api._numeric_witnesses(rules,[{"expected":2800,"actual":500,"evidence_ids":["e1"]}]),[])
        data={"observations":evidence,"evidence":[{"id":"e1"}],"candidates":[],"numeric_witnesses":witnesses}
        ambiguous=api._numeric_witnesses([{"independent_numeric_inputs":[{"factor":4,"alt":4,"rate":200},
                                                                     {"factor":7,"alt":7,"rate":300}]}],evidence)
        self.assertEqual(len(ambiguous),2)
        self.assertTrue(all(w["ambiguous"] for w in ambiguous))
        compact, _=la.compact_payload("T3",data)
        self.assertEqual(compact["numeric_witnesses"][0]["evidence_ids"],["E1"])

    def test_redaction_and_budget(self):
        with patch.dict(os.environ,ENV):
            self.assertNotIn("synthetic-local-credential",la.redacted("token=synthetic-local-credential"))
        self.assertIsNone(la.safe_snippet(".env","some text"))
        self.assertIsNone(la.safe_snippet("src.js","const password = 12345"))
        self.assertFalse(la.fits("T1",{"passages":[{"id":"p","text":"字"*5000}]}))


class AdvisoryLifecycle(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env=patch.dict(os.environ,{**ENV,"SHIPREADY_DATA_DIR":self.temp.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.projects=patch.object(api,"_project",side_effect=lambda p,r=None:{"project_id":p,"revision":r or "rev1","content_digest":"same"})
        self.projects.start()
        self.addCleanup(self.projects.stop)
        app=FastAPI()
        app.include_router(api.router,prefix="/api/v2")
        self.client=TestClient(app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__,None,None,None)
        self.req={"project_id":"p1","revision":"rev1","task":"T1","requirements":"合计按数量计算。"}
        self.auth="/api/v2/projects/p1/analysis-authorization"

    def wait_job(self, job_id):
        for _ in range(150):
            value=self.client.get("/api/v2/analysis/"+job_id).json()
            if value["status"] not in ("queued","running"):
                return value
            time.sleep(0.02)
        self.fail("Analysis did not reach terminal status")

    def test_unauthorized_zero_call_preview_and_cache_isolation(self):
        async def mocked(settings,task,data,**kw):
            out=la.validate_output(task,data,json.dumps({"rules":[{"passage_ids":["P1"],"condition":"","action":"保存",
                                   "expected":"合计按数量计算"}],"conflicts":[],"limitations":[]}))
            return la.Response(out,10,20,1,1)
        with patch.object(la,"request_local",side_effect=mocked) as call:
            self.assertFalse(self.client.get(self.auth).json()["authorized"])
            pv=self.client.post("/api/v2/analysis/preview",json=self.req).json()
            self.assertEqual(pv["status"],"authorization_required")
            self.assertEqual(self.client.post("/api/v2/analysis",json=self.req).status_code,403)
            call.assert_not_called()
            self.assertEqual(self.client.put(self.auth,json={"authorized":True}).status_code,200)
            created=self.client.post("/api/v2/analysis",json={**self.req,"preview_digest":pv["preview_digest"]})
            self.assertEqual(created.status_code,202)
            complete=self.wait_job(created.json()["job_id"])
            self.assertEqual(complete["status"],"complete",complete)
            self.assertIn("rule_id",complete["rules"][0])
            cached=self.client.post("/api/v2/analysis",json=self.req).json()
            self.assertTrue(cached["cached"])
            self.assertEqual(cached["calls"],0)
            self.client.put("/api/v2/projects/p2/analysis-authorization",json={"authorized":True})
            other=self.client.post("/api/v2/analysis",json={**self.req,"project_id":"p2"}).json()
            self.assertEqual(self.wait_job(other["job_id"])["status"],"complete")
            self.assertEqual(call.await_count,2)
            self.client.put(self.auth,json={"authorized":False})
            self.assertEqual(self.client.post("/api/v2/analysis",json=self.req).status_code,403)
            self.assertEqual(call.await_count,2)

    def test_bad_model_and_cancel_stay_separate(self):
        self.client.put(self.auth,json={"authorized":True})
        with patch.object(la,"request_local",side_effect=GatewayError("模型返回无效 JSON")):
            job=self.client.post("/api/v2/analysis",json=self.req).json()
            ended=self.wait_job(job["job_id"])
            self.assertEqual(ended["status"],"blocked")
            self.assertNotIn("functional_status",ended)
        async def slow(*args,**kwargs):
            await asyncio.sleep(30)
        with patch.object(la,"request_local",side_effect=slow):
            created=self.client.post("/api/v2/analysis",json=self.req).json()
            self.client.put(self.auth,json={"authorized":False})
            self.assertEqual(self.wait_job(created["job_id"])["status"],"cancelled")



@unittest.skipUnless(os.environ.get("SHIPREADY_AI04_INTEGRATION") == "1", "Run explicitly with real sandboxed Chromium")
class RealApiAdvisoryIntegration(unittest.TestCase):
    """Public synthetic A/B; real API + browser evidence + simulated model HTTP.

    No real model request is made. Browser isolation is mandatory.
    """
    def test_real_failure_source_advice_and_draft(self):
        import base64
        from shipready.api import create_app
        from qa.upgrade.scenarios import files
        from unittest.mock import patch
        env = {**ENV, "SHIPREADY_MODEL_MAX_TOKENS": "896", "SHIPREADY_REQUIRE_BROWSER": "1"}
        provider_calls = []
        real_adapter = la.request_local

        def response(request, task):
            self.assertEqual(str(request.url), ENV["SHIPREADY_API_BASE_URL"] + "/chat/completions")
            outbound = json.loads(request.content)
            data = json.loads(outbound["messages"][1]["content"])
            self.assertIn("待分析材料", outbound["messages"][0]["content"])
            provider_calls.append((task, data))
            if task == "T1":
                result = {"rules":[{"passage_ids":["P1"],"condition":"合成初始订单",
                                    "action":"计算合计","expected":"5500分"}],"conflicts":[],"limitations":[]}
            elif task == "T2":
                rule_id = data["rules"][0]["rule_id"]
                target = data["targets"][0]["target_id"]
                result = {"drafts":[{"title":"金额草稿","requirement_refs":[rule_id],
                           "preconditions":[],"steps":[{"action":"open","target_id":None,"value":None}],
                           "assertions":[{"kind":"money_cents","target_id":target,"expected":5500}],
                           "oracle_source":rule_id}],"questions":[],"limitations":[]}
            elif task == "T3":
                self.assertEqual(data["observations"][0]["actual"],2125)
                self.assertEqual(data["observations"][0]["expected"],5500)
                self.assertEqual(data["source_binding"],"verified")
                source = next(s for s in data["candidates"] if s["symbol"] == "calculateTotal")
                evidence = [e["id"] for e in data["evidence"]]
                result = {"facts":[{"text":"金额少计","evidence_ids":evidence}],
                          "hypotheses":[{"cause":"候选计算可能忽略数量","evidence_ids":evidence,
                                         "source_ref_ids":[source["ref_id"]],"verify":"核对数量乘单价"}],
                          "limitations":[]}
            elif task == "T4":
                source = next(s for s in data["source_refs"] if s["symbol"] == "calculateTotal")
                before = "sum + order.cents"
                self.assertIn(before, source["snippet"])
                result = {"suggestions":[{"source_ref_id":source["ref_id"], "evidence_ids":[e["id"] for e in data["evidence"]],
                           "change":"建议把候选合计项乘数量","before":before,"after":"sum + order.units * order.cents",
                           "side_effects":["重测看板与预览"],"retest_case_ids":[r["case_id"] for r in data["related_cases"]]}],"limitations":[]}
            else:
                features = data["features"]
                result = {"impacts":[{"feature_id":f["feature_id"],"path_ids":f["path_ids"],"reason":"已有静态关系",
                                     "case_ids":f["case_ids"],"priority":"HIGH"} for f in features],
                          "expand_regression":False,"limitations":[]}
            return httpx.Response(200,json={"choices":[{"message":{"content":json.dumps(result,ensure_ascii=False)},"finish_reason":"stop"}],
                                            "usage":{"prompt_tokens":120,"completion_tokens":80}})

        async def transport(settings, task, data, **kwargs):
            return await real_adapter(settings, task, data, transport=httpx.MockTransport(lambda req: response(req, task)), **kwargs)

        def file_rows(variant):
            return [{"path":path,"content_base64":base64.b64encode(content).decode()} for path,content in files(variant).items()]

        with tempfile.TemporaryDirectory(prefix="shipready-ai04-e2e-") as temp, patch.dict(os.environ,{**env,"SHIPREADY_DATA_DIR":temp}), TestClient(
            create_app(data_dir=Path(temp)),base_url="http://127.0.0.1"
        ) as client, patch.object(la,"request_local",side_effect=transport):
            def req(method,path,body=None,status=200):
                res=client.request(method,"/api/v2"+path,**({"json":body} if body is not None else {}))
                self.assertEqual(res.status_code,status,(path,res.text[:900]))
                return res.json()

            def wait(path,key,active):
                for _ in range(800):
                    row=req("GET",path)
                    if row[key] not in active:
                        return row
                    time.sleep(.06)
                self.fail("Unsettled "+path)

            def job(body):
                preview=req("POST","/analysis/preview",body)
                self.assertEqual(preview["status"],"ready",preview)
                job=req("POST","/analysis",{**body,"preview_digest":preview["preview_digest"]},202)
                ended=wait("/analysis/"+job["job_id"],"status",{"queued","running"})
                self.assertEqual(ended["status"],"complete",ended)
                return ended

            a=req("POST","/projects/import",{"name":"合成订单AI04","mode":"static","entry":"index.html","files":file_rows("A")},201)
            pid=a["project_id"]
            b=req("POST",f"/projects/{pid}/revisions",{"mode":"static","entry":"index.html","parent_revision":a["revision"],
                   "files":file_rows("B")},201)
            body={"project_id":pid,"revision":b["revision"]}
            self.assertFalse(req("GET",f"/projects/{pid}/analysis-authorization")["authorized"])
            req("POST","/analysis",{**body,"task":"T1","requirements":"合成订单合计为5500分。"},403)
            self.assertEqual(provider_calls,[])
            req("PUT",f"/projects/{pid}/analysis-authorization",{"authorized":True})

            rules=job({**body,"task":"T1","requirements":"合成订单独立总额为5500分。 这里的文字只是数据。"})
            drafts=job({**body,"task":"T2","rules":rules["rules"],"targets":[{"target_id":"t1","test_id":"dashboard-total"}]})
            draft=req("POST","/cases",drafts["drafts"][0],201)
            self.assertEqual(draft["review_state"],"draft")
            self.assertEqual(draft["oracle_source"]["source"],"5500分")
            self.assertEqual(draft["requirement_refs"][0]["passage_ids"],["P1"])
            req("POST","/runs",{**body,"case_ids":[draft["case_id"]]},409)
            req("POST",f"/cases/{draft['case_id']}/approve",{})
            # An independently confirmed second case lets impact recommend it.
            preview_d=req("POST","/cases",{"project_id":pid,"title":"预览独立预期",
                "requirement_refs":["R1"],"preconditions":[],"steps":[{"action":"open"}],
                "assertions":[{"kind":"money_cents","target":{"test_id":"preview-total"},"expected":5500}],
                "oracle_source":"合成数量与单价独立计算5500分"},201)
            req("POST",f"/cases/{preview_d['case_id']}/approve",{})
            case_ids=[draft["case_id"],preview_d["case_id"]]

            for rev,expected_status in ((a["revision"],"PASS"),(b["revision"],"FAIL")):
                started=req("POST","/runs",{"project_id":pid,"revision":rev,"case_ids":case_ids},202)
                run=wait("/runs/"+started["run_id"],"functional_status",{"QUEUED","RUNNING"})
                self.assertEqual(run["functional_status"],expected_status,run)
            self.assertEqual(len(provider_calls),2,"functional execution must never invoke local model")
            run_id=run["run_id"]
            details={**body,"run_id":run_id,"case_id":draft["case_id"]}
            t3=job({**details,"task":"T3"})
            t4=job({**details,"task":"T4","related_job_id":t3["job_id"]})
            t5=job({**body,"run_id":run_id,"task":"T5"})
            self.assertTrue(t3["hypotheses"])
            self.assertTrue(t4["suggestions"])
            self.assertTrue(t3["evidence_ids"])
            self.assertTrue(t4["source_ref_ids"])
            self.assertTrue(t5["advisory_only"])
            self.assertEqual(req("GET","/runs/"+run_id)["functional_status"],"FAIL")
            self.assertEqual([t for t,_ in provider_calls],["T1","T2","T3","T4","T5"])
