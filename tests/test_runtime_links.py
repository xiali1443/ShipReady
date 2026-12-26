"""Runtime linking unit tests; simulated events are explicitly fixtures.

Real browser/API verification is separate. These tests cannot establish target
execution, nor do static candidate links claim it.
"""
from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from shipready.source_index import build_source_index
from shipready.runtime_links import build_trace_links, _path, _pattern, _matches


class RuntimeLinkTests(unittest.TestCase):
    def setUp(self):
        storage=TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.root=Path(storage.name)
        files={
            "api/main.py":"from fastapi import FastAPI\nfrom .routes import router\napp=FastAPI()\napp.include_router(router,prefix='/api')\n",
            "api/routes.py":"from fastapi import APIRouter\nrouter=APIRouter(prefix='/things')\n@router.get('/{item:int}')\ndef load():\n    return {}\n",
            "other.py":"from fastapi import FastAPI\napp=FastAPI()\n@app.post('/api/things/{item:int}')\ndef load():\n    return {}\n",
            "ambiguous.py":"from fastapi import FastAPI\napp=FastAPI()\n@app.get('/other/{item}')\ndef load():\n    return {}\n",
            "ui.js":"function load(v){return fetch('/api/things/17?item='+v);}\nfunction other(v){return fetch('/api/things/'+v);}\nfunction draw(v){document.getElementById('display').textContent=v;document.getElementById('unrelated').textContent='fixed';}\n",
            "index.html":"<main id='display' data-testid='output'></main><div id='unrelated'></div>",
        }
        manifest=[]
        for path,txt in files.items():
            child=self.root/path;child.parent.mkdir(exist_ok=True,parents=True)
            raw=txt.encode();child.write_bytes(raw)
            manifest.append({"path":path,"size":len(raw),"sha256":sha256(raw).hexdigest()})
        self.index=build_source_index(self.root,{"project_id":"p1","revision":"r1","source_binding":"unverified","files":manifest})
        self.case={"case_id":"c1","case_version":1,"project_id":"p1","rule_digest":"a"*64,"review_state":"approved",
                   "steps":[{"step_id":"s1","action":"select","target":{"test_id":"picker"}},{"step_id":"s2","action":"select","target":{"test_id":"picker"}}],
                   "assertions":[{"assertion_id":"a1","target":{"test_id":"output"},"kind":"text","expected":"new","step_id":"s2"}]}
        self.run={"run_id":"run1","project_id":"p1","revision":"r1","source_binding":"unverified","mode":"combined",
                  "planned_cases":[{"case_id":"c1","case_version":1,"rule_digest":"a"*64}],
                  "observations":[{"run_id":"run1","revision":"r1","case_id":"c1","case_version":1,
                    "assertion_id":"a1","target":{"test_id":"output"},"status":"FAIL","step_id":"s2",
                    "evidence_ids":["ev_obs","ev_png"],"expected":"new","actual":"old"}]}
        self.valid={"ev_trace","ev_obs","ev_png"}

    def ev(self,seq,kind,**kwargs):
        return {"event_id":"tr_"+str(seq),"seq":seq,"elapsed_ms":seq*10,"kind":kind,"case_id":"c1","case_version":1,
                "evidence_id":"ev_trace","step_id":"s1",**kwargs}

    def req(self,seq,kind,rid,step="s1",method="GET",path="/api/things/17",**extra):
        return self.ev(seq,kind,request_id=rid,source="browser",step_id=step,path=path,method=method,**extra)

    def trace(self,events):
        return {"run_id":"run1","project_id":"p1","revision":"r1","events":events,
                "evidence_ids":["ev_trace"],"missing_case_ids":[],"truncated":False}

    def events(self):
        return [
            self.req(1,"request_start","rq1",resource_type="fetch"),
            self.req(2,"upstream_start","rq1",active_step_id="s1"),
            self.req(3,"request_start","rq2",step="s2",resource_type="fetch"),
            self.req(4,"upstream_start","rq2",step="s2",active_step_id="s2"),
            self.req(5,"upstream_response","rq2",step="s2",active_step_id="s2",status=200),
            self.req(6,"request_response","rq2",step="s2",active_step_id="s2",status=200),
            self.req(7,"upstream_response","rq1",active_step_id="s2",status=200),
            self.req(8,"request_response","rq1",active_step_id="s2",status=200),
            self.ev(9,"dom_read",step_id="s2",target_type="test_id",assertion_id="a1",observation_ids=["a1"],status="FAIL"),
            self.ev(10,"assertion",step_id="s2",target_type="test_id",assertion_id="a1",observation_ids=["a1"],
                    observation_evidence_ids=["ev_obs","ev_png"],status="FAIL"),
        ]

    def test_route_query_literal_dom_and_out_of_order_real_scope(self):
        if not any(s.language=="javascript" for s in self.index.symbols.values()):
            self.skipTest("Trusted TypeScript syntax parser not installed")
        result=build_trace_links(self.index,self.run,[self.case],self.trace(self.events()),verified_evidence_ids=self.valid)
        links=result["links"]
        routes=[l for l in links if l["kind"]=="http_route_candidate"]
        self.assertTrue(routes,result)
        self.assertEqual({l["path"] for l in routes},{"api/routes.py"})
        literals=[l for l in links if l["kind"]=="http_request_literal_candidate"]
        self.assertTrue(literals,result)
        self.assertEqual({l["symbol"] for l in literals},{"load"})
        dom=[l for l in links if l["kind"]=="dom_binding_candidate"]
        self.assertTrue(dom,result)
        self.assertEqual({l["symbol"] for l in dom},{"draw"})
        self.assertTrue(all(l["line"] is None and {"ev_trace","ev_obs","ev_png"}<=set(l["evidence_ids"]) for l in dom))
        self.assertTrue(all(l["confidence"]=="unverified_source_candidate" and l["coverage_confirmed"] is False
                            and l["backend_execution"]=="unknown" for l in links))
        race=[r for r in result["runtime_relations"] if r["kind"]=="out_of_order_response"]
        self.assertEqual(len(race),1)
        self.assertEqual((race[0]["request_event_id"],race[0]["response_event_id"],race[0]["later_request_event_id"],race[0]["later_response_event_id"]),
                         ("tr_1","tr_8","tr_3","tr_6"))
        self.assertEqual(race[0]["following_failed_assertion_event_ids"],["tr_10"])
        self.assertTrue(all(r["candidate_only"] for r in result["runtime_relations"]))

    def test_fail_closed_missing_evidence_scope_and_redirect_disagreement(self):
        events=self.events()
        result=build_trace_links(self.index,self.run,[self.case],self.trace(events),verified_evidence_ids=set())
        self.assertFalse(result["links"]);self.assertFalse(result["runtime_relations"])
        changed=[{**x,"path":"/wrong"} if x["seq"]==8 else x for x in events]
        result=build_trace_links(self.index,self.run,[self.case],self.trace(changed),verified_evidence_ids=self.valid)
        self.assertFalse(any(l["request_id"]=="rq1" for l in result["links"]))
        self.assertFalse(any(r["kind"]=="out_of_order_response" for r in result["runtime_relations"]))
        result=build_trace_links(self.index,self.run,[self.case],{**self.trace(events),"revision":"other"},verified_evidence_ids=self.valid)
        self.assertFalse(result["links"]);self.assertFalse(result["runtime_relations"])
        result=build_trace_links(self.index,self.run,[self.case],self.trace(events),verified_evidence_ids={"ev_trace"})
        self.assertFalse(any(l["kind"]=="dom_binding_candidate" for l in result["links"]))
        self.assertTrue(any(r["kind"]=="out_of_order_response" for r in result["runtime_relations"]))
        self.assertFalse(any(r["following_failed_assertion_event_ids"] for r in result["runtime_relations"]))

    def test_ambiguous_route_candidates_and_explicit_binding_mismatch(self):
        text="from fastapi import FastAPI\napp=FastAPI()\n@app.get('/api/things/17')\ndef load():\n    return {}\n"
        (self.root/"conflict.py").write_text(text,encoding="utf-8")
        files=[{"path":p.relative_to(self.root).as_posix(),"size":len(p.read_bytes()),"sha256":sha256(p.read_bytes()).hexdigest()}
               for p in self.root.rglob("*") if p.is_file()]
        idx=build_source_index(self.root,{"project_id":"p1","revision":"r1","source_binding":"verified","files":files})
        run={**self.run,"source_binding":"verified"}
        result=build_trace_links(idx,run,[self.case],self.trace(self.events()),verified_evidence_ids=self.valid)
        routes=[l for l in result["links"] if l["kind"]=="http_route_candidate"]
        self.assertEqual({l["path"] for l in routes},{"api/routes.py","conflict.py"})
        self.assertTrue(all(l["confidence"]=="ambiguous_candidates" for l in routes))
        mismatch=build_trace_links(replace(idx,source_binding="mismatch"),{**run,"source_binding":"mismatch"},[self.case],
                                   self.trace(self.events()),verified_evidence_ids=self.valid)
        self.assertFalse(mismatch["links"]);self.assertTrue(mismatch["runtime_relations"])

    def test_exact_method_path_and_safe_parameters(self):
        self.assertTrue(_matches(_pattern("/a/{id:int}"),"/a/12"))
        self.assertFalse(_matches(_pattern("/a/{id:int}"),"/a/text"))
        self.assertFalse(_matches(_pattern("/a/{id:int}"),"/a/12/"))
        self.assertFalse(_matches(_pattern("/a/{id:int}"),"/prefix/a/12"))
        self.assertEqual(_path("/safe/%E4%B8%AD"),"/safe/中")
        for p in ("[path-withheld]","/a/%2f","/a/%5C","/a/%252f","/a/%2e%2e","/a/../x","/a/%GG","//a","/a?x=y","/a/%FF"):
            self.assertIsNone(_path(p),p)
        rows=[self.req(1,"request_start","rq1",method="POST",resource_type="fetch"),
              self.req(2,"upstream_response","rq1",method="POST",status=200,active_step_id="s1")]
        result=build_trace_links(self.index,self.run,[self.case],self.trace(rows),verified_evidence_ids=self.valid)
        self.assertEqual({l["path"] for l in result["links"] if l["kind"]=="http_route_candidate"},{"other.py"})
        withheld=[{**e,"path":"[path-withheld]"} for e in rows]
        result=build_trace_links(self.index,self.run,[self.case],self.trace(withheld),verified_evidence_ids=self.valid)
        self.assertFalse(result["links"]);self.assertTrue(result["runtime_relations"])


if __name__=="__main__":unittest.main()
