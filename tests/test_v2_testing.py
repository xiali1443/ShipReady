"""02 unit/API coverage for versioned acceptance and actual v2 runs."""
import os
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from shipready.api import create_app
from shipready.v2_cases import validate_draft
from shipready.v2_runs import create_run, cancel_run, get_run, recover_interrupted_runs, shutdown_runs
from shipready.v2_common import request_scope
from shipready.v2_execution import _money_cents

HTML = """<!doctype html><meta charset=utf-8><link rel=stylesheet href=styles/main.css><body>
<main><div data-testid="money"></div><label>Name<input data-testid="entry"></label>
<button data-testid="save">Save</button><output data-testid="value"></output>
<button data-testid="export">Export</button><table data-testid="table"><tbody><tr><td>r1</td></tr><tr><td>r2</td></tr></tbody></table>
<script type=module src="scripts/main.js"></script>"""
JS = """import {sum} from './calc.js'; document.querySelector('[data-testid=money]').textContent='¥'+sum().toFixed(2);
const el=document.querySelector('[data-testid=value]'); el.textContent=localStorage.getItem('v')||'';
document.querySelector('[data-testid=save]').onclick=()=>{let v=document.querySelector('[data-testid=entry]').value; localStorage.setItem('v',v);el.textContent=v;};
document.querySelector('[data-testid=export]').onclick=()=>{const a=document.createElement('a'); a.href=URL.createObjectURL(new Blob(['Name,Qty\\nitem,2\\n'],{type:'text/csv'})); a.download='orders.csv';a.click();};"""

