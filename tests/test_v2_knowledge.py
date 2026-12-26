"""Knowledge inventory tests, including actual authorized synthetic HTTP evidence."""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from fastapi import HTTPException
from fastapi.testclient import TestClient

from shipready.api import create_app
from shipready.v2_common import request_scope
from shipready.v2_knowledge import validate_requirement_refs


class KnowledgeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="sr-knowledge-")
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.client = TestClient(create_app(data_dir=self.directory))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__,None,None,None)

    def request(self, method, path, payload=None, status=200, params=None):
        kwargs={}
        if payload is not None:
            kwargs["json"]=payload
        if params is not None:
            kwargs["params"]=params
        res=self.client.request(method,"/api/v2"+path,**kwargs)
        self.assertEqual(res.status_code,status,(method,path,res.text[:1500]))
        return res.json()

    def static(self):
        return self.request("POST","/projects/import",{
            "name":"Synthetic knowledge","mode":"static",
            "files":[{"path":"index.html","content":"<!doctype html><p>55</p>"}]},201)

    def root(self,project):
        return "/knowledge/projects/"+project["project_id"]

    def create(self,project,**kwargs):
        body={"revision":project["revision"],"title":"Order total",
              "source":{"document":"Synthetic spec","paragraph":"L1","text":"Order total must be 5500 cents."},
              "expected":"Expected order total 5500 cents","scope":"Synthetic test orders"}
        body.update(kwargs)
        return self.request("POST",self.root(project)+"/requirements",body,201)

    def manage(self,project,rule,action,payload=None,status=200):
        if payload is None:
            payload={"requirement_version":rule["requirement_version"]}
        return self.request("POST",self.root(project)+"/requirements/"+rule["requirement_id"]+"/"+action,payload,status)

    def coverage(self,project,run=None,status=200):
        params={"revision":project["revision"]}
        if run:
            params["run_id"]=run["run_id"]
        return self.request("GET",self.root(project)+"/coverage",status=status,params=params)

    def row(self,coverage,requirement):
        return next(row for row in coverage["rows"] if row["requirement_id"]==requirement["requirement_id"])

    def case(self,project,ref,expected=5500,approved=True):
        case=self.request("POST","/cases",{
            "project_id":project["project_id"],"title":"Amount field",
            "requirement_refs":[ref],"preconditions":[],"steps":[{"action":"api","path":"/orders","method":"GET"}],
            "assertions":[{"kind":"api_field","field":"total_cents","expected":expected}],
            "oracle_source":"Independent synthetic input fixture amount."},201)
        if approved:
            self.request("POST",f"/cases/{case['case_id']}/approve",{"case_version":1})
        return case

    def run_project(self,project,cases):
        queued=self.request("POST","/runs",{"project_id":project["project_id"],"revision":project["revision"],
            "case_ids":[c["case_id"] for c in cases]},202)
        for _ in range(160):
            got=self.request("GET","/runs/"+queued["run_id"])
            if got["status"] not in ("QUEUED","RUNNING"):
                return got
            time.sleep(.05)
        self.fail("Run did not finish")

    def test_manual_approval_revision_and_retirement(self):
        p=self.static()
        draft=self.create(p,expected=None,scope=None,conflicts=["Conflicting totals"],unknowns=["Missing unit"])
        self.assertEqual(draft["review_state"],"draft")
        self.assertEqual(self.coverage(p)["counts"]["approved_total"],0)
        self.manage(p,draft,"approve",status=422)
        path=self.root(p)+"/requirements/"+draft["requirement_id"]
        self.request("POST",path+"/approve",{},422)
        version=self.manage(p,draft,"revisions",{"base_requirement_version":1,"revision":p["revision"],
            "expected":"5500 cents","scope":"Orders","conflicts":[],"unknowns":[]},201)
        self.assertEqual(version["requirement_version"],2)
        self.assertEqual(version["review_state"],"draft")
        approved=self.manage(p,version,"approve")
        self.assertEqual(approved["review_state"],"approved")
        self.assertEqual(self.coverage(p)["counts"]["NOT_TESTED"],1)
        latest=self.manage(p,approved,"revisions",{"base_requirement_version":2,"revision":p["revision"],"expected":"5600 cents"},201)
        self.assertEqual(self.coverage(p)["rows"][0]["requirement_version"],2)
        rows=self.request("GET",self.root(p)+"/requirements",params={"revision":p["revision"]})
        self.assertEqual(rows[0]["current_approved_version"],2)
        self.assertEqual(rows[0]["requirement_version"],3)
        self.manage(p,version,"revisions",{"base_requirement_version":2,"revision":p["revision"]},409)
        self.manage(p,latest,"approve")
        self.assertEqual(self.coverage(p)["rows"][0]["requirement_version"],3)
        self.manage(p,latest,"retire")
        self.assertEqual(self.coverage(p)["counts"]["approved_total"],0)
        original=self.request("GET",path,params={"requirement_version":1})
        self.assertEqual(original["conflicts"],["Conflicting totals"])
        history=self.request("GET",path+"/versions")
        self.assertEqual([item["requirement_version"] for item in history],[3,2,1])

    def test_literal_markdown_and_reference_isolation(self):
        p=self.static()
        other=self.static()
        text="First line\n\n"+chr(96)*3+"text\nnot a command\n\nsecond fenced paragraph\n"+chr(96)*3+"\n\nLast line"
        preview=self.request("POST",self.root(p)+"/paragraphs",{"revision":p["revision"],"document":"Notes.md","format":"markdown","text":text})
        self.assertEqual(len(preview["paragraphs"]),3)
        self.assertIn("not a command\n\nsecond fenced paragraph",preview["paragraphs"][1]["text"])
        self.assertEqual(preview["paragraphs"][0]["start_line"],1)
        self.assertEqual(self.request("GET",self.root(p)+"/requirements"),[])
        rule=self.create(p,source=preview["paragraphs"][0])
        with request_scope(self.directory):
            with self.assertRaises(HTTPException):
                validate_requirement_refs(p["project_id"],[rule["reference"]])
            validate_requirement_refs(p["project_id"],["R-1",{"id":"Legacy","source":"test"}])
        approved=self.manage(p,rule,"approve")
        with request_scope(self.directory):
            validate_requirement_refs(p["project_id"],[approved["reference"]])
            validate_requirement_refs(p["project_id"],[{"requirement_id":rule["requirement_id"],"requirement_version":1}])
            for project,ref in [(other,rule["reference"]),(p,rule["requirement_id"]),(p,rule["reference"]+"0")]:
                with self.assertRaises(HTTPException):
                    validate_requirement_refs(project["project_id"],[ref])
        self.request("GET",self.root(other)+"/requirements/"+rule["requirement_id"],status=404)
        self.request("POST",self.root(other)+"/requirements",{"revision":p["revision"],"title":"wrong",
            "source":{"document":"doc","paragraph":"1","text":"source"}},404)

    def test_approved_mappings_without_run_are_unknown(self):
        p=self.static()
        rule=self.manage(p,self.create(p),"approve")
        second=self.manage(p,self.create(p,title="Other rule"),"approve")
        self.case(p,rule["reference"])
        self.case(p,second["title"])  # historical free text must not bind
        self.case(p,second["reference"],approved=False)
        out=self.coverage(p)
        self.assertEqual(out["run_selection"],"NO_RUN_SELECTED")
        self.assertEqual(out["counts"],{"approved_total":2,"mapped_total":1,"PASS":0,"FAIL":0,"NOT_TESTED":1,"UNKNOWN":1})
        self.assertEqual(self.row(out,rule)["reason"],"NO_RUN_SELECTED")
        self.assertEqual(self.row(out,second)["reason"],"NO_APPROVED_CASE_MAPPING")

    def test_real_api_pass_fail_evidence_and_revision(self):
        requests=[]
        class Fixture(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_GET(self):
                requests.append(self.path)
                body=b'{"total_cents":5500}'
                self.send_response(200)
                self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        server=ThreadingHTTPServer(("127.0.0.1",0),Fixture)
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        service={"base_url":f"http://127.0.0.1:{server.server_port}","path_prefix":"/orders",
                 "allowed_methods":["GET"],"authorized":True}
        p=self.request("POST","/projects/import",{"name":"Synthetic runtime","mode":"service","service":service},201)
        good=self.manage(p,self.create(p,title="Expected correct total"),"approve")
        bad=self.manage(p,self.create(p,title="Expected alternate total",expected="5600 cents"),"approve")
        not_run=self.manage(p,self.create(p,title="Unexecuted approved rule"),"approve")
        draft=self.create(p,title="Unapproved denominator exclusion")
        c1=self.case(p,good["reference"])
        c2=self.case(p,{"requirement_id":bad["requirement_id"],"requirement_version":1},5600)
        self.case(p,not_run["reference"])
        record=self.run_project(p,[c1,c2])
        self.assertEqual(record["status"],"FAIL",record)
        self.assertEqual(requests,["/orders","/orders"])
        out=self.coverage(p,record)
        self.assertEqual(out["counts"],{"approved_total":3,"mapped_total":3,"PASS":1,"FAIL":1,"NOT_TESTED":1,"UNKNOWN":0},out)
        passed=self.row(out,good)
        self.assertEqual(passed["mapped_cases"][0]["observation_refs"][0]["status"],"PASS")
        evidence=next(item for item in record["evidence"] if item["evidence_id"]==passed["mapped_cases"][0]["observation_refs"][0]["evidence_ids"][0])
        (self.directory/"v2-evidence"/record["run_id"]/evidence["filename"]).unlink()
        self.assertEqual(self.row(self.coverage(p,record),good)["status"],"UNKNOWN")
        new=self.manage(p,good,"revisions",{"base_requirement_version":1,"revision":p["revision"],"expected":"Revised independently observed total"},201)
        self.manage(p,new,"approve")
        self.assertEqual(self.row(self.coverage(p,record),good)["reason"],"STALE_REQUIREMENT_VERSION")
        other=self.request("POST","/projects/import",{"name":"Other","mode":"service","service":service},201)
        self.coverage(other,record,409)
        rev=self.request("POST",f"/projects/{p['project_id']}/revisions",{"mode":"service","service":service,"parent_revision":p["revision"]},201)
        self.assertEqual(self.coverage(rev)["counts"]["approved_total"],0)
        copied=self.manage(p,bad,"revisions",{"base_requirement_version":1,"revision":rev["revision"]},201)
        self.manage(rev,copied,"approve")
        mismatch=self.coverage(rev,record)
        self.assertEqual(mismatch["run_selection"],"RUN_REVISION_MISMATCH")
        self.assertEqual(mismatch["counts"]["UNKNOWN"],1)


if __name__=="__main__":
    unittest.main()
