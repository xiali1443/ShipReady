"""Synthetic Agent work-order tests. No external model or CLI invocation."""
from __future__ import annotations

import base64
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from shipready import v2_agent_analysis as agent, v2_analysis as api, local_analysis as la, sol
from shipready.v2_common import connect

BASE="/api/v2/analysis/agent"
MODEL="gpt-6.2-sol"
ANSWER={"rules":[{"passage_ids":["P1"],"condition":"","action":"保存","expected":"独立总额"}],"conflicts":[],"limitations":[]}


class WorkOrders(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        env=patch.dict(os.environ,{"SHIPREADY_DATA_DIR":tmp.name,"SHIPREADY_SOL_AGENT_ENABLED":"1"})
        env.start();self.addCleanup(env.stop)
        projects=patch.object(api,"_project",side_effect=lambda p,r=None:{"project_id":p,"revision":r or "rev1","content_digest":"same"})
        projects.start();self.addCleanup(projects.stop)
        app=FastAPI();app.include_router(api.router,prefix="/api/v2")
        self.client=TestClient(app,base_url="http://127.0.0.1",client=("127.0.0.1",40000))
        self.client.__enter__();self.addCleanup(self.client.__exit__,None,None,None)
        self.req={"project_id":"p1","revision":"rev1","task":"T1","requirements":"合成规则：独立合计。 password=synthetic-secret","cloud_consent":True}
        self.auth="/api/v2/projects/p1/analysis-authorization"

    def call(self,method,path,body=None,status=200,**kwargs):
        res=self.client.request(method,path,**({"json":body} if body is not None else {}),**kwargs)
        self.assertEqual(res.status_code,status,res.text[:1000]);return res.json()

    def create(self,req=None):
        req=self.req if req is None else req
        pv=self.call("POST",BASE+"/preview",req)
        self.assertEqual(pv["status"],"ready",pv)
        return self.call("POST",BASE+"/jobs",{**req,"preview_digest":pv["preview_digest"]},202)

    def claim(self,job):
        return self.call("POST",BASE+"/jobs/"+job["job_id"]+"/claim",
                         {"claim_capability":job["claim_capability"],"worker_label":"qa-synthetic"})

    def submit(self,job,claim,answer=ANSWER,status=200):
        return self.call("POST",BASE+"/jobs/"+job["job_id"]+"/submit",
                         {"lease_capability":claim["lease_capability"],"worker_model":MODEL,"output":answer},status)

    def test_disabled_unauthorized_preview_consent_and_loopback(self):
        with patch.object(la,"request_local") as local,patch.object(sol,"request_sol") as cli:
            pre=self.call("POST",BASE+"/preview",self.req)
            self.assertEqual(pre["status"],"authorization_required")
            self.call("POST",BASE+"/jobs",{**self.req,"preview_digest":pre["preview_digest"]},403)
            self.call("PUT",self.auth,{"authorized":True})
            self.call("POST",BASE+"/jobs",self.req,403)
            self.call("POST",BASE+"/jobs",{**self.req,"cloud_consent":False,"preview_digest":pre["preview_digest"]},403)
            with patch.dict(os.environ,{"SHIPREADY_SOL_AGENT_ENABLED":"0"}):
                self.call("POST",BASE+"/jobs",{**self.req,"preview_digest":pre["preview_digest"]},403)
            self.call("POST",BASE+"/jobs",{**self.req,"requirements":"scope changed","preview_digest":pre["preview_digest"]},409)
            self.call("POST",BASE+"/preview",self.req,403,headers={"Origin":"http://evil.example"})
            self.call("POST",BASE+"/preview",self.req,403,headers={"X-Forwarded-For":"127.0.0.1"})
            self.assertEqual(self.call("GET",BASE+"/jobs?project_id=p1"),[])
            local.assert_not_called();cli.assert_not_called()

    def test_one_use_claim_lease_redaction_and_validated_output(self):
        self.call("PUT",self.auth,{"authorized":True})
        j=self.create();jid=j["job_id"]
        self.assertEqual(j["status"],"queued");self.assertFalse(j["worker_submission_received"])
        self.assertIsNone(j["calls"])
        self.call("POST",BASE+"/jobs/"+jid+"/claim",{"claim_capability":"x"*43,"worker_label":"qa"},403)
        self.call("POST",BASE+"/jobs/"+jid+"/claim",{"claim_capability":j["claim_capability"],"worker_label":"qa","project_id":"p2"},404)
        c=self.claim(j)
        self.assertEqual(c["status"],"claimed");self.assertIn("response_schema",c)
        self.assertNotIn("synthetic-secret",json.dumps(c["model_input"],ensure_ascii=False))
        data=self.call("GET",BASE+"/jobs/"+jid)
        for k in ("claim_capability","lease_capability","claim_hash","lease_hash","model_input","response_schema","system_prompt","request_json"):
            self.assertNotIn(k,data)
        self.call("POST",BASE+"/jobs/"+jid+"/claim",{"claim_capability":j["claim_capability"],"worker_label":"qa"},409)
        self.call("POST",BASE+"/jobs/"+jid+"/submit",{"lease_capability":"x"*43,"worker_model":MODEL,"output":ANSWER},403)
        with connect() as db:
            row=db.execute("SELECT * FROM v2_agent_analysis_jobs WHERE job_id=?",(jid,)).fetchone()
            self.assertNotEqual(row["lease_hash"],c["lease_capability"])
            self.assertNotIn("synthetic-secret",row["request_json"])
        done=self.submit(j,c)
        self.assertEqual(done["status"],"complete")
        self.assertEqual(done["rules"][0]["expected"],"独立总额")
        self.assertTrue(done["worker_submission_received"]);self.assertFalse(done["model_verified"])
        self.assertFalse(done["agent_execution_confirmed"]);self.assertIsNotNone(done["validation_ms"])
        self.assertIsNone(done["inference_ms"]);self.assertIsNone(done["input_tokens"])
        self.submit(j,c,status=409)
        self.assertEqual(self.call("GET",BASE+"/jobs?project_id=p2"),[])
        with connect() as db:
            row=db.execute("SELECT * FROM v2_agent_analysis_jobs WHERE job_id=?",(jid,)).fetchone()
            self.assertIsNone(row["lease_hash"]);self.assertIsNone(row["request_json"])

    def test_cancel_expiry_revocation_and_invalid_alias_terminal(self):
        self.call("PUT",self.auth,{"authorized":True})
        j=self.create();c=self.claim(j)
        bad={**ANSWER,"rules":[{"passage_ids":["P99"],"condition":"","action":"保存","expected":"伪造"}]}
        self.submit(j,c,bad,422)
        self.assertEqual(self.call("GET",BASE+"/jobs/"+j["job_id"])["status"],"blocked")
        self.submit(j,c,status=409)
        j=self.create();c=self.claim(j)
        self.call("POST",BASE+"/jobs/"+j["job_id"]+"/cancel")
        self.submit(j,c,status=409)
        j=self.create()
        with connect() as db:
            db.execute("UPDATE v2_agent_analysis_jobs SET expires_at=? WHERE job_id=?",(time.time()-1,j["job_id"]))
        self.assertEqual(self.call("GET",BASE+"/jobs/"+j["job_id"])["status"],"expired")
        self.call("POST",BASE+"/jobs/"+j["job_id"]+"/claim",{"claim_capability":j["claim_capability"],"worker_label":"qa"},409)
        j=self.create();c=self.claim(j)
        self.call("PUT",self.auth,{"authorized":False})
        self.assertEqual(self.call("GET",BASE+"/jobs/"+j["job_id"])["status"],"cancelled")
        self.submit(j,c,status=409)

    def test_claim_rebuild_and_malformed_model_submission_consumes_lease(self):
        self.call("PUT",self.auth,{"authorized":True})
        j=self.create()
        with patch.object(api,"_project",return_value={"project_id":"p1","revision":"rev1","content_digest":"changed"}):
            self.call("POST",BASE+"/jobs/"+j["job_id"]+"/claim",{"claim_capability":j["claim_capability"],"worker_label":"qa"},409)
        j=self.create();c=self.claim(j)
        self.call("POST",BASE+"/jobs/"+j["job_id"]+"/submit",{"lease_capability":c["lease_capability"],"worker_model":MODEL,"output":[]},422)
        self.assertEqual(self.call("GET",BASE+"/jobs/"+j["job_id"])["status"],"blocked")
        self.submit(j,c,status=409)


@unittest.skipUnless(os.environ.get("SHIPREADY_AI04_INTEGRATION")=="1","isolated real Chromium")
class BrowserWorkOrder(unittest.TestCase):
    def test_actual_failed_order_t3_and_stale_evidence(self):
        from shipready.api import create_app
        from shipready.v2_runs import verified_evidence_path
        from qa.upgrade.scenarios import files,case_definitions
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,{"SHIPREADY_DATA_DIR":tmp,"SHIPREADY_SOL_AGENT_ENABLED":"1",
                "SHIPREADY_REQUIRE_BROWSER":"1"}),TestClient(create_app(data_dir=Path(tmp)),base_url="http://127.0.0.1",
                client=("127.0.0.1",40000)) as client,patch.object(la,"request_local") as local,patch.object(sol,"request_sol") as cli:
            def req(method,path,body=None,status=200):
                res=client.request(method,"/api/v2"+path,**({"json":body} if body is not None else {}))
                self.assertEqual(res.status_code,status,res.text[:1500]);return res.json()
            def ff(v):return [{"path":p,"content_base64":base64.b64encode(c).decode()} for p,c in files(v).items()]
            a=req("POST","/projects/import",{"name":"Agent synthetic order","mode":"static","entry":"index.html","files":ff("A")},201);pid=a["project_id"]
            b=req("POST",f"/projects/{pid}/revisions",{"mode":"static","entry":"index.html","parent_revision":a["revision"],"files":ff("B")},201)
            cid=req("POST","/cases",case_definitions(pid)["dashboard"],201)["case_id"]
            req("POST",f"/cases/{cid}/approve",{})
            for rev,expected in ((a["revision"],"PASS"),(b["revision"],"FAIL")):
                started=req("POST","/runs",{"project_id":pid,"revision":rev,"case_ids":[cid]},202)
                for _ in range(400):
                    run=req("GET","/runs/"+started["run_id"])
                    if run["functional_status"] not in ("QUEUED","RUNNING"):break
                    time.sleep(.05)
                self.assertEqual(run["functional_status"],expected,run)
            req("PUT",f"/projects/{pid}/analysis-authorization",{"authorized":True})
            body={"project_id":pid,"revision":b["revision"],"run_id":run["run_id"],"case_id":cid,
                  "task":"T3","cloud_consent":True}
            pre=req("POST","/analysis/agent/preview",body)
            self.assertEqual(pre["status"],"ready",pre);self.assertEqual(pre["mode"],"model",pre)
            job=req("POST","/analysis/agent/jobs",{**body,"preview_digest":pre["preview_digest"]},202)
            claimed=req("POST","/analysis/agent/jobs/"+job["job_id"]+"/claim",{"claim_capability":job["claim_capability"],"worker_label":"mock"})
            data=claimed["model_input"];row=next(r for r in data["candidates"] if r["symbol"]=="calculateTotal")
            answer={"facts":[{"text":"错误的模型客观差额","evidence_ids":row["evidence_ids"]}],"hypotheses":[{"cause":"候选计算忽略数量",
                "evidence_ids":row["evidence_ids"],"source_ref_ids":[row["ref_id"]],"verify":"核对数量与单价乘积"}],"limitations":[]}
            res=req("POST","/analysis/agent/jobs/"+job["job_id"]+"/submit",{"lease_capability":claimed["lease_capability"],
                    "worker_model":MODEL,"output":answer})
            self.assertEqual(res["status"],"complete",res)
            self.assertIn("-3375",res["facts"][0]["text"]);self.assertNotIn("错误的模型",res["facts"][0]["text"])
            self.assertTrue(res["hypotheses"][0]["source_ref_ids"][0].startswith("src_"))
            self.assertEqual(req("GET","/runs/"+run["run_id"])["functional_status"],"FAIL")
            traced={**body,"include_runtime_trace":True}
            tp=req("POST","/analysis/agent/preview",traced)
            self.assertEqual(tp["trace_status"],"included",tp)
            self.assertTrue(tp["trace_summary"])
            self.assertEqual(tp["model_input"]["trace_summary"],tp["trace_summary"])
            self.assertEqual(tp["response_schema"]["properties"]["trace_evidence_ids"]["items"]["enum"],["TR1"])
            for e in tp["trace_summary"]:
                self.assertNotIn("path",e);self.assertNotIn("query",e);self.assertNotIn("value",e);self.assertNotIn("request_id",e)
            tj=req("POST","/analysis/agent/jobs",{**traced,"preview_digest":tp["preview_digest"]},202)
            tc=req("POST","/analysis/agent/jobs/"+tj["job_id"]+"/claim",{"claim_capability":tj["claim_capability"],"worker_label":"mock"})
            trow=next(r for r in tc["model_input"]["candidates"] if r["symbol"]=="calculateTotal")
            tout={"facts":[],"hypotheses":[{"cause":"候选计算可能忽略数量","evidence_ids":trow["evidence_ids"],
                "source_ref_ids":[trow["ref_id"]],"verify":"复测独立金额"}],"limitations":[],"trace_evidence_ids":["TR1"]}
            td=req("POST","/analysis/agent/jobs/"+tj["job_id"]+"/submit",
                   {"lease_capability":tc["lease_capability"],"worker_model":MODEL,"output":tout})
            self.assertEqual(td["status"],"complete");self.assertEqual(len(td["trace_evidence_ids"]),1)
            self.assertTrue(td["trace_evidence_ids"][0] in td["evidence_ids"])
            # A forged trace alias is terminal; cannot substitute a functional reference.
            fj=req("POST","/analysis/agent/jobs",{**traced,"preview_digest":tp["preview_digest"]},202)
            fc=req("POST","/analysis/agent/jobs/"+fj["job_id"]+"/claim",{"claim_capability":fj["claim_capability"],"worker_label":"mock"})
            req("POST","/analysis/agent/jobs/"+fj["job_id"]+"/submit",
                {"lease_capability":fc["lease_capability"],"worker_model":MODEL,"output":{**tout,"trace_evidence_ids":["TR99"]}},422)
            # T5 also permits a separately checked trace citation, without
            # changing the stable impact fields or imposing a fake link.
            t5={k:v for k,v in traced.items() if k!="case_id"};t5["task"]="T5"
            t5p=req("POST","/analysis/agent/preview",t5)
            self.assertEqual(t5p["trace_status"],"included",t5p)
            t5j=req("POST","/analysis/agent/jobs",{**t5,"preview_digest":t5p["preview_digest"]},202)
            t5c=req("POST","/analysis/agent/jobs/"+t5j["job_id"]+"/claim",{"claim_capability":t5j["claim_capability"],"worker_label":"mock"})
            t5d=req("POST","/analysis/agent/jobs/"+t5j["job_id"]+"/submit",{"lease_capability":t5c["lease_capability"],"worker_model":MODEL,
                "output":{"impacts":[],"expand_regression":False,"limitations":[],"trace_evidence_ids":["TR1"]}})
            self.assertEqual(t5d["status"],"complete");self.assertEqual(t5d["trace_evidence_ids"],td["trace_evidence_ids"])
            # Tamper just the trace bytes after claim: external result must be
            # rejected even though the functional FAIL remains authoritative.
            sj=req("POST","/analysis/agent/jobs",{**traced,"preview_digest":tp["preview_digest"]},202)
            sc=req("POST","/analysis/agent/jobs/"+sj["job_id"]+"/claim",{"claim_capability":sj["claim_capability"],"worker_label":"mock"})
            tracefile=verified_evidence_path(run["run_id"],td["trace_evidence_ids"][0])
            original_trace=tracefile.read_bytes()
            tracefile.write_bytes(original_trace+b" ")
            req("POST","/analysis/agent/jobs/"+sj["job_id"]+"/submit",{"lease_capability":sc["lease_capability"],"worker_model":MODEL,"output":tout},422)
            self.assertEqual(req("GET","/analysis/agent/jobs/"+sj["job_id"])["status"],"blocked")
            self.assertEqual(req("GET","/runs/"+run["run_id"])["functional_status"],"FAIL")
            tracefile.write_bytes(original_trace)
            job2=req("POST","/analysis/agent/jobs",{**body,"preview_digest":pre["preview_digest"]},202)
            c2=req("POST","/analysis/agent/jobs/"+job2["job_id"]+"/claim",{"claim_capability":job2["claim_capability"],"worker_label":"mock"})
            path=verified_evidence_path(run["run_id"],res["evidence_ids"][0]);path.write_bytes(path.read_bytes()+b" ")
            req("POST","/analysis/agent/jobs/"+job2["job_id"]+"/submit",{"lease_capability":c2["lease_capability"],"worker_model":MODEL,"output":answer},422)
            self.assertEqual(req("GET","/analysis/agent/jobs/"+job2["job_id"])["status"],"blocked")
            self.assertFalse(req("GET","/analysis/agent/jobs/"+job2["job_id"])["hypotheses"])
            local.assert_not_called();cli.assert_not_called()


