"""Independent SOL-agent bridge negative tests with real synthetic browser evidence.

All submissions are deliberately forged/synthetic protocol fixtures, never a
claim of actual SOL inference. The root operator performs the separate real
SOL worker submission.
"""
from __future__ import annotations
import json, os, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from shipready.api import create_app
from shipready import v2_agent_analysis as agent
from qa.runtime.harness import MODELS_OFF,req,rule,case,run,assert_evidence,text,step

BASE="/analysis/agent"
MODEL="gpt-6.2-sol"
HTML="""<!doctype html><html><body><output data-testid="demo-units"></output>
<script type="module" src="calc.js"></script></body></html>"""
JS="""export function calcUnits(quantity,weight){return weight;}
document.querySelector('[data-testid=demo-units]').textContent=String(calcUnits(4,7));"""

@unittest.skipUnless(os.environ.get("SHIPREADY_RUNTIME_QA")=="1","Explicit independent runtime QA")
class AgentNegativeQA(unittest.TestCase):
    def test_real_evidence_forged_expired_revoked_stale(self):
        with tempfile.TemporaryDirectory(prefix="shipready-runtime-agent-independent-") as td, patch.dict(os.environ, {
            **MODELS_OFF,"SHIPREADY_SOL_AGENT_ENABLED":"1",
        }), TestClient(create_app(data_dir=Path(td)),base_url="http://127.0.0.1",
                        client=("127.0.0.1",40001)) as c:
            p=req(c,"POST","/projects/import",{"name":"Independent synthetic units",
               "mode":"static","entry":"index.html","files":[{"path":"index.html","content":HTML},{"path":"calc.js","content":JS}]},201)
            pid=p["project_id"];rev=p["revision"]
            requirement=rule(c,pid,rev,"Independent weight measurement","4 items each weigh 7 units; displayed total must be 28.")
            check=case(c,pid,"Independent units total",[step("open")],[text("demo-units","28")],[requirement["reference"]])
            r=run(c,p,[check]);self.assertEqual(r["status"],"FAIL");assert_evidence(c,r)
            runid=r["run_id"];cid=check["case_id"];body={"project_id":pid,"revision":rev,"run_id":runid,"case_id":cid,
                  "task":"T3","cloud_consent":True}
            auth=f"/projects/{pid}/analysis-authorization"
            original=req(c,"GET",f"/runs/{runid}")
            req(c,"PUT",auth,{"authorized":True})
            preview=req(c,"POST",BASE+"/preview",body)
            self.assertEqual(preview["status"],"ready",preview)
            self.assertEqual(preview["mode"],"model",preview)
            # Explicit consent, exact preview and exact loopback origin required.
            req(c,"POST",BASE+"/jobs",{**body,"cloud_consent":False,"preview_digest":preview["preview_digest"]},403)
            req(c,"POST",BASE+"/jobs",{**body,"preview_digest":"9"*64},409)
            def create():
                pre=req(c,"POST",BASE+"/preview",body)
                return req(c,"POST",BASE+"/jobs",{**body,"preview_digest":pre["preview_digest"]},202)
            def claim(j):
                cc=req(c,"POST",BASE+"/jobs/"+j["job_id"]+"/claim",
                      {"claim_capability":j["claim_capability"],"worker_label":"qa-protocol-negative"})
                self.assertEqual(cc["status"],"claimed");self.assertIn("response_schema",cc)
                self.assertIsNone(cc.get("calls"))
                return cc
            def endpoint(j):return BASE+"/jobs/"+j["job_id"]
            def submit(j,cl,output,code=200):
                return req(c,"POST",endpoint(j)+"/submit",{"lease_capability":cl["lease_capability"],
                           "worker_model":MODEL,"output":output},code)
            j=create();self.assertEqual(j["status"],"queued")
            self.assertIsNone(j.get("calls"));self.assertFalse(j["worker_submission_received"])
            req(c,"POST",endpoint(j)+"/claim",{"claim_capability":"x"*43,"worker_label":"forged"},403)
            cl=claim(j);public=req(c,"GET",endpoint(j))
            for key in ("claim_hash","lease_hash","claim_capability","lease_capability","model_input","response_schema","system_prompt"):
                self.assertNotIn(key,public)
            candidate=next(x for x in cl["model_input"]["candidates"] if x["symbol"]=="calcUnits")
            answer={"facts":[{"text":"Fixture only: invented model value","evidence_ids":candidate["evidence_ids"]}],
                    "hypotheses":[{"cause":"Fixture only: weight not multiplied by quantity",
                        "source_ref_ids":[candidate["ref_id"]],"evidence_ids":candidate["evidence_ids"],
                        "verify":"Compare independent 4×7 with actual displayed value"}],"limitations":[]}
            req(c,"POST",endpoint(j)+"/submit",{"lease_capability":"x"*43,"worker_model":MODEL,"output":answer},403)
            bad={**answer,"hypotheses":[{**answer["hypotheses"][0],"source_ref_ids":["S999"]}]}
            submit(j,cl,bad,422);self.assertEqual(req(c,"GET",endpoint(j))["status"],"blocked")
            submit(j,cl,answer,409)
            j=create();cl=claim(j)
            req(c,"POST",endpoint(j)+"/cancel")
            submit(j,cl,answer,409)
            j=create();cl=claim(j)
            req(c,"PUT",auth,{"authorized":False})
            self.assertEqual(req(c,"GET",endpoint(j))["status"],"cancelled")
            submit(j,cl,answer,409)
            req(c,"PUT",auth,{"authorized":True})
            with patch.object(agent,"QUEUE_TTL",.05):
                j=create()
            time.sleep(.12)
            self.assertEqual(req(c,"GET",endpoint(j))["status"],"expired")
            req(c,"POST",endpoint(j)+"/claim",{"claim_capability":j["claim_capability"],"worker_label":"expired"},409)
            # Valid *fixture* payload deliberately not described as a real worker result.
            j=create();cl=claim(j)
            good=submit(j,cl,answer)
            self.assertEqual(good["status"],"complete")
            self.assertTrue(good["worker_submission_received"])
            self.assertFalse(good["model_verified"]);self.assertFalse(good["agent_execution_confirmed"])
            self.assertNotIn("invented model value",json.dumps(good["facts"]))
            self.assertIn("28",good["facts"][0]["text"]);self.assertIn("7",good["facts"][0]["text"])
            submit(j,cl,answer,409)
            self.assertEqual(req(c,"GET",f"/runs/{runid}")["observations"],original["observations"])
            # Mutate a synthetic screenshot after claim: cannot submit stale evidence.
            j=create();cl=claim(j)
            shot=next(x for x in r["evidence"] if x["kind"]=="screenshot" and x.get("assertion_id")=="a1")
            path=Path(td)/"v2-evidence"/runid/shot["filename"]
            path.write_bytes(path.read_bytes()+b"qa-corruption")
            submit(j,cl,answer,422)
            self.assertEqual(req(c,"GET",endpoint(j))["status"],"blocked")
            print("SOL bridge independent actual failure evidence: forged claims/lease/short IDs, cancel, revoke, expiry, stale evidence, no fake execution confirmation PASS.",flush=True)