class V2Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sr-v2-02-")
        self.root = Path(self.tmp.name)
        self.client = TestClient(create_app(data_dir=self.root))
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None,None,None)
        self.tmp.cleanup()

    def files(self, cents):
        return [{"path":"index.html","content":HTML},{"path":"scripts/main.js","content":JS},
                {"path":"scripts/calc.js","content":f"export function sum(){{return {cents}/100}}"},
                {"path":"styles/main.css","content":"body{margin:0}"}]

    def project(self, cents=5500):
        r=self.client.post("/api/v2/projects/import",json={"name":"02 synthetic","mode":"static","entry":"index.html","files":self.files(cents)})
        self.assertIn(r.status_code,(200,201),r.text)
        return r.json()

    def case(self, project, title="Independent amount", assertions=None, steps=None, approve=True):
        r=self.client.post("/api/v2/cases",json={"project_id":project["project_id"],"title":title,
                    "requirement_refs":["R1"],"preconditions":[],
                    "steps":steps if steps is not None else [{"action":"open"}],
                    "assertions":assertions if assertions is not None else [{"kind":"money_cents","target":{"test_id":"money"},"expected":5500}],
                    "oracle_source":"Independent input cents: 3*1250+2*875=5500"})
        self.assertEqual(r.status_code,201,r.text); c=r.json()
        if approve:
            r=self.client.post(f"/api/v2/cases/{c['case_id']}/approve",json={})
            self.assertEqual(r.status_code,200,r.text); c=r.json()
        return c

    def run_project(self,p,cases, versions=None):
        payload={"project_id":p["project_id"],"revision":p["revision"],"case_ids":[c["case_id"] for c in cases]}
        if versions: payload["case_versions"]=versions
        r=self.client.post("/api/v2/runs",json=payload);self.assertEqual(r.status_code,202,r.text)
        run_id=r.json()["run_id"]
        for _ in range(240):
            d=self.client.get(f"/api/v2/runs/{run_id}").json()
            if d["status"] not in {"QUEUED","RUNNING"}: return d
            time.sleep(.25)
        self.fail("v2 run did not terminate")

    def test_version_draft_must_not_run_and_rule_digest(self):
        p=self.project(); c=self.case(p,approve=False)
        self.assertEqual(c["review_state"],"draft")
        r=self.client.post("/api/v2/runs",json={"project_id":p["project_id"],"revision":p["revision"],"case_ids":[c["case_id"]]})
        self.assertEqual(r.status_code,409,r.text)
        self.assertEqual(self.client.post(f"/api/v2/cases/{c['case_id']}/approve",json={}).status_code,200)
        patch={"base_case_version":1,"assertions":[{"kind":"money_cents","target":{"test_id":"money"},"expected":5600}]}
        r=self.client.put(f"/api/v2/cases/{c['case_id']}",json=patch);self.assertEqual(r.status_code,201,r.text)
        d=r.json();self.assertEqual(d["review_state"],"draft");self.assertEqual(d["case_version"],2);self.assertNotEqual(d["rule_digest"],c["rule_digest"])
        old=self.client.get(f"/api/v2/cases/{c['case_id']}?case_version=1").json();self.assertEqual(old["review_state"],"approved")
        self.assertEqual(self.client.put(f"/api/v2/cases/{c['case_id']}",json=patch).status_code,409)

    def test_invalid_actions_and_independent_oracle(self):
        p=self.project(); body={"project_id":p["project_id"],"title":"invalid","steps":[{"action":"open","path":"http://example.com"}]}
        self.assertEqual(self.client.post("/api/v2/cases",json=body).status_code,422)
        body["steps"]=[]
        body["assertions"]=[{"kind":"text","target":{"test_id":"value"},"expected":"hello"}]
        d=self.client.post("/api/v2/cases",json=body).json()
        self.assertEqual(self.client.post(f"/api/v2/cases/{d['case_id']}/approve",json={}).status_code,422)

    def test_actual_multifile_and_comparison(self):
        p=self.project()
        c=self.case(p)
        d=self.case(p,title="Persistence",steps=[{"action":"fill","target":{"test_id":"entry"},"value":"new synthetic"},
                     {"action":"click","target":{"test_id":"save"}},{"action":"reload"}],
                     assertions=[{"kind":"persisted_text","target":{"test_id":"value"},"expected":"new synthetic"}])
        e=self.case(p,title="CSV",steps=[{"action":"download","target":{"test_id":"export"}}],
                     assertions=[{"kind":"csv_header","expected":["Name","Qty"]},{"kind":"csv_rows","expected":[["item","2"]]}])
        good=self.run_project(p,[c,d,e])
        if good["status"]=="BLOCKED" and os.environ.get("SHIPREADY_REQUIRE_BROWSER")!="1":
            self.skipTest(str(good["cases"]))
        self.assertEqual(good["status"],"PASS",good)
        r=self.client.post(f"/api/v2/projects/{p['project_id']}/revisions",json={"name":"02 synthetic","mode":"static",
                  "entry":"index.html","parent_revision":p["revision"],"files":self.files(2125)})
        self.assertIn(r.status_code,(200,201),r.text)
        bad=self.run_project(r.json(),[c,d,e]);self.assertEqual(bad["status"],"FAIL",bad)
        money=next(o for o in bad["observations"] if o["kind"]=="money_cents")
        self.assertEqual((money["expected"],money["actual"],money["difference_cents"]),(5500,2125,-3375))
        comparison=self.client.get(f"/api/v2/runs/{bad['run_id']}/compare?baseline_run_id={good['run_id']}").json()
        self.assertEqual(comparison["counts"]["REGRESSION"],1,comparison)
        self.assertEqual(comparison["counts"]["UNCHANGED_PASS"],2,comparison)
        # C restores real logic, using exactly the same approved case version.
        restored=self.client.post(f"/api/v2/projects/{p['project_id']}/revisions",json={"name":"02 synthetic","mode":"static",
                  "entry":"index.html","parent_revision":bad["revision"],"files":self.files(5500)})
        self.assertIn(restored.status_code,(200,201),restored.text)
        fixed=self.run_project(restored.json(),[c,d,e]);self.assertEqual(fixed["status"],"PASS",fixed)
        repaired=self.client.get(f"/api/v2/runs/{fixed['run_id']}/compare?baseline_run_id={bad['run_id']}").json()
        self.assertEqual(repaired["counts"]["FIXED"],1,repaired)
        # Deliberately changing expected value must not claim repair.
        patch={"base_case_version":1,"assertions":[{"kind":"money_cents","target":{"test_id":"money"},"expected":2125}]}
        altered=self.client.put(f"/api/v2/cases/{c['case_id']}",json=patch).json()
        self.assertEqual(self.client.post(f"/api/v2/cases/{c['case_id']}/approve",json={"case_version":altered["case_version"]}).status_code,200)
        changed=self.run_project(r.json(),[altered,d,e]);self.assertEqual(changed["status"],"PASS",changed)
        uncomparable=self.client.get(f"/api/v2/runs/{changed['run_id']}/compare?baseline_run_id={bad['run_id']}").json()
        self.assertEqual(uncomparable["counts"]["INCOMPARABLE"],1,uncomparable)
        item=next(e for e in bad["evidence"] if e["case_id"]==c["case_id"] and e["kind"]=="screenshot")
        response=self.client.get(f"/api/v2/runs/{bad['run_id']}/evidence/{item['evidence_id']}")
        self.assertEqual(response.status_code,200);self.assertTrue(response.content.startswith(b"\x89PNG"))
        file=self.root/"v2-evidence"/bad["run_id"]/item["filename"];file.unlink()
        comparison=self.client.get(f"/api/v2/runs/{bad['run_id']}/compare?baseline_run_id={good['run_id']}").json()
        self.assertEqual(comparison["counts"]["INCOMPARABLE"],1,comparison)
        self.assertEqual(self.client.get(f"/api/v2/runs/{bad['run_id']}/evidence/{item['evidence_id']}").status_code,409)

    def test_authorized_service_api_real_and_redaction(self):
        seen=[]
        class Local(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_GET(self):
                seen.append(self.path)
                if self.path=="/qa/redirect":
                    self.send_response(302);self.send_header("Location","/outside");self.end_headers();return
                body=json.dumps({"total_cents":2125,"token":"synthetic-test-marker"}).encode()
                self.send_response(200);self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(body)));self.end_headers();self.wfile.write(body)
        server=ThreadingHTTPServer(("127.0.0.1",0),Local)
        worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
        try:
            r=self.client.post("/api/v2/projects/import",json={"name":"Service synthetic","mode":"service",
                "service":{"base_url":f"http://127.0.0.1:{server.server_port}","path_prefix":"/qa",
                           "allowed_methods":["GET"],"authorized":True}})
            self.assertIn(r.status_code,(200,201),r.text);p=r.json()
            c=self.case(p,title="API independently measured",steps=[{"action":"api","path":"/qa/orders"}],
                assertions=[{"kind":"api_status","expected":200},{"kind":"api_field","field":"total_cents","expected":5500},
                            {"kind":"api_field","field":"token","expected":"synthetic-test-marker"}])
            result=self.run_project(p,[c])
            self.assertEqual(result["status"],"FAIL",result)
            by_kind=[o for o in result["observations"] if o["kind"].startswith("api_")]
            self.assertEqual([o["status"] for o in by_kind],["PASS","FAIL","PASS"])
            self.assertEqual(by_kind[1]["actual"],2125)
            self.assertEqual(by_kind[2]["actual"],"[redacted]")
            self.assertNotIn("synthetic-test-marker",json.dumps(result))
            self.assertEqual(seen,["/qa/orders"])
            item=next(e for e in result["evidence"] if e["kind"]=="api_observation" and e["assertion_id"]=="a2")
            ev=self.client.get(f"/api/v2/runs/{result['run_id']}/evidence/{item['evidence_id']}")
            self.assertEqual(ev.status_code,200,ev.text)
            self.assertNotIn("synthetic-test-marker",ev.text)
            c2=self.case(p,title="Outside denied",steps=[{"action":"api","path":"/outside"}],
                         assertions=[{"kind":"api_status","expected":200}])
            blocked=self.run_project(p,[c2]);self.assertEqual(blocked["status"],"BLOCKED",blocked)
            c3=self.case(p,title="Redirect denied",steps=[{"action":"api","path":"/qa/redirect"}],
                         assertions=[{"kind":"api_status","expected":200}])
            blocked2=self.run_project(p,[c3]);self.assertEqual(blocked2["status"],"BLOCKED",blocked2)
            self.assertEqual(seen,["/qa/orders","/qa/redirect"])
            events=self.client.get(f"/api/v2/runs/{result['run_id']}/events?after=1")
            self.assertEqual(events.status_code,200)
            self.assertIn("id: 2",events.text);self.assertNotIn("id: 1\n",events.text)
        finally:
            server.shutdown();server.server_close();worker.join(2)

    def test_mixed_service_browser_and_api_observations(self):
        seen=[]
        class Local(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_GET(self):
                seen.append(self.path)
                if self.path=="/qa":
                    content=b"<!doctype html><main><div data-testid='display'>55.00</div></main>"
                    mime="text/html; charset=utf-8"
                elif self.path=="/qa/orders":
                    content=b'{"total_cents":2125}';mime="application/json"
                else:
                    self.send_response(404);self.end_headers();return
                self.send_response(200);self.send_header("Content-Type",mime)
                self.send_header("Content-Length",str(len(content)));self.end_headers();self.wfile.write(content)
        server=ThreadingHTTPServer(("127.0.0.1",0),Local)
        worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
        try:
            r=self.client.post("/api/v2/projects/import",json={"name":"Separated view and API","mode":"service",
                "service":{"base_url":f"http://127.0.0.1:{server.server_port}","path_prefix":"/qa",
                           "allowed_methods":["GET"],"authorized":True}})
            self.assertIn(r.status_code,(200,201),r.text);p=r.json()
            c=self.case(p,steps=[{"action":"open"},{"action":"api","path":"/qa/orders"}],
                        assertions=[{"kind":"money_cents","target":{"test_id":"display"},"expected":5500},
                                    {"kind":"api_field","field":"total_cents","expected":5500}])
            record=self.run_project(p,[c])
            if record["status"]=="BLOCKED" and os.environ.get("SHIPREADY_REQUIRE_BROWSER")!="1":
                self.skipTest(str(record["cases"]))
            self.assertEqual(record["status"],"FAIL",record)
            actual=[o for o in record["observations"] if o["kind"] in {"money_cents","api_field"}]
            self.assertEqual([(o["actual"],o["status"]) for o in actual],[(5500,"PASS"),(2125,"FAIL")])
            evidence={e["evidence_id"]:e["kind"] for e in record["evidence"]}
            self.assertIn("screenshot",[evidence[e] for e in actual[0]["evidence_ids"]])
            self.assertEqual([evidence[e] for e in actual[1]["evidence_ids"]],["api_observation"])
            self.assertEqual(seen,["/qa","/qa/orders"])
        finally:
            server.shutdown();server.server_close();worker.join(2)

    def test_cancel_and_recover_no_resurrection(self):
        p=self.project();c=self.case(p)
        async def exercise():
            cap=asyncio.Semaphore(0)
            with request_scope(self.root):
                queued=await create_run(p["project_id"],p["revision"],[c["case_id"]],capacity=cap)
                rid=queued["run_id"]
                stopped=await cancel_run(rid)
                self.assertEqual(stopped["status"],"CANCELLED")
                await asyncio.sleep(.01)
                self.assertEqual(get_run(rid)["status"],"CANCELLED")
                next_=await create_run(p["project_id"],p["revision"],[c["case_id"]],capacity=cap)
                recover_interrupted_runs()
                self.assertEqual(get_run(next_["run_id"])["status"],"BLOCKED")
                cap.release()
                await asyncio.sleep(.02)
                self.assertEqual(get_run(next_["run_id"])["status"],"BLOCKED")
                await shutdown_runs()
        asyncio.run(exercise())

    def test_openapi_drafts_not_saved_or_executed(self):
        p=self.project()
        doc={"openapi":"3.1.0","servers":[{"url":"https://do-not-connect.invalid"}],
             "paths":{"/qa/orders":{"get":{"responses":{"200":{},"404":{}}}},
                      "/qa/orders/{id}":{"get":{"responses":{"200":{}}}}}}
        r=self.client.post("/api/v2/cases/openapi-draft",json={"project_id":p["project_id"],"openapi":doc})
        self.assertEqual(r.status_code,200,r.text)
        out=r.json();self.assertEqual(len(out["drafts"]),2)
        self.assertEqual(out["drafts"][0]["steps"][0]["path"],"/qa/orders")
        self.assertEqual(out["drafts"][1]["steps"],[])
        self.assertTrue(out["questions"])
        self.assertEqual(self.client.get("/api/v2/cases",params={"project_id":p["project_id"]}).json(),[])

    def test_money_is_strict_integer_cents(self):
        self.assertEqual(_money_cents("¥55.00"),5500)
        self.assertEqual(_money_cents("USD 1,234.56"),123456)
        with self.assertRaises(Exception): _money_cents("2 items total 33.00")
