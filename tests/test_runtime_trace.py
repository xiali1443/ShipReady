"""Runtime evidence tests: actual intercepted browser and loopback requests."""
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit,parse_qs

from fastapi.testclient import TestClient
from shipready.api import create_app
from shipready.runtime_trace import TraceRun,MAX_CASE_EVENTS
from shipready.v2_cases import validate_draft,rule_digest

HTML=b"""<!doctype html><main>
<button data-testid="choose-a">Choose A</button><button data-testid="choose-b">Choose B</button>
<div data-testid="selected">none</div><div data-testid="chart">none</div><div data-testid="done">done-0</div>
<script>
let completed=0;
const selected=document.querySelector('[data-testid=selected]'),chart=document.querySelector('[data-testid=chart]');
async function choose(vehicle){
 selected.textContent=vehicle;
 const response=await fetch('/signals?vehicle='+vehicle+'&token=UNAPPROVED_SECRET_123');
 const data=await response.json();chart.textContent=data.vehicle;
 document.querySelector('[data-testid=done]').textContent='done-'+(++completed);
 console.warn('password=UNAPPROVED_LOG_123');
}
document.querySelector('[data-testid=choose-a]').onclick=()=>choose('CAR-A');
document.querySelector('[data-testid=choose-b]').onclick=()=>choose('CAR-B');
</script></main>"""

