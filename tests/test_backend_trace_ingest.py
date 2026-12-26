"""Authorized backend span collector tests. Real loopback + sandbox Chromium.
No model, target source execution by collector, or historical DATA_DIR."""
import base64
import json
import math
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from uuid import uuid4
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from shipready.api import create_app
from shipready import backend_trace_ingest as ingest
from shipready import backend_trace_sdk as sdk
from shipready.v2_cases import validate_draft,rule_digest

def new_id(prefix):return prefix+"_"+uuid4().hex

def encode(doc):
    return base64.urlsafe_b64encode(json.dumps(doc,separators=(",",":"),ensure_ascii=False).encode()).decode().rstrip("=")

def encode_raw(raw):
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")

def span(name="http.handler",kind="handler",start=0,end=12,parent=None,ident=None,status="ok"):
    return {"span_id":ident or new_id("sp"),"parent_id":parent,"name":name,"kind":kind,
            "start_offset_ms":start,"end_offset_ms":end,"status":status}

def envelope(rid,spans,truncated=False):
    return {"version":1,"request_id":rid,"spans":spans,"truncated":truncated}

class ParserTests(unittest.TestCase):
    def test_shared_protocol_and_nested_labels(self):
        self.assertEqual(dict(ingest.DEFAULT_GENERIC_SPANS),dict(sdk.DEFAULT_GENERIC_SPANS))
        for key in ("SPAN_KINDS","SPAN_STATUSES","MAX_SPANS","MAX_OFFSET_MS","MAX_HEADER_BYTES","MAX_JSON_BYTES"):
            self.assertEqual(getattr(ingest,key),getattr(sdk,key))
        rid=new_id("rq")
        root=span()
        child=span("service.orders","service",1.2,7.3,root["span_id"])
        grand=span("db.query","db",2,5,child["span_id"],status="error")
        doc=envelope(rid,[grand,root,child],True)
        self.assertEqual(ingest.decode_header([encode(doc)],rid,["service.orders"]),doc)
        self.assertEqual(ingest.decode_header([encode(envelope(rid,[]))],rid)["spans"],[])
        for val in ("http.handler","service.operation","db.query","cache.operation","task.operation"):
            self.assertTrue(ingest.is_safe_span_name(val));self.assertTrue(sdk.is_safe_span_name(val))
        for val in ("foo","db.select_secret","handler.12345","http.email","http.bad@example.com","handler.user_id","db.select 1","db.中文"):
            self.assertFalse(ingest.is_safe_span_name(val))
        with self.assertRaises(ingest.EnvelopeError):
            ingest.decode_header([encode(doc)],rid) # explicit custom label missing

    def test_malformed_duplicate_cross_request_and_oversized_are_all_rejected(self):
        rid=new_id("rq")
        root=span()
        cases=[
          ([encode(envelope(new_id("rq"),[root]))],"request_id_mismatch"),
          ([encode(envelope(rid,[root])),encode(envelope(rid,[root]))],"header_multiple"),
          (["a"*13000],"header_size"),
          ([encode_raw("x"*8300)],"header_size"),
          ([encode_raw('{"version":1,"version":1,"request_id":"'+rid+'","spans":[],"truncated":false}')],"invalid_json"),
          ([encode(envelope(rid,[{**root,"sql":"SELECT PRIVATE"}]))],"invalid_schema"),
          ([encode(envelope(rid,[root,dict(root)]))],"span_identity"),
          ([encode(envelope(rid,[span(parent=new_id("sp"))]))],"span_parent"),
          ([encode(envelope(rid,[span(name="service.unapproved")]))],"span_label"),
          ([encode(envelope(rid,[span(name="db.query",kind="handler")]))],"span_label"),
          ([encode(envelope(rid,[span(name="handler.password")]))],"span_label"),
          ([encode(envelope(rid,[span(start=-1)]))],"span_timing"),
          ([encode(envelope(rid,[span(start=True)]))],"span_timing"),
          ([encode(envelope(rid,[span(start=10,end=9)]))],"span_timing"),
          ([encode(envelope(rid,[span(end=60001)]))],"span_timing"),
          ([encode(envelope(rid,[span(end=math.inf)]))],"invalid_json"),
          ([encode(envelope(rid,[root,span(parent=root["span_id"],start=2,end=14)]))],"span_timing"),
          ([encode(envelope(rid,[span() for _ in range(33)]))],"span_limit"),
          ([encode(envelope(rid,[root]))+"="],"header_encoding"),
        ]
        a,b=new_id("sp"),new_id("sp")
        cases.append(([encode(envelope(rid,[span(ident=a,parent=b),span(ident=b,parent=a)]))],"span_parent"))
        for values,reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(ingest.EnvelopeError) as ctx:ingest.decode_header(values,rid)
                self.assertEqual(ctx.exception.reason,reason)

    def test_policy_compatibility_and_explicit_sensitive_label_rejection(self):
        from fastapi import HTTPException
        base={"project_id":"p","title":"t","requirement_refs":["R1"],"steps":[],
              "assertions":[{"kind":"visible","target":{"test_id":"label"},"expected":True}],"oracle_source":"independent",
              "trace_policy":{"synthetic":True,"paths":["/api"],"dom_values":["A"]}}
        old=validate_draft(base)
        self.assertNotIn("backend_trace",old["trace_policy"])
        new=validate_draft({**base,"trace_policy":{**base["trace_policy"],"backend_trace":True,"backend_trace_names":["service.static"]}})
        self.assertNotEqual(rule_digest(old),rule_digest(new))
        for labels in (["service.password"],["service.static","service.static"],["db.query_12345"],["db.user"],["a"*80]):
            with self.assertRaises(HTTPException):
                validate_draft({**base,"trace_policy":{**base["trace_policy"],"backend_trace":True,"backend_trace_names":labels}})

