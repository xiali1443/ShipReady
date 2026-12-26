"""Independent end-to-end backend SDK + API inventory QA, no models or user data."""
from __future__ import annotations

import hashlib
import json
import os
import time
import unittest
from unittest.mock import patch
import httpx
from fastapi.testclient import TestClient

from shipready.api import create_app
from qa.runtime.harness import req, case, run, assert_evidence, text, race_steps, normal_steps, privacy_steps
from qa.backend_runtime.harness import (MODELS_OFF, evidence_root, run_service,
    service_registration, instrumented_files, policy, api_case, inventory, coverage_api, by_endpoint)

@unittest.skipUnless(os.environ.get("SHIPREADY_BACKEND_RUNTIME_QA")=="1",
                     "Explicit independent real backend-runtime acceptance")
class BackendRuntimeQA(unittest.TestCase):
    def setUp(self):
        self.root,self.temp=evidence_root()
        self.env=patch.dict(os.environ,MODELS_OFF)
        self.env.start()
        self.client=TestClient(create_app(data_dir=self.root/"runner-data"),base_url="http://127.0.0.1",
                               client=("127.0.0.1",40701))
        self.client.__enter__();self.c=self.client
        self.addCleanup(self.env.stop)
        if self.temp:self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.client.__exit__,None,None,None)
        self.addCleanup(lambda: print("Independent backend QA evidence:",self.root,flush=True))
    def project(self,host,name,auth=True,variant=None,previous=None,methods=("GET",)):
        body={"mode":"combined" if variant else "service","service":service_registration(host,auth,methods)}
        if variant:body["files"]=instrumented_files(variant)
        if previous:
            return req(self.c,"POST",f"/projects/{previous['project_id']}/revisions",
                       {**body,"parent_revision":previous["revision"]},201)
        return req(self.c,"POST","/projects/import",{"name":name,**body},201)
    def trace(self,r,caseid=None):
        return req(self.c,"GET",f"/runs/{r['run_id']}/trace"+(f"?case_id={caseid}" if caseid else ""))
    def report(self,r):
        return req(self.c,"GET",f"/runs/{r['run_id']}/report.json")
    def assert_trace_sha(self,r,trace):
        for eid in trace["evidence_ids"]:
            entry=next(e for e in r["evidence"] if e["evidence_id"]==eid)
            response=self.c.get(f"/api/v2/runs/{r['run_id']}/evidence/{eid}")
            self.assertEqual(response.status_code,200)
            self.assertEqual(hashlib.sha256(response.content).hexdigest(),entry["sha256"])
    def assert_no_marker_leak(self,*objects):
        raw=json.dumps(objects,ensure_ascii=False)
        for marker in ("QA_SYNTH_PRIVATE_QUERY_581","QA_SYNTH_PRIVATE_RESPONSE_582",
                       "QA_SYNTH_FORBIDDEN_HEADER_MARKER_187","QA_SYNTH_FORBIDDEN_LABEL_188",
                       "QA_SYNTH_FORBIDDEN_STATUS_189"):
            self.assertNotIn(marker,raw)

    def test_real_instrumented_vehicle_abc_and_inventory(self):
        old=None;history=[]
        for variant in "ABC":
            with run_service("instrumented",self.root/f"target-{variant}",variant) as host:
                p=self.project(host,"Instrumented synthetic vehicle race",variant=variant,previous=old)
                old=p;pid=p["project_id"]
                self.assertEqual(p["source_binding"],"unverified")
                inv=inventory(self.c,p,[{"method":"GET","path_template":"/api/signals"},
                    {"method":"GET","path_template":"/api/error"},
                    {"method":"GET","path_template":"/api/unseen"}])
                pol=policy(paths=("/api/signals","/api/error"))
                race=case(self.c,pid,"Active C and latest reading",race_steps(),[
                     text("selected-vehicle","CAR-C",step_id="s5"),text("chart-vehicle","CAR-C",step_id="s5"),
                     text("chart-value","330",step_id="s5")],["Independent latest vehicle contract"],pol)
                normal=case(self.c,pid,"Normal B",normal_steps(),[text("chart-vehicle","CAR-B"),text("chart-value","220")],
                            ["Independent B=220"],pol)
                error=api_case(self.c,pid,"Deliberate HTTP error is expected","/api/error",503,policy_value=pol)
                rr=run(self.c,p,[race,normal,error])
                expected="FAIL" if variant=="B" else "PASS"
                self.assertEqual(rr["status"],expected,rr["observations"])
                observations=[o["actual"] for o in rr["observations"] if o.get("case_id")==race["case_id"] and o["kind"]=="text"]
                self.assertEqual(observations,["CAR-C","CAR-A" if variant=="B" else "CAR-C","110" if variant=="B" else "330"])
                assert_evidence(self.c,rr)
                trace=self.trace(rr,race["case_id"]);self.assert_trace_sha(rr,trace)
                self.assertEqual(trace["backend_trace_received_case_ids"],[race["case_id"]],trace)
                self.assertFalse(trace["backend_trace_invalid_case_ids"],trace)
                starts=[e for e in trace["events"] if e["kind"]=="request_start" and e.get("path")=="/api/signals"]
                self.assertEqual([e["query"]["vehicle"] for e in starts],["CAR-A","CAR-B","CAR-C"])
                ids={e["query"]["vehicle"]:e["request_id"] for e in starts}
                self.assertEqual(len(set(ids.values())),3)
                finish={e["request_id"]:e for e in trace["events"] if e["kind"]=="request_finished" and e["request_id"] in ids.values()}
                self.assertGreater(finish[ids["CAR-A"]]["seq"],finish[ids["CAR-C"]]["seq"])
                all_spans=[e for e in trace["events"] if e["kind"]=="backend_span" and e["request_id"] in ids.values()]
                self.assertEqual(len(all_spans),9,all_spans)
                self.assertEqual(len({s["span_id"] for s in all_spans}),9,all_spans)
                for start in starts:
                    reqid=start["request_id"]
                    spans=[e for e in all_spans if e["request_id"]==reqid]
                    self.assertEqual({e["name"] for e in spans},{"http.handler","service.operation","db.query"})
                    self.assertTrue(all(e["basis"]=="service_reported" and e["status"]=="ok" and
                        e["step_id"]==start["step_id"] and e["case_id"]==race["case_id"] for e in spans))
                    handler=next(e for e in spans if e["span_kind"]=="handler")
                    service=next(e for e in spans if e["span_kind"]=="service")
                    db=next(e for e in spans if e["span_kind"]=="db")
                    self.assertIsNone(handler["parent_id"])
                    self.assertEqual(service["parent_id"],handler["span_id"])
                    self.assertEqual(db["parent_id"],service["span_id"])
                    self.assertLessEqual(handler["start_offset_ms"],service["start_offset_ms"])
                    self.assertLessEqual(service["start_offset_ms"],db["start_offset_ms"])
                    self.assertGreaterEqual(handler["end_offset_ms"],service["end_offset_ms"])
                    self.assertGreaterEqual(service["end_offset_ms"],db["end_offset_ms"])
                error_trace=self.trace(rr,error["case_id"])
                self.assertTrue(any(e["kind"]=="backend_span" and e["status"]=="error" and
                                    e["span_kind"]=="handler" for e in error_trace["events"]),error_trace)
                self.assertTrue(any(o["case_id"]==error["case_id"] and o["kind"]=="api_status" and o["status"]=="PASS" and o["actual"]==503
                                    for o in rr["observations"]),rr)
                cov=coverage_api(self.c,p,rr);states=by_endpoint(cov)
                self.assertEqual(cov["counts"]["approved_total"],3,cov)
                self.assertEqual(states[("GET","/api/signals")],"OBSERVED_HTTP_SUCCESS",cov)
                self.assertEqual(states[("GET","/api/error")],"OBSERVED_HTTP_ERROR",cov)
                self.assertEqual(states[("GET","/api/unseen")],"NOT_TESTED",cov)
                links=req(self.c,"GET",f"/runs/{rr['run_id']}/trace-links")
                self.assertEqual(links["source_binding"],"unverified")
                self.assertTrue(all(x.get("coverage_confirmed") is False and x.get("backend_execution")=="unknown" for x in links["links"]))
                backend_links=[x for x in links["runtime_relations"] if x["kind"]=="service_reported_span"]
                self.assertEqual(len(backend_links),13,links["backend_observation"])
                self.assertTrue(all(x["source_ref_id"] is None and x["coverage_confirmed"] is False and
                                    x["backend_execution"]=="service_reported_not_independently_verified" for x in backend_links))
                raced_links=[x for x in backend_links if x["case_id"]==race["case_id"]]
                self.assertEqual({x["span_id"] for x in raced_links},{x["span_id"] for x in all_spans})
                self.assertEqual(links["backend_observation"]["linked_span_count"],13)
                report=self.report(rr);self.assertEqual(report["report_functional_status"],expected)
                diag=report["diagnostics"]
                self.assertEqual(diag["api_coverage"]["counts"],cov["counts"],diag)
                self.assertFalse(diag["api_coverage"]["business_verdict_inferred"])
                self.assertFalse(any(e["kind"].startswith("backend_") for e in diag["runtime_trace"]["events"]))
                bt=diag["backend_trace"]
                self.assertFalse(bt["coverage_confirmed"])
                self.assertFalse(bt["independently_verified_execution"])
                self.assertEqual(bt["backend_execution"],"unknown")
                report_spans=[e for e in bt["events"] if e["kind"]=="backend_span"]
                self.assertEqual(len(report_spans),13,bt)
                for e in report_spans:
                    self.assertEqual(e["basis"],"service_reported")
                    self.assertFalse(e["independently_verified_execution"])
                    self.assertFalse(e["coverage_confirmed"])
                    self.assertFalse(set(e)&{"query","response_fields","value","headers","body","raw_header"})
                report_backend_links=[x for x in diag["trace_links"]["runtime_relations"] if x["kind"]=="service_reported_span"]
                self.assertEqual(len(report_backend_links),13)
                self.assertTrue(all(x.get("source_ref_id") is None and x["backend_execution"]=="service_reported_not_independently_verified" and x["coverage_confirmed"] is False for x in report_backend_links))


                self.assert_no_marker_leak(trace,error_trace,cov,links,report)
                for name,value in (("run",rr),("race-trace",trace),("error-trace",error_trace),("coverage",cov),("report",report),("links",links)):
                    (self.root/f"{variant}-{name}.json").write_text(json.dumps(value,ensure_ascii=False,indent=2))
                print("Backend A/B/C",variant,rr["status"],observations,"span count",len(all_spans),
                      "A/C completion",finish[ids["CAR-A"]]["elapsed_ms"],finish[ids["CAR-C"]]["elapsed_ms"],"inventory",cov["counts"],flush=True)
                history.append((p,rr,race,normal,error,trace,cov))
        p,rr,race,normal,error,trace,cov=history[-1]
        stale=coverage_api(self.c,p,history[0][1]);self.assertEqual(stale["counts"]["UNKNOWN"],3,stale)
        # Replacing a case trace is not allowed to create either true backend spans or HTTP coverage.
        entry=next(x for x in rr["evidence"] if x["evidence_id"]==trace["evidence_ids"][0])
        f=self.root/"runner-data"/"v2-evidence"/rr["run_id"]/entry["filename"]
        oldbytes=f.read_bytes();f.write_bytes(oldbytes+b" ")
        damaged=self.trace(rr,race["case_id"]);self.assertEqual(damaged["events"],[])
        self.assertIn(race["case_id"],damaged["missing_case_ids"])
        self.assertNotIn(race["case_id"],damaged["backend_trace_received_case_ids"])
        # The normal B case still supplies independently verified HTTP success for /api/signals.
        damagedcov=coverage_api(self.c,p,rr)
        self.assertEqual(by_endpoint(damagedcov)[("GET","/api/signals")],"OBSERVED_HTTP_SUCCESS")
        self.assertEqual(req(self.c,"GET",f"/runs/{rr['run_id']}")["functional_status"],"PASS")
        brokenreport=self.report(rr)["diagnostics"]
        self.assertFalse(any(e["case_id"]==race["case_id"] for e in brokenreport["runtime_trace"]["events"]))
        self.assertFalse(any(e["case_id"]==race["case_id"] for e in brokenreport["backend_trace"]["events"]))
        broken_links=req(self.c,"GET",f"/runs/{rr['run_id']}/trace-links")
        self.assertFalse(any(x.get("case_id")==race["case_id"] for x in broken_links["runtime_relations"]))
        self.assertEqual(broken_links["backend_observation"]["linked_span_count"],4)

        f.write_bytes(oldbytes)
        print("Damaged backend trace disallowed; independent normal request retained; functional verdict unchanged.",flush=True)

    def test_double_optin_and_adversarial_headers(self):
        with run_service("instrumented",self.root/"target-optin","A") as host:
            for registry,approved in ((False,False),(False,True),(True,False),(True,True)):
                p=self.project(host,f"Opt-in fixture {registry}-{approved}",auth=registry)
                c=api_case(self.c,p["project_id"],"Header actually received","/api/probe",200,
                        [{"kind":"api_field","field":"received","expected":registry and approved}],
                        policy_value=policy(approved,("/api/probe",)))
                rr=run(self.c,p,[c]);self.assertEqual(rr["status"],"PASS",rr["observations"])
                tr=self.trace(rr,c["case_id"]);self.assert_trace_sha(rr,tr)
                spans=[e for e in tr["events"] if e["kind"]=="backend_span"]
                self.assertEqual(bool(spans),registry and approved,tr)
                self.assertEqual(bool(tr["backend_trace_enabled_case_ids"]),registry and approved,tr)
                if registry and approved:
                    self.assertEqual(len(spans),1)
                    self.assertEqual(tr["backend_trace_received_case_ids"],[c["case_id"]])
                else:self.assertFalse(any(e["kind"].startswith("backend_trace_") for e in tr["events"]),tr)
                print("Opt-in registry/case:",registry,approved,"actual header received",registry and approved,"spans",len(spans),flush=True)
        with run_service("bare",self.root/"target-uninstrumented","A") as host:
            p=self.project(host,"Uninstrumented service",auth=True)
            c=api_case(self.c,p["project_id"],"Bare health expected","/health",policy_value=policy(True,("/health",)))
            rr=run(self.c,p,[c]);self.assertEqual(rr["status"],"PASS")
            tr=self.trace(rr,c["case_id"])
            self.assertEqual(tr["backend_trace_missing_case_ids"],[c["case_id"]])
            self.assertFalse(any(e["kind"]=="backend_span" for e in tr["events"]))
        with run_service("adversary",self.root/"target-adversary") as host:
            p=self.project(host,"Synthetic malformed headers",auth=True)
            names=["missing","wrong-id","leak","oversize","too-many","bad-parent","duplicate","bad-name","bad-offset","bad-status","redirect","truncated"]
            inv=inventory(self.c,p,[{"method":"GET","path_template":"/api/"+name} for name in names])
            cases=[]
            for name in names:
                path="/api/"+name
                c=api_case(self.c,p["project_id"],"Adversarial "+name,path,307 if name=="redirect" else 200,
                           policy_value=policy(True,(path,)))
                cases.append(c)
            rr=run(self.c,p,cases)
            status={x["case_id"]:x["status"] for x in rr["cases"]}
            for name,c in zip(names,cases):
                tr=self.trace(rr,c["case_id"])
                if name=="truncated":
                    self.assertEqual(status[c["case_id"]],"PASS")
                    self.assertIn(c["case_id"],tr["backend_trace_received_case_ids"])
                    self.assertTrue(any(e["kind"]=="backend_trace_received" and e.get("service_truncated") is True for e in tr["events"]),tr)
                    self.assertEqual(len([e for e in tr["events"] if e["kind"]=="backend_span"]),1)
                    print("Valid service-reported partial trace retained as truncated, not full observation",flush=True)
                    continue
                self.assertFalse(any(e["kind"]=="backend_span" for e in tr["events"]),tr)
                if name in ("missing","redirect"):
                    self.assertIn(c["case_id"],tr["backend_trace_missing_case_ids"],tr)
                    if name=="redirect":self.assertNotEqual(status[c["case_id"]],"PASS")
                    else:self.assertEqual(status[c["case_id"]],"PASS")
                else:
                    self.assertIn(c["case_id"],tr["backend_trace_invalid_case_ids"],tr)
                    self.assertEqual(status[c["case_id"]],"PASS",status)
                self.assert_no_marker_leak(tr)
                marker=[x for x in tr["events"] if x["kind"] in {"backend_trace_invalid","backend_trace_missing"}]
                print("Invalid trace fixture",name,status[c["case_id"]],[(x["kind"],x.get("reason")) for x in marker],flush=True)
            cov=coverage_api(self.c,p,rr);self.assertEqual(cov["counts"]["approved_total"],len(names),cov)
            self.assertEqual(by_endpoint(cov)[("GET","/api/redirect")],"INCOMPLETE",cov)
            # Cancel a genuinely started authorized request before its response.
            hold=api_case(self.c,p["project_id"],"Cancel actual delayed request","/api/hold",policy_value=policy(True,("/api/hold",)))
            started=req(self.c,"POST","/runs",{"project_id":p["project_id"],"revision":p["revision"],
                         "case_ids":[hold["case_id"]]},202);rid=started["run_id"]
            deadline=time.monotonic()+5
            with httpx.Client(timeout=.5,trust_env=False) as h:
                while time.monotonic()<deadline:
                    if h.get(host+"/health").json()["hold_started"]>0:break
                    time.sleep(.05)
                else:self.fail("The request did not actually begin")
            req(self.c,"POST",f"/runs/{rid}/cancel")
            deadline=time.monotonic()+15
            while time.monotonic()<deadline:
                stopped=req(self.c,"GET",f"/runs/{rid}")
                if stopped["status"] not in ("QUEUED","RUNNING"):break
                time.sleep(.05)
            self.assertEqual(stopped["status"],"CANCELLED",stopped)
            st=self.trace(stopped,hold["case_id"])
            self.assertFalse(any(e["kind"]=="backend_span" for e in st["events"]))
            self.assertTrue(hold["case_id"] in st["missing_case_ids"] or
                            hold["case_id"] in st["backend_trace_missing_case_ids"],st)
            print("Actual pending request cancelled; no fabricated backend spans",flush=True)

    def test_api_inventory_blocked_and_truncated_client_trace(self):
        from shipready import runtime_trace
        with run_service("instrumented",self.root/"target-blocked","A") as host:
            p=self.project(host,"Actual blocked/CSP inventory",auth=True,variant="A")
            inv=inventory(self.c,p,[{"method":"POST","path_template":"/api/signals"},
                         {"method":"GET","path_template":"/api/signals"},
                         {"method":"GET","path_template":"/api/unseen"}])
            check=case(self.c,p["project_id"],"External CSP and forbidden same origin POST",privacy_steps(),
                       [text("privacy-status","request blocked")],["Independent authorized GET only"],
                       policy(paths=("/api/signals",),dom_values=["request blocked"]))
            rr=run(self.c,p,[check]);self.assertEqual(rr["status"],"PASS")
            tr=self.trace(rr,check["case_id"])
            self.assertTrue(any(e["kind"]=="request_blocked" and e.get("method")=="POST" for e in tr["events"]),tr)
            self.assertFalse(any(e["kind"]=="upstream_response" and e.get("method")=="POST" for e in tr["events"]),tr)
            self.assertFalse(any(e["kind"]=="backend_span" for e in tr["events"] if e.get("method")=="POST"),tr)
            cov=coverage_api(self.c,p,rr)
            self.assertEqual(cov["counts"]["OBSERVED_HTTP_SUCCESS"],0,cov)
            self.assertEqual(cov["counts"]["OBSERVED_HTTP_ERROR"],0,cov)
            self.assertIn(by_endpoint(cov)[("POST","/api/signals")],("UNKNOWN","INCOMPLETE"),cov)
            self.assert_no_marker_leak(tr,cov,self.report(rr))
            # On a fresh separate run, force the client collector's real
            # budget to stop before a complete HTTP response. Coverage is
            # conservative and the measured functional API result stays PASS.
            fresh=self.project(host,"Actual client trace budget truncation",auth=False)
            inventory(self.c,fresh,[{"method":"GET","path_template":"/health"},
                                   {"method":"GET","path_template":"/api/unseen"}])
            ac=api_case(self.c,fresh["project_id"],"Health under small trace budget","/health",
                        policy_value=policy(False,("/health",)))
            with patch.object(runtime_trace,"MAX_CASE_EVENTS",4):
                partial=run(self.c,fresh,[ac])
            self.assertEqual(partial["status"],"PASS",partial)
            reduced=self.trace(partial,ac["case_id"])
            self.assertTrue(reduced["truncated"],reduced)
            c2=coverage_api(self.c,fresh,partial)
            self.assertEqual(c2["counts"]["OBSERVED_HTTP_SUCCESS"],0,c2)
            self.assertEqual(by_endpoint(c2)[("GET","/api/unseen")],"UNKNOWN",c2)
            print("Actual forbidden browser POST/CSP never credit HTTP coverage; actual truncated client trace yields conservative inventory",cov["counts"],c2["counts"],flush=True)

    def test_api_inventory_openapi_and_parameter_ambiguity(self):
        with run_service("self",self.root/"self") as host:
            p=self.project(host,"Actual authorized ShipReady OpenAPI target",auth=False)
            with httpx.Client(timeout=4,trust_env=False) as h:
                spec=h.get(host+"/openapi.json").json()
            names=["/api/v2/health","/api/health","/api/v2/projects"]
            self.assertTrue(all(n in spec["paths"] and "get" in spec["paths"][n] for n in names),list(spec["paths"]))
            # Deliberate bounded subset of the actual OpenAPI document; not an
            # assertion that the entire service surface has been registered.
            selected={"openapi":spec["openapi"],"info":spec["info"],
                      "paths":{n:{"get":spec["paths"][n]["get"]} for n in names}}
            base=f"/knowledge/projects/{p['project_id']}"
            inv=req(self.c,"POST",base+"/api-inventory/import",
                    {"revision":p["revision"],"document":"Actual authorized self OpenAPI selected endpoints","openapi":selected},201)
            c=api_case(self.c,p["project_id"],"Real self HTTP health","/api/v2/health",200,
                       [{"kind":"api_field","field":"status","expected":"ok"}])
            rr=run(self.c,p,[c]);self.assertEqual(rr["status"],"PASS")
            draft=coverage_api(self.c,p,rr);self.assertEqual(draft["counts"]["approved_total"],0)
            req(self.c,"POST",base+f"/api-inventory/{inv['inventory_id']}/approve",{"version":inv["version"]})
            cov=coverage_api(self.c,p,rr)
            self.assertEqual(cov["counts"]["approved_total"],3,cov)
            self.assertEqual(by_endpoint(cov),{("GET","/api/v2/health"):"OBSERVED_HTTP_SUCCESS",
                            ("GET","/api/health"):"NOT_TESTED",("GET","/api/v2/projects"):"NOT_TESTED"})
            print("Actual self OpenAPI subset, approved inventory and observed/unobserved endpoints",cov["counts"],flush=True)
        with run_service("instrumented",self.root/"target-items","A") as host:
            p2=self.project(host,"Manual synthetic parameter paths",auth=True)
            endpoints=[{"method":"GET","path_template":"/api/items/{item}/meta"},
                       {"method":"GET","path_template":"/api/items/{item}"},
                       {"method":"GET","path_template":"/api/{category}/ITEM-1"},
                       {"method":"GET","path_template":"/api/unseen"}]
            req(self.c,"POST",f"/knowledge/projects/{p2['project_id']}/api-inventory",{
                "revision":p2["revision"],"document":"Equivalent duplicate must be rejected",
                "endpoints":[{"method":"GET","path_template":"/api/items/{item}"},{"method":"GET","path_template":"/api/items/{another}"}]},code=409)
            inv=inventory(self.c,p2,endpoints)
            paths=["/api/items/ITEM-1/meta","/api/items/ITEM-1"]
            cases=[api_case(self.c,p2["project_id"],path,path,policy_value=policy(True,(path,))) for path in paths]
            rr2=run(self.c,p2,cases);self.assertEqual(rr2["status"],"PASS")
            cov=coverage_api(self.c,p2,rr2);states=by_endpoint(cov)
            self.assertEqual(states[("GET","/api/items/{item}/meta")],"OBSERVED_HTTP_SUCCESS",cov)
            self.assertEqual(states[("GET","/api/items/{item}")],"UNKNOWN",cov)
            self.assertEqual(states[("GET","/api/{category}/ITEM-1")],"UNKNOWN",cov)
            self.assertEqual(states[("GET","/api/unseen")],"NOT_TESTED",cov)
            req(self.c,"GET",f"/knowledge/projects/{p['project_id']}/api-coverage?revision={p['revision']}&run_id={rr2['run_id']}",code=409)
            # The only trace of a parameter endpoint is damaged: no invented observation.
            tr=self.trace(rr2,cases[0]["case_id"])
            entry=next(e for e in rr2["evidence"] if e["evidence_id"]==tr["evidence_ids"][0])
            file=self.root/"runner-data"/"v2-evidence"/rr2["run_id"]/entry["filename"]
            file.write_bytes(file.read_bytes()+b" ")
            damaged=coverage_api(self.c,p2,rr2)
            self.assertEqual(by_endpoint(damaged)[("GET","/api/items/{item}/meta")],"UNKNOWN",damaged)
            print("Manual inventory parameter, overlap ambiguity, cross-project rejection and missing evidence",cov["counts"],damaged["counts"],flush=True)

if __name__=="__main__":unittest.main()