class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="shipready-runtime-02-")
        self.root=Path(self.temp.name)
        self.client=TestClient(create_app(data_dir=self.root));self.client.__enter__()
        self.release=threading.Event()
        self.slow_started=threading.Event()
        self.seen=[]
        host=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):
                parsed=urlsplit(self.path)
                if parsed.path=="/":
                    body=HTML;mime="text/html; charset=utf-8"
                elif parsed.path=="/signals":
                    vehicle=parse_qs(parsed.query).get("vehicle",["none"])[0]
                    host.seen.append(vehicle)
                    if vehicle=="CAR-A":
                        # Deliberate fixture response latency, NOT a test wait.
                        host.release.wait(2)
                        time.sleep(.15)
                    body=json.dumps({"vehicle":vehicle,"token":"UNAPPROVED_BODY_123"}).encode()
                    mime="application/json"
                elif parsed.path=="/slow":
                    host.slow_started.set();host.release.wait(4)
                    body=b"{}";mime="application/json"
                elif parsed.path=="/redirect":
                    self.send_response(302);self.send_header("Location","/outside?token=UNAPPROVED_LOCATION")
                    self.end_headers();return
                else:
                    self.send_response(404);self.end_headers();return
                self.send_response(200);self.send_header("Content-Type",mime);self.send_header("Content-Length",str(len(body)))
                self.end_headers()
                try:self.wfile.write(body);self.wfile.flush()
                except OSError:pass
                if parsed.path=="/signals" and vehicle=="CAR-B":host.release.set()
        self.server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        self.worker=threading.Thread(target=self.server.serve_forever,daemon=True);self.worker.start()

    def tearDown(self):
        self.release.set();self.server.shutdown();self.server.server_close();self.worker.join(2)
        self.client.__exit__(None,None,None);self.temp.cleanup()

    def project(self):
        r=self.client.post("/api/v2/projects/import",json={"name":"Synthetic trace service","mode":"service",
             "service":{"base_url":f"http://127.0.0.1:{self.server.server_port}","path_prefix":"/","allowed_methods":["GET"],"authorized":True}})
        self.assertIn(r.status_code,(200,201),r.text);return r.json()

    def create_case(self,p,steps,assertions,trace_policy=None):
        payload={"project_id":p["project_id"],"title":"runtime synthetic","requirement_refs":["R-independent"],
              "preconditions":[],"steps":steps,"assertions":assertions,"oracle_source":"Independent requirement: selected vehicle and chart agree."}
        if trace_policy is not None:payload["trace_policy"]=trace_policy
        res=self.client.post("/api/v2/cases",json=payload);self.assertEqual(res.status_code,201,res.text);case=res.json()
        res=self.client.post(f"/api/v2/cases/{case['case_id']}/approve",json={});self.assertEqual(res.status_code,200,res.text)
        return res.json()

    def execute(self,p,cases):
        r=self.client.post("/api/v2/runs",json={"project_id":p["project_id"],"revision":p["revision"],"case_ids":[c["case_id"] for c in cases]})
        self.assertEqual(r.status_code,202,r.text);rid=r.json()["run_id"]
        for _ in range(160):
            d=self.client.get(f"/api/v2/runs/{rid}").json()
            if d["status"] not in ("QUEUED","RUNNING"):return d
            time.sleep(.05)
        self.fail("run did not finish")

    def trace(self,run):
        r=self.client.get(f"/api/v2/runs/{run['run_id']}/trace")
        self.assertEqual(r.status_code,200,r.text);return r.json()

    def test_real_late_response_trace_and_tamper_preserves_functional_result(self):
        p=self.project()
        c=self.create_case(p,[
            {"step_id":"one","action":"open"},
            {"step_id":"old","action":"click","target":{"test_id":"choose-a"}},
            {"step_id":"new","action":"click","target":{"test_id":"choose-b"}},
            {"step_id":"requests","action":"wait_requests","value":{"path":"/signals","count":2},"timeout_ms":5000},
            {"step_id":"rendered","action":"wait","target":{"test_id":"done"},"value":"done-2","timeout_ms":5000},
            {"step_id":"read_selected","action":"observe","target":{"test_id":"selected"}},
            {"step_id":"read_chart","action":"observe","target":{"test_id":"chart"}},
        ],[
            {"assertion_id":"selected","kind":"text","target":{"test_id":"selected"},"expected":"CAR-B"},
            {"assertion_id":"chart","kind":"text","target":{"test_id":"chart"},"expected":"CAR-B"},
        ],{"synthetic":True,"paths":["/signals"],"query_values":{"vehicle":["CAR-A","CAR-B"]},
           "response_values":{"vehicle":["CAR-A","CAR-B"]},"dom_values":["CAR-A","CAR-B"]})
        run=self.execute(p,[c])
        if run["status"]=="BLOCKED" and os.getenv("SHIPREADY_REQUIRE_BROWSER")!="1":self.skipTest(str(run["cases"]))
        self.assertEqual(run["status"],"FAIL",run)
        t=self.trace(run);ev=t["events"];self.assertTrue(ev,t)
        requests=[e for e in ev if e["kind"]=="request_start" and e["path"]=="/signals"]
        self.assertEqual([e["query"]["vehicle"] for e in requests],["CAR-A","CAR-B"],requests)
        self.assertEqual([e["step_id"] for e in requests],["old","new"])
        self.assertEqual(len(set(e["request_id"] for e in requests)),2)
        responses=[e for e in ev if e["kind"]=="upstream_response" and e["path"]=="/signals"]
        self.assertEqual([e["response_fields"]["vehicle"] for e in responses],["CAR-B","CAR-A"],responses)
        self.assertEqual([e["request_id"] for e in responses],[requests[1]["request_id"],requests[0]["request_id"]])
        self.assertEqual([e["step_id"] for e in responses],["new","old"])
        self.assertTrue(all(e["duration_ms"]>=0 and e["status"]==200 for e in responses))
        finished=[e for e in ev if e["kind"]=="request_finished" and e["path"]=="/signals"]
        self.assertEqual(len(finished),2)
        dom=[e for e in ev if e["kind"]=="dom_read" and e.get("assertion_id") in {"selected","chart"}]
        self.assertEqual([(e["assertion_id"],e["value"]) for e in dom],[("selected","CAR-B"),("chart","CAR-A")])
        self.assertTrue(all(e["seq"]>responses[-1]["seq"] for e in dom))
        self.assertTrue(any(e["kind"]=="console" for e in ev))
        self.assertEqual(sorted(set(e["seq"] for e in ev)),[e["seq"] for e in ev])
        self.assertEqual(sorted(e["elapsed_ms"] for e in ev),[e["elapsed_ms"] for e in ev])
        rendered=json.dumps(t)
        for secret in ("UNAPPROVED_SECRET","UNAPPROVED_LOG","UNAPPROVED_BODY","token="):
            self.assertNotIn(secret,rendered)
        eid=t["evidence_ids"][0]
        evidence=self.client.get(f"/api/v2/runs/{run['run_id']}/evidence/{eid}")
        self.assertEqual(evidence.status_code,200)
        self.assertEqual(evidence.json()["source"],"shipready.runtime_trace.v1")
        self.assertTrue(all(e["evidence_id"]==eid and e["case_version"]==c["case_version"] for e in ev))
        item=next(e for e in run["evidence"] if e["evidence_id"]==eid)
        (self.root/"v2-evidence"/run["run_id"]/item["filename"]).write_text('{"tampered":true}')
        self.assertEqual(self.trace(run)["events"],[])
        verified=self.client.get(f"/api/v2/runs/{run['run_id']}").json()
        self.assertEqual(verified["functional_status"],"FAIL")
        self.assertEqual(self.client.get(f"/api/v2/runs/{run['run_id']}/evidence/{eid}").status_code,409)

    def test_api_trace_default_no_body_and_redirect_blocked_and_case_filter(self):
        p=self.project()
        c=self.create_case(p,[{"action":"api","path":"/signals"}],[{"kind":"api_status","expected":200}])
        d=self.create_case(p,[{"action":"api","path":"/redirect"}],[{"kind":"api_status","expected":200}])
        run=self.execute(p,[c,d]);t=self.trace(run)
        self.assertEqual(len(t["available_case_ids"]),2,t)
        self.assertEqual(len(t["evidence_ids"]),2)
        ev=t["events"];self.assertEqual(len(set(e["seq"] for e in ev)),len(ev))
        api_req=[e for e in ev if e["kind"]=="api_request"]
        self.assertEqual(len(api_req),2)
        self.assertTrue(any(e["kind"]=="redirect_blocked" and e["status"]==302 for e in ev))
        self.assertNotIn("UNAPPROVED_BODY",json.dumps(t));self.assertNotIn("UNAPPROVED_LOCATION",json.dumps(t))
        filtered=self.client.get(f"/api/v2/runs/{run['run_id']}/trace",params={"case_id":c["case_id"],"kind":"api_response"}).json()
        self.assertEqual(len(filtered["events"]),1)
        self.assertEqual(filtered["events"][0]["case_id"],c["case_id"])
        self.assertEqual(filtered["events"][0]["status"],200)

    def test_cancel_preserves_only_real_trace_prefix_and_terminal_status(self):
        p=self.project()
        c=self.create_case(p,[{"action":"api","path":"/slow"}],[{"kind":"api_status","expected":200}])
        r=self.client.post("/api/v2/runs",json={"project_id":p["project_id"],"revision":p["revision"],"case_ids":[c["case_id"]]})
        self.assertEqual(r.status_code,202,r.text);rid=r.json()["run_id"]
        self.assertTrue(self.slow_started.wait(3),"real loopback request did not start")
        cancelled=self.client.post(f"/api/v2/runs/{rid}/cancel").json()
        self.assertEqual(cancelled["status"],"CANCELLED")
        # Task cleanup can finish after the cancellation response; no
        # artificial execution or terminal state resurrection is permitted.
        for _ in range(100):
            t=self.client.get(f"/api/v2/runs/{rid}/trace").json()
            if t["events"]:break
            time.sleep(.02)
        self.release.set()
        self.assertTrue(t["events"],t)
        self.assertTrue(t["truncated"])
        self.assertTrue(any(e["kind"]=="api_request" for e in t["events"]))
        self.assertFalse(any(e["kind"]=="api_finished" for e in t["events"]))
        self.assertEqual(t["events"][-1]["status"],"INTERRUPTED")
        final=self.client.get(f"/api/v2/runs/{rid}").json()
        self.assertEqual(final["status"],"CANCELLED")
        self.assertEqual(final["functional_status"],"CANCELLED")

    def test_trace_budget_and_policy_does_not_change_legacy_digest(self):
        from fastapi import HTTPException
        base={"project_id":"project_dummy","title":"Case","requirement_refs":["R1"],"steps":[],
              "assertions":[{"kind":"visible","target":{"test_id":"label"},"expected":True}],"oracle_source":"Independent"}
        old=validate_draft(base)
        self.assertNotIn("trace_policy",old)
        new=validate_draft({**base,"trace_policy":{"synthetic":True,"paths":["/api"],"dom_values":["A"]}})
        self.assertNotEqual(rule_digest(old),rule_digest(new))
        with self.assertRaises(HTTPException):
            validate_draft({**base,"trace_policy":{"synthetic":True,"response_values":{"token":["bad"]}}})
        r=TraceRun("run_dummy",{"project_id":"project_dummy","revision":"rev_dummy","mode":"static"})
        async def fill():
            t=r.case({"case_id":"case_dummy","case_version":1})
            for _ in range(MAX_CASE_EVENTS+5):t.emit("console",summary="bounded")
            note=t.seal()
            self.assertEqual(len(note["events"]),MAX_CASE_EVENTS)
            self.assertTrue(note["truncated"])
        import asyncio;asyncio.run(fill())

if __name__=="__main__":unittest.main()