HTML=b"""<!doctype html><main><button data-testid="run">Start both</button><div data-testid="done">not-done</div>
<script>
document.querySelector('[data-testid=run]').onclick=async function(){
 document.cookie='synthetic=USER_COOKIE_NEVER_FORWARD';\x20
 const [a,b]=await Promise.all(['/api/a','/api/b'].map(path=>fetch(path,{headers:{'X-ShipReady-Trace-Request':'rq_11111111111111111111111111111111','Authorization':'USER_HEADER_NEVER_FORWARD'}})));
 const ack=await Promise.all([a.json(),b.json()]);
 document.querySelector('[data-testid=done]').textContent=ack.every(x=>x.ok)&&!a.headers.get('x-shipready-trace')&&!b.headers.get('x-shipready-trace')?'done':'bad';
};
</script></main>"""

MANY_HTML=b"""<!doctype html><button data-testid="run">Start many</button><div data-testid="done">not-done</div>
<script>document.querySelector('[data-testid=run]').onclick=async()=>{await Promise.all(Array.from({length:8},(_,i)=>fetch('/api/many?i='+i).then(r=>r.json())));document.querySelector('[data-testid=done]').textContent='done';}</script>"""

class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="shipready-backend-02-")
        self.root=Path(self.temp.name)
        self.client=TestClient(create_app(data_dir=self.root));self.client.__enter__()
        self.seen=[];self.release=threading.Event();self.slow=threading.Event();self.delay_b=threading.Event()
        self.reused=new_id("sp");host=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):
                path=urlsplit(self.path).path
                rid=self.headers.get("X-ShipReady-Trace-Request")
                host.seen.append((path,rid,self.headers.get("Cookie"),self.headers.get("Authorization")))
                if path in ("/outside","/never"):
                    self.send_response(404);self.end_headers();return
                if path=="/api/slow":
                    host.slow.set();host.release.wait(5)
                if path=="/api/a":
                    host.delay_b.wait(2);time.sleep(.15)
                if path=="/api/b":host.delay_b.set()
                body=HTML if path=="/" else MANY_HTML if path=="/many" else b'{"ok":true}'
                code=302 if path=="/api/redirect" else 200
                self.send_response(code)
                if code==302:self.send_header("Location","/never")
                self.send_header("Content-Type","text/html; charset=utf-8" if path in ("/","/many") else "application/json")
                # Intentional unsolicited trace when no platform header;
                # collector must ignore it under single/off authorization.
                claimed=rid or "rq_"+"f"*32
                root=span(ident=host.reused if path=="/api/reuse" else None)
                child=span("service.operation","service",1,8,root["span_id"])
                doc=envelope(claimed,[root,child]+([span("db.query","db",2,6,root["span_id"]) for _ in range(30)] if path=="/api/many" else []))
                if path=="/api/wrong":doc["request_id"]=new_id("rq")
                if path=="/api/unknown":doc["spans"][1]["name"]="service.not_approved"
                if path=="/api/custom":doc["spans"][1]["name"]="service.custom"
                if path=="/api/extra":doc["spans"][0]["sql"]="PRIVATE_RAW_SQL_NEVER_STORE"
                if path=="/api/truncated":doc["truncated"]=True
                if path=="/api/error":doc["spans"][1]["status"]="error"
                if path!="/api/missing":
                    val="x"*13000 if path=="/api/oversize" else encode(doc)
                    self.send_header("X-ShipReady-Trace",val)
                    if path=="/api/duplicate":self.send_header("X-ShipReady-Trace",val)
                self.send_header("Content-Length",str(len(body)))
                self.end_headers()
                try:self.wfile.write(body);self.wfile.flush()
                except OSError:pass
        self.server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        self.worker=threading.Thread(target=self.server.serve_forever,daemon=True);self.worker.start()

    def tearDown(self):
        self.release.set();self.delay_b.set();self.server.shutdown();self.server.server_close();self.worker.join(2)
        self.client.__exit__(None,None,None);self.temp.cleanup()

    def project(self,authority,prefix="/"):
        r=self.client.post("/api/v2/projects/import",json={"name":"Isolated backend trace","mode":"service",
             "service":{"base_url":f"http://127.0.0.1:{self.server.server_port}","path_prefix":prefix,
                        "allowed_methods":["GET"],"authorized":True,"backend_trace_authorized":authority}})
        self.assertIn(r.status_code,(200,201),r.text);return r.json()

    def case(self,p,path=None,enabled=False,names=None,steps=None,assertions=None):
        policy={"synthetic":True,"paths":["/api/a","/api/b","/api/slow"],"backend_trace":enabled}
        if names is not None:policy["backend_trace_names"]=names
        r=self.client.post("/api/v2/cases",json={"project_id":p["project_id"],"title":"independent synthetic",
              "requirement_refs":["R01"],"preconditions":[],
              "steps":steps if steps is not None else [{"action":"api","path":path}],
              "assertions":assertions if assertions is not None else [{"kind":"api_status","expected":200}],
              "oracle_source":"independent local service acceptance","trace_policy":policy})
        self.assertEqual(r.status_code,201,r.text);c=r.json()
        r=self.client.post(f"/api/v2/cases/{c['case_id']}/approve",json={});self.assertEqual(r.status_code,200,r.text)
        return r.json()

    def start(self,p,cases):
        r=self.client.post("/api/v2/runs",json={"project_id":p["project_id"],"revision":p["revision"],"case_ids":[c["case_id"] for c in cases]})
        self.assertEqual(r.status_code,202,r.text);return r.json()["run_id"]

    def finish(self,rid):
        for _ in range(200):
            row=self.client.get(f"/api/v2/runs/{rid}").json()
            if row["status"] not in {"QUEUED","RUNNING"}:return row
            time.sleep(.04)
        self.fail("run did not finish")

    def trace(self,rid):
        r=self.client.get(f"/api/v2/runs/{rid}/trace");self.assertEqual(r.status_code,200,r.text);return r.json()

    def test_double_opt_in_actual_header_and_no_consumption_when_off(self):
        for service_enabled,case_enabled in ((False,False),(True,False),(False,True),(True,True)):
            p=self.project(service_enabled);c=self.case(p,"/api/ok",case_enabled)
            rid=self.start(p,[c]);run=self.finish(rid);self.assertEqual(run["status"],"PASS",run)
            t=self.trace(rid);spans=[e for e in t["events"] if e["kind"]=="backend_span"]
            actually_sent=self.seen[-1][1]
            if service_enabled and case_enabled:
                self.assertRegex(actually_sent,ingest.REQUEST_ID_RE)
                self.assertEqual(len(spans),2,t)
                self.assertEqual({e["request_id"] for e in spans},{actually_sent})
                self.assertEqual(t["backend_trace_received_case_ids"],[c["case_id"]])
                self.assertTrue(all(e["basis"]=="service_reported" for e in spans))
                self.assertEqual(t["backend_trace_enabled_case_ids"],[c["case_id"]])
            else:
                self.assertIsNone(actually_sent)
                self.assertFalse(any(e["kind"].startswith("backend_") for e in t["events"]),t)
                self.assertEqual(t["backend_trace_enabled_case_ids"],[])
            self.assertNotIn("rq_"+"f"*32,json.dumps(t))

    def test_malformed_missing_truncated_redirect_cross_case_and_scope(self):
        p=self.project(True)
        specs=[("/api/ok",None,"backend_trace_received"),("/api/missing",None,"backend_trace_missing"),
               ("/api/wrong",None,"backend_trace_invalid"),("/api/unknown",None,"backend_trace_invalid"),
               ("/api/custom",["service.custom"],"backend_trace_received"),("/api/extra",None,"backend_trace_invalid"),
               ("/api/oversize",None,"backend_trace_invalid"),("/api/duplicate",None,"backend_trace_invalid"),
               ("/api/truncated",None,"backend_trace_received"),("/api/error",None,"backend_trace_received"),
               ("/api/reuse",None,"backend_trace_received"),("/api/reuse",None,"backend_trace_invalid"),
               ("/api/redirect",None,"backend_trace_missing")]
        cases=[self.case(p,path,True,names) for path,names,_ in specs]
        rid=self.start(p,cases);row=self.finish(rid);t=self.trace(rid)
        self.assertEqual(len(t["available_case_ids"]),len(cases),t)
        by_case={x["case_id"]:x for x in row["cases"]}
        for c,(path,names,marker) in zip(cases,specs):
            cid=c["case_id"];events=[e for e in t["events"] if e["case_id"]==cid]
            markers=[e for e in events if e["kind"] in {"backend_trace_received","backend_trace_invalid","backend_trace_missing"}]
            self.assertEqual([e["kind"] for e in markers],[marker],(path,events))
            spans=[e for e in events if e["kind"]=="backend_span"]
            self.assertEqual(len(spans),2 if marker=="backend_trace_received" else 0)
            self.assertEqual(by_case[cid]["status"],"BLOCKED" if path=="/api/redirect" else "PASS")
            if path=="/api/truncated":self.assertTrue(markers[0]["service_truncated"])
            if path=="/api/redirect":self.assertEqual(markers[0]["reason"],"redirect_blocked")
            if path=="/api/error":self.assertTrue(any(s["status"]=="error" for s in spans))
        self.assertNotIn("/never",[x[0] for x in self.seen])
        serialized=json.dumps(t)
        self.assertNotIn("PRIVATE_RAW_SQL",serialized)
        self.assertTrue(t["truncated"])
        # Different explicitly scoped service cannot receive a cross-path API.
        scoped=self.project(True,prefix="/api");bad=self.case(scoped,"/outside",True)
        rid2=self.start(scoped,[bad]);self.assertEqual(self.finish(rid2)["status"],"BLOCKED")
        self.assertNotIn("/outside",[x[0] for x in self.seen])
        self.assertFalse(any(e["kind"]=="backend_span" for e in self.trace(rid2)["events"]))

    def test_browser_concurrent_request_correlation_and_tamper(self):
        p=self.project(True)
        c=self.case(p,enabled=True,steps=[{"action":"open"},{"step_id":"start","action":"click","target":{"test_id":"run"}},
             {"action":"wait","target":{"test_id":"done"},"value":"done","timeout_ms":5000}],
             assertions=[{"kind":"text","target":{"test_id":"done"},"expected":"done"}])
        rid=self.start(p,[c]);run=self.finish(rid)
        if run["status"]=="BLOCKED" and os.getenv("SHIPREADY_REQUIRE_BROWSER")!="1":self.skipTest(str(run["cases"]))
        self.assertEqual(run["status"],"PASS",run)
        t=self.trace(rid);events=t["events"]
        starts=[e for e in events if e["kind"]=="request_start" and e["path"] in ("/api/a","/api/b")]
        self.assertEqual(len(starts),2,t)
        self.assertEqual(len({e["request_id"] for e in starts}),2)
        start_by_path={e["path"]:e for e in starts}
        responses=[e for e in events if e["kind"]=="backend_trace_received" and e["path"] in ("/api/a","/api/b")]
        self.assertEqual([e["path"] for e in responses],["/api/b","/api/a"],t)
        for path,rid2,cookie,auth in self.seen:
            if path not in start_by_path:continue
            self.assertEqual(rid2,start_by_path[path]["request_id"])
            self.assertNotEqual(rid2,"rq_"+"1"*32)
            self.assertIsNone(cookie);self.assertIsNone(auth)
            spans=[e for e in events if e["kind"]=="backend_span" and e["request_id"]==rid2]
            self.assertEqual(len(spans),2)
            self.assertEqual(spans[1]["parent_id"],spans[0]["span_id"])
            self.assertEqual(spans[1]["duration_ms"],7)
            self.assertTrue(all(e["step_id"]==start_by_path[path]["step_id"] for e in spans))
        self.assertNotIn("USER_HEADER_NEVER_FORWARD",json.dumps(t));self.assertNotIn("USER_COOKIE_NEVER_FORWARD",json.dumps(t))
        eid=t["evidence_ids"][0]
        item=next(e for e in run["evidence"] if e["evidence_id"]==eid)
        (self.root/"v2-evidence"/rid/item["filename"]).write_text('{"tampered":true}')
        self.assertEqual(self.trace(rid)["events"],[])
        self.assertEqual(self.client.get(f"/api/v2/runs/{rid}").json()["functional_status"],"PASS")

    def test_backend_budget_does_not_starve_real_client_request_wait(self):
        p=self.project(True)
        c=self.case(p,enabled=True,steps=[{"action":"open","path":"/many"},
             {"action":"click","target":{"test_id":"run"}},
             {"action":"wait_requests","value":{"path":"/api/many","count":8},"timeout_ms":5000},
             {"action":"wait","target":{"test_id":"done"},"value":"done","timeout_ms":5000}],
             assertions=[{"kind":"text","target":{"test_id":"done"},"expected":"done"}])
        rid=self.start(p,[c]);run=self.finish(rid)
        if run["status"]=="BLOCKED" and os.getenv("SHIPREADY_REQUIRE_BROWSER")!="1":self.skipTest(str(run["cases"]))
        self.assertEqual(run["status"],"PASS",run)
        trace=self.trace(rid)
        self.assertTrue(trace["truncated"],trace)
        completed=[e for e in trace["events"] if e["kind"]=="request_finished" and e["path"]=="/api/many"]
        self.assertEqual(len(completed),8)
        self.assertTrue(any(e["kind"]=="backend_trace_received" for e in trace["events"]))
        self.assertLess(len([e for e in trace["events"] if e["kind"]=="backend_span"]),8*32)

    def test_cancelled_request_never_fabricates_backend_spans(self):
        p=self.project(True);c=self.case(p,"/api/slow",True);rid=self.start(p,[c])
        self.assertTrue(self.slow.wait(3))
        self.client.post(f"/api/v2/runs/{rid}/cancel");self.release.set()
        for _ in range(100):
            t=self.trace(rid)
            if t["events"]:break
            time.sleep(.02)
        self.assertEqual(self.client.get(f"/api/v2/runs/{rid}").json()["status"],"CANCELLED")
        self.assertTrue(t["truncated"])
        self.assertFalse(any(e["kind"]=="backend_span" for e in t["events"]))
        marker=[e for e in t["events"] if e["kind"]=="backend_trace_missing"]
        self.assertEqual(len(marker),1,t)
        self.assertEqual(marker[0]["reason"],"request_interrupted")
        self.assertRegex(self.seen[-1][1],ingest.REQUEST_ID_RE)

if __name__=="__main__":unittest.main()