class ReadonlyReport(unittest.TestCase):
    def test_never_initializes_missing_sidecar_or_table(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as temp:
            missing=Path(temp)/"not-created"
            with patch.dict(os.environ,{"SHIPREADY_DATA_DIR":str(missing)}):
                self.assertEqual(agent.list_agent_analysis_readonly("run_missing"),[])
                self.assertFalse(missing.exists())
            dbpath=Path(temp)/"upgrade.sqlite3"
            with sqlite3.connect(dbpath) as db:db.execute("CREATE TABLE untouched(x)")
            before=dbpath.read_bytes()
            with patch.dict(os.environ,{"SHIPREADY_DATA_DIR":temp}):
                self.assertEqual(agent.list_agent_analysis_readonly("run_missing"),[])
            self.assertEqual(dbpath.read_bytes(),before)

    def test_expiry_is_read_projection_and_capabilities_never_selected(self):
        with tempfile.TemporaryDirectory() as temp,patch.dict(os.environ,{"SHIPREADY_DATA_DIR":temp}):
            with agent._db() as db:
                for jid,state,expiry in (("agentanalysis_expired","claimed",time.time()-1),("agentanalysis_alive","queued",time.time()+100)):
                    db.execute("""INSERT INTO v2_agent_analysis_jobs(job_id,project_id,revision,run_id,task,status,
                        created_at,expires_at,claim_hash,lease_hash,request_json,input_digest,wire_digest,input_bytes,limitations_json)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (jid,"p","rev","run","T3",state,"now",expiry,"claim-private","lease-private",
                         '{"secret":"not-readable"}',"digest","wire",0,"[]"))
            with patch.object(agent,"_db",side_effect=AssertionError("must never initialize or expire db")):
                rows=agent.list_agent_analysis_readonly("run")
            states={r["job_id"]:r for r in rows}
            self.assertEqual(states["agentanalysis_expired"]["status"],"expired")
            self.assertIsNone(states["agentanalysis_expired"]["finished_at"])
            self.assertEqual(states["agentanalysis_alive"]["status"],"queued")
            self.assertNotIn("claim-private",json.dumps(rows));self.assertNotIn("lease-private",json.dumps(rows))
            self.assertNotIn("not-readable",json.dumps(rows))
            with connect() as db:
                row=db.execute("SELECT * FROM v2_agent_analysis_jobs WHERE job_id='agentanalysis_expired'").fetchone()
                self.assertEqual(row["status"],"claimed")
                self.assertEqual(row["lease_hash"],"lease-private")
                self.assertIsNone(row["finished_at"])


class OperatorHandoff(unittest.TestCase):
    setUp=WorkOrders.setUp
    call=WorkOrders.call
    def test_trusted_operator_payload_and_one_shot_submit(self):
        from scripts import agent_work_order as operator
        self.call("PUT",self.auth,{"authorized":True})
        preview=self.call("POST",BASE+"/preview",self.req)
        with tempfile.TemporaryDirectory() as temp:
            p=Path(temp);p.chmod(0o700)
            result=operator.prepare_work_order(self.client,"http://127.0.0.1:8000",
                {**self.req,"preview_digest":preview["preview_digest"]},p)
            self.assertEqual(result["status"],"claimed")
            payload=json.loads((p/"task_payload.json").read_text())
            self.assertEqual(set(payload),{"system_prompt","model_input","response_schema"})
            control_path,control=operator._control(p)
            self.assertNotIn(control["lease_capability"],json.dumps(payload))
            self.assertNotIn("synthetic-secret",json.dumps(payload))
            self.assertEqual(control_path.stat().st_mode&0o077,0)
            returned=operator.submit_work_order(self.client,control_path,control,ANSWER,MODEL)
            self.assertEqual(returned["status"],"complete")
            self.assertFalse(control_path.exists())
            self.assertEqual(self.call("GET",BASE+"/jobs/"+result["job_id"])["status"],"complete")

    def test_operator_no_external_host_or_unconfirmed_request(self):
        from scripts import agent_work_order as operator
        for url in ("http://example.com:80","https://127.0.0.1:8000","http://user@127.0.0.1:8000","http://127.0.0.1:8000/a"):
            with self.assertRaises(operator.WorkOrderError):operator._base_url(url)
        self.call("PUT",self.auth,{"authorized":True})
        preview=self.call("POST",BASE+"/preview",self.req)
        with tempfile.TemporaryDirectory() as temp:
            p=Path(temp);p.chmod(0o700)
            for req in ({**self.req,"cloud_consent":False,"preview_digest":preview["preview_digest"]},
                        {**self.req,"preview_digest":"0"*64},{**self.req,"preview_digest":preview["preview_digest"],"claim_capability":"not-allowed"}):
                with self.assertRaises(operator.WorkOrderError):
                    operator.prepare_work_order(self.client,"http://127.0.0.1:8000",req,p)
            self.assertEqual(self.call("GET",BASE+"/jobs?project_id=p1"),[])
