"""API inventory coverage against genuine, isolated synthetic HTTP requests."""
from __future__ import annotations
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from fastapi.testclient import TestClient
from shipready.api import create_app


class ApiCoverageTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="shipready-api-inventory-")
        self.root=Path(self.tmp.name)
        self.client=TestClient(create_app(data_dir=self.root))
        self.client.__enter__()
        self.seen=[]
        owner=self
        class Fixture(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):
                owner.seen.append(self.path)
                if self.path=="/api/redirect":
                    self.send_response(302)
                    self.send_header("Location","/outside")
                    self.send_header("Content-Length","0")
                    self.end_headers()
                    return
                status=503 if self.path=="/api/error" else 200
                mime="application/json"
                body=b'{"value":7}'
                if self.path=="/api":
                    body=b'<!doctype html><main><div data-testid="result">waiting</div><script src="/api/asset.js"></script></main>'
                    mime="text/html; charset=utf-8"
                elif self.path=="/api/asset.js":
                    body=b"fetch('/api/fetch').then(r=>r.json()).then(j=>document.querySelector('[data-testid=result]').textContent=String(j.value));"
                    mime="text/javascript; charset=utf-8"
                self.send_response(status)
                self.send_header("Content-Type",mime)
                self.send_header("Content-Length",str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        self.server=ThreadingHTTPServer(("127.0.0.1",0),Fixture)
        self.worker=threading.Thread(target=self.server.serve_forever,daemon=True)
        self.worker.start()
        self.service={"base_url":f"http://127.0.0.1:{self.server.server_port}","path_prefix":"/api",
                      "allowed_methods":["GET"],"authorized":True}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(2)
        self.client.__exit__(None,None,None)
        self.tmp.cleanup()

    def req(self,method,path,payload=None,status=200,params=None):
        kwargs={}
        if payload is not None:kwargs["json"]=payload
        if params is not None:kwargs["params"]=params
        r=self.client.request(method,"/api/v2"+path,**kwargs)
        self.assertEqual(r.status_code,status,(method,path,r.text[:2000]))
        return r.json()

    def project(self,**options):
        return self.req("POST","/projects/import",{"name":"Synthetic inventory","mode":"service",
                        "service":{**self.service,**options}},201)

    def root_path(self,project):
        return "/knowledge/projects/"+project["project_id"]

    def manual(self,p,endpoints,**kw):
        return self.req("POST",self.root_path(p)+"/api-inventory",{
            "revision":p["revision"],"document":"Synthetic approved API draft","endpoints":endpoints,**kw},201)

    def approve(self,p,item,status=200):
        return self.req("POST",self.root_path(p)+"/api-inventory/"+item["inventory_id"]+"/approve",
                        {"version":item["version"]},status)

    def coverage(self,p,run=None,status=200):
        params={"revision":p["revision"]}
        if run:params["run_id"]=run["run_id"]
        return self.req("GET",self.root_path(p)+"/api-coverage",status=status,params=params)

    def case(self,p,path,expected):
        c=self.req("POST","/cases",{"project_id":p["project_id"],"title":"HTTP probe",
            "requirement_refs":["Synthetic HTTP semantics"],"preconditions":[],
            "steps":[{"action":"api","method":"GET","path":path}],
            "assertions":[{"kind":"api_status","expected":expected}],
            "oracle_source":"Independent synthetic service contract."},201)
        return self.req("POST",f"/cases/{c['case_id']}/approve",{"case_version":1})

    def run_cases(self,p,cases):
        queued=self.req("POST","/runs",{"project_id":p["project_id"],"revision":p["revision"],"case_ids":[c["case_id"] for c in cases]},202)
        for _ in range(200):
            r=self.req("GET","/runs/"+queued["run_id"])
            if r["status"] not in ("QUEUED","RUNNING"):return r
            time.sleep(.05)
        self.fail("Real synthetic run did not terminate")

    def test_default_off_scope_and_immutable_optin(self):
        p=self.project()
        self.assertIs(p["service"]["backend_trace_authorized"],False)
        v2=self.req("POST",f"/projects/{p['project_id']}/revisions",{"mode":"service",
                    "parent_revision":p["revision"],"service":{**self.service,"backend_trace_authorized":True}},201)
        self.assertIs(v2["service"]["backend_trace_authorized"],True)
        self.assertEqual(v2["service"]["path_prefix"],"/api")
        self.assertEqual(v2["service"]["allowed_methods"],["GET"])
        old=self.req("GET",f"/projects/{p['project_id']}/revisions/{p['revision']}")
        self.assertIs(old["service"]["backend_trace_authorized"],False)
        # Simulate a pre-upgrade record in this isolated DB. The read view
        # defaults false without rewriting its original immutable metadata.
        with sqlite3.connect(self.root/"upgrade.sqlite3") as conn:
            raw=conn.execute("SELECT metadata_json FROM v2_project_revisions WHERE project_id=? AND revision=?",
                (p["project_id"],p["revision"])).fetchone()[0]
            legacy=json.loads(raw);legacy["service"].pop("backend_trace_authorized")
            stored=json.dumps(legacy)
            conn.execute("UPDATE v2_project_revisions SET metadata_json=? WHERE project_id=? AND revision=?",
                (stored,p["project_id"],p["revision"]))
        replay=self.req("GET",f"/projects/{p['project_id']}/revisions/{p['revision']}")
        self.assertIs(replay["service"]["backend_trace_authorized"],False)
        with sqlite3.connect(self.root/"upgrade.sqlite3") as conn:
            self.assertEqual(conn.execute("SELECT metadata_json FROM v2_project_revisions WHERE project_id=? AND revision=?",
                (p["project_id"],p["revision"])).fetchone()[0],stored)
        for fields in ({"authorized":False,"backend_trace_authorized":True},
                       {"backend_trace_authorized":"true"},{"base_url":"https://example.invalid:443","backend_trace_authorized":True}):
            self.req("POST","/projects/import",{"name":"Denied","mode":"service","service":{**self.service,**fields}},422)
        self.assertEqual(self.seen,[])

    def test_openapi_only_metadata_no_requests_and_revisions(self):
        p=self.project()
        doc={"openapi":"3.1.0","servers":[{"url":"/api"}],"paths":{
            "/orders/{id}":{"get":{"operationId":"readOrder","summary":"Read synthetic order",
                "parameters":[{"in":"header","name":"Authorization","example":"SECRET_INPUT_MARKER"}],
                "responses":{"200":{"description":"ok","content":{"application/json":{"example":{"token":"SECRET_INPUT_MARKER"}}}}}}},
            "/ignored":{"$ref":"https://example.invalid/remote"},
            "/non":{"trace":{}}
        },"components":{"schemas":{"Example":{"description":"SECRET_INPUT_MARKER"}}}}
        d=self.req("POST",self.root_path(p)+"/api-inventory/import",{"revision":p["revision"],"document":"Synthetic OpenAPI","openapi":doc},201)
        self.assertEqual(d["review_state"],"draft")
        self.assertEqual(len(d["entries"]),1)
        self.assertEqual(d["entries"][0]["path_template"],"/api/orders/{id}")
        self.assertEqual(d["entries"][0]["operation_id"],"readOrder")
        self.assertNotIn("SECRET_INPUT_MARKER",json.dumps(d))
        self.assertEqual(self.coverage(p)["counts"]["approved_total"],0)
        self.approve(p,d)
        self.assertEqual(self.coverage(p)["counts"]["UNKNOWN"],1)
        with sqlite3.connect(self.root/"upgrade.sqlite3") as conn:
            rows=conn.execute("SELECT entries_json,ignored_json,document FROM v2_api_inventories").fetchall()
            self.assertNotIn("SECRET_INPUT_MARKER",str(rows))
            self.assertNotIn("https://example.invalid/remote",str(rows))
        for invalid in (
            {**doc,"servers":[{"url":"https://external.invalid"}]},
            {**doc,"servers":[{"url":"http://127.0.0.1:1"}]},
            {**doc,"paths":{"/api/{id}/../x":{"get":{}}}},
            {**doc,"paths":{"/api/{id}/x":{"get":{}},"/api/{name}/x":{"get":{}}}},
        ):
            r=self.client.post("/api/v2"+self.root_path(p)+"/api-inventory/import",
                json={"revision":p["revision"],"document":"Invalid example","openapi":invalid})
            self.assertIn(r.status_code,(409,422),r.text)
        e=self.manual(p,[{"method":"GET","path_template":"/api/orders/{other}"}])
        self.approve(p,e,409)
        edited=self.manual(p,[{"method":"GET","path_template":"/api/new"}],inventory_id=d["inventory_id"],base_version=1)
        self.assertEqual(edited["version"],2)
        self.assertEqual(self.coverage(p)["counts"]["approved_total"],1)
        self.assertEqual(self.coverage(p)["rows"][0]["path_template"],"/api/orders/{id}")
        self.approve(p,edited)
        self.assertEqual(self.coverage(p)["rows"][0]["path_template"],"/api/new")
        self.req("POST",self.root_path(p)+"/api-inventory/"+edited["inventory_id"]+"/retire",{"version":2})
        self.assertEqual(self.coverage(p)["counts"]["approved_total"],0)
        history=self.req("GET",self.root_path(p)+"/api-inventory/"+edited["inventory_id"]+"/versions")
        self.assertEqual([v["version"] for v in history],[2,1])
        self.assertEqual(self.seen,[])

    def test_actual_browser_fetch_does_not_count_assets_and_hidden_path_unknown(self):
        import os
        p=self.project()
        item=self.manual(p,[{"method":"GET","path_template":path} for path in
                             ("/api","/api/asset.js","/api/fetch","/api/untested")])
        self.approve(p,item)
        def browser_case(paths):
            definition={"project_id":p["project_id"],"title":"Real document and fetch",
                "requirement_refs":["Independent synthetic page contract"],"preconditions":[],
                "steps":[{"action":"open","path":"/api"},
                         {"action":"wait","target":{"test_id":"result"},"value":"7","timeout_ms":5000}],
                "assertions":[{"kind":"text","target":{"test_id":"result"},"expected":"7"}],
                "oracle_source":"Synthetic fixture specification; observed value must be 7."}
            if paths is not None:definition["trace_policy"]={"synthetic":True,"paths":paths}
            c=self.req("POST","/cases",definition,201)
            return self.req("POST",f"/cases/{c['case_id']}/approve",{"case_version":1})
        run=self.run_cases(p,[browser_case(["/api/asset.js","/api/fetch"])])
        if run["status"]=="BLOCKED" and os.environ.get("SHIPREADY_REQUIRE_BROWSER")!="1":
            self.skipTest("Sandboxed Chromium unavailable; no browser claim.")
        self.assertEqual(run["status"],"PASS",run)
        self.assertEqual(self.seen,["/api","/api/asset.js","/api/fetch"])
        out=self.coverage(p,run)
        rows={item["path_template"]:item for item in out["rows"]}
        self.assertEqual(rows["/api/fetch"]["status"],"OBSERVED_HTTP_SUCCESS",out)
        self.assertEqual(rows["/api/asset.js"]["status"],"NOT_TESTED",out)
        self.assertEqual(rows["/api"]["status"],"NOT_TESTED",out)
        hidden=self.run_cases(p,[browser_case(None)])
        self.assertEqual(hidden["status"],"PASS",hidden)
        self.assertEqual(self.coverage(p,hidden)["counts"]["UNKNOWN"],4)

    def test_actual_parameter_error_incomplete_ambiguity_and_trace_tamper(self):
        p=self.project()
        paths=["/api/users/{id}","/api/error","/api/redirect","/api/untested",
               "/api/items/{id}","/api/items/special","/outside"]
        item=self.manual(p,[{"method":"GET","path_template":path} for path in paths])
        self.approve(p,item)
        cases=[self.case(p,"/api/users/7",200),self.case(p,"/api/error",200),
               self.case(p,"/api/redirect",200),self.case(p,"/api/items/special",200)]
        run=self.run_cases(p,cases)
        self.assertEqual(self.seen,["/api/users/7","/api/error","/api/redirect","/api/items/special"])
        out=self.coverage(p,run)
        rows={item["path_template"]:item for item in out["rows"]}
        self.assertTrue(out["trace_available"],out)
        self.assertEqual(out["counts"],{"approved_total":7,"OBSERVED_HTTP_SUCCESS":1,"OBSERVED_HTTP_ERROR":1,
                                      "NOT_TESTED":1,"INCOMPLETE":1,"UNKNOWN":3},out)
        self.assertEqual(rows["/api/users/{id}"]["requests"][0]["path"],"/api/users/7")
        good=rows["/api/users/{id}"]["requests"][0]
        self.assertEqual(good["http_status"],200); self.assertTrue(good["completed"])
        self.assertTrue(all(ref["evidence_id"] for ref in good["trace_refs"]))
        self.assertEqual(rows["/api/error"]["requests"][0]["http_status"],503)
        self.assertFalse(rows["/api/redirect"]["requests"][0]["completed"])
        self.assertEqual(rows["/api/items/{id}"]["reason"],"AMBIGUOUS_PATH_TEMPLATE")
        self.assertEqual(rows["/api/items/special"]["reason"],"AMBIGUOUS_PATH_TEMPLATE")
        self.assertEqual(rows["/outside"]["reason"],"OUTSIDE_REGISTERED_TARGET_SCOPE")
        eid=good["trace_refs"][0]["evidence_id"]
        meta=next(i for i in run["evidence"] if i["evidence_id"]==eid)
        (self.root/"v2-evidence"/run["run_id"]/meta["filename"]).write_text('{"tampered":true}')
        updated=self.coverage(p,run)
        by_path={r["path_template"]:r for r in updated["rows"]}
        self.assertEqual(by_path["/api/users/{id}"]["status"],"UNKNOWN")
        self.assertEqual(by_path["/api/untested"]["status"],"UNKNOWN")
        self.assertEqual(by_path["/api/error"]["status"],"OBSERVED_HTTP_ERROR")
        other=self.project()
        self.coverage(other,run,409)
        rev=self.req("POST",f"/projects/{p['project_id']}/revisions",{
            "mode":"service","parent_revision":p["revision"],"service":self.service},201)
        self.assertEqual(self.coverage(rev)["counts"]["approved_total"],0)
        same=self.manual(rev,[{"method":"GET","path_template":"/api/users/{id}"}])
        self.approve(rev,same)
        self.assertEqual(self.coverage(rev,run)["rows"][0]["reason"],"RUN_REVISION_MISMATCH")


if __name__=="__main__":
    unittest.main()
