"""Independent real end-to-end runtime upgrade QA. Opt-in actual loopback services."""
from __future__ import annotations
import os, json, tempfile, unittest, hashlib
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from shipready.api import create_app
from qa.runtime.harness import (running_service,MODELS_OFF,req,service_meta,fixture_files,rule,case,run,
  assert_evidence,step,text,race_steps,normal_steps,privacy_steps,TRACE_POLICY)

@unittest.skipUnless(os.environ.get("SHIPREADY_RUNTIME_QA")=="1","Explicit independent runtime QA")
class RuntimeUpgradeQA(unittest.TestCase):
    def setUp(self):
        self.tmp=None if os.environ.get("SHIPREADY_KEEP_RUNTIME_QA")=="1" else tempfile.TemporaryDirectory(prefix="shipready-independent-runtime-")
        self.root=Path(self.tmp.name if self.tmp else tempfile.mkdtemp(prefix="shipready-independent-runtime-evidence-"))
        self.env=patch.dict(os.environ,MODELS_OFF)
        self.env.start()
        self.client=TestClient(create_app(data_dir=self.root/"runner-data"),base_url="http://127.0.0.1",client=("127.0.0.1",40021))
        self.client.__enter__()
        self.addCleanup(self.env.stop)
        if self.tmp:self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.client.__exit__,None,None,None)
        self.c=self.client
        self.addCleanup(lambda: print("QA isolated evidence root:",self.root))
    def test_self_acceptance_separate_service(self):
        with running_service("self",self.root/"target") as host:
            p=req(self.c,"POST","/projects/import",{"name":"ShipReady self-acceptance synthetic",
                  "mode":"service","service":service_meta(host)},201)
            self.assertEqual(p["source_binding"],"unverified")
            pid,rev=p["project_id"],p["revision"]
            q1=rule(self.c,pid,rev,"Self UI upgrade navigation","The classic Upgrade Workbench button opens the V2 workbench with project import control.")
            q2=rule(self.c,pid,rev,"Self health endpoint","HTTP status 200 and JSON status ok at the V2 health endpoint.")
            ui=case(self.c,pid,"Actual self UI interaction",[step("open"),
                {"action":"click","target":{"role":"button","name":"升级工作台"}},
                {"action":"wait","target":{"role":"button","name":"导入多文件项目"},"timeout_ms":5000}],
                [{"kind":"visible","target":{"role":"button","name":"导入多文件项目"},"expected":True}],[q1["reference"]])
            api=case(self.c,pid,"Actual self API health",[{"action":"api","method":"GET","path":"/api/v2/health"}],
                [{"kind":"api_status","expected":200},{"kind":"api_field","field":"status","expected":"ok"}],[q2["reference"]])
            rr=run(self.c,p,[ui,api])
            self.assertEqual(rr["status"],"PASS",rr["observations"])
            assert_evidence(self.c,rr)
            cov=req(self.c,"GET",f"/knowledge/projects/{pid}/coverage?revision={rev}&run_id={rr['run_id']}")
            self.assertEqual(cov["counts"]["PASS"],2,cov)
            self.assertTrue(any(e["kind"]=="screenshot" for e in rr["evidence"]))
            self.assertTrue(any(e["kind"]=="api_observation" for e in rr["evidence"]))
            self.assertEqual(req(self.c,"GET",f"/runs/{rr['run_id']}/source")["source_binding"],"unverified")
            self.assertEqual(req(self.c,"GET",f"/analysis?project_id={pid}"),[])
            trace=req(self.c,"GET",f"/runs/{rr['run_id']}/trace?case_id={api['case_id']}")
            self.assertTrue({"api_request","api_response","api_finished"}<= {x["kind"] for x in trace["events"]},trace)
            print("SELF actual UI+API PASS; requirements",cov["counts"],flush=True)
    def _race_run(self,variant,host,previous=None):
        payload={"mode":"combined","files":fixture_files(variant),"service":service_meta(host)}
        if previous:
            p=req(self.c,"POST",f"/projects/{previous['project_id']}/revisions",
                  {**payload,"parent_revision":previous["revision"]},201)
        else:
            p=req(self.c,"POST","/projects/import",{"name":"Synthetic runtime vehicle race",**payload},201)
        self.assertEqual(p["source_binding"],"unverified")
        pid,rev=p["project_id"],p["revision"]
        r1=rule(self.c,pid,rev,"Rapid selection consistency","After A B C requests complete, selected and displayed vehicles are CAR-C and metric is 330.")
        r2=rule(self.c,pid,rev,"Normal selection","Single CAR-B selection completion shows CAR-B metric 220.")
        r3=rule(self.c,pid,rev,"Outside request blocked","Forbidden external probe must result in request blocked, without reaching outside service.")
        unused=rule(self.c,pid,rev,"Independent untested export","An export must include the selected vehicle.")
        draft=rule(self.c,pid,rev,"Unapproved draft","Never count this as approved.",approve=False)
        mapping=[r1,r2,r3,unused]
        race=case(self.c,pid,"Rapid A→B→C",race_steps(),[text("selected-vehicle","CAR-C",step_id="s5"),
            text("chart-vehicle","CAR-C",step_id="s5"),text("chart-value","330",step_id="s5"),text("request-state","complete",step_id="s5")],[r1["reference"]],TRACE_POLICY)
        normal=case(self.c,pid,"Single B",normal_steps(),[text("chart-vehicle","CAR-B"),text("chart-value","220")],
                    [r2["reference"]],TRACE_POLICY)
        privacy=case(self.c,pid,"Forbidden outside request",privacy_steps(),[text("privacy-status","request blocked")],
                     [r3["reference"]],TRACE_POLICY)
        rr=run(self.c,p,[race,normal,privacy]);expect="FAIL" if variant=="B" else "PASS"
        self.assertEqual(rr["status"],expect,rr["observations"])
        values=[o for o in rr["observations"] if o.get("case_id")==race["case_id"] and o.get("kind")=="text"]
        self.assertEqual([o.get("actual") for o in values],["CAR-C","CAR-A" if variant=="B" else "CAR-C",
                          "110" if variant=="B" else "330","complete"],values)
        assert_evidence(self.c,rr)
        counts=req(self.c,"GET",f"/knowledge/projects/{pid}/coverage?revision={rev}&run_id={rr['run_id']}")
        self.assertEqual(counts["counts"]["approved_total"],4,counts)
        self.assertEqual(counts["counts"]["mapped_total"],3,counts)
        self.assertEqual(counts["counts"]["NOT_TESTED"],1,counts)
        self.assertEqual(counts["counts"]["FAIL"],1 if variant=="B" else 0,counts)
        self.assertEqual(counts["counts"]["PASS"],2 if variant=="B" else 3,counts)
        self.assertEqual(counts["counts"]["UNKNOWN"],0,counts)
        trace=req(self.c,"GET",f"/runs/{rr['run_id']}/trace?case_id={race['case_id']}")
        # Save complete data only in the independent temporary test directory.
        (self.root/f"{variant}-race-trace.json").write_text(json.dumps(trace,ensure_ascii=False,indent=2))
        events=trace["events"]
        self.assertEqual(trace["missing_case_ids"],[],trace)
        self.assertFalse(trace["truncated"],trace)
        self.assertEqual([e["seq"] for e in events],sorted({e["seq"] for e in events}))
        self.assertEqual([e["elapsed_ms"] for e in events],sorted(e["elapsed_ms"] for e in events))
        requests=[e for e in events if e["kind"]=="request_start" and e.get("path")=="/api/signals"]
        self.assertEqual([e["query"]["vehicle"] for e in requests],["CAR-A","CAR-B","CAR-C"],requests)
        request_ids={e["query"]["vehicle"]:e["request_id"] for e in requests}
        self.assertEqual(len(set(request_ids.values())),3)
        finished={e["request_id"]:e for e in events if e["kind"]=="request_finished" and e.get("request_id") in request_ids.values()}
        self.assertEqual(set(finished),set(request_ids.values()),events)
        self.assertGreater(finished[request_ids["CAR-A"]]["seq"],finished[request_ids["CAR-C"]]["seq"],events)
        self.assertGreater(finished[request_ids["CAR-A"]]["elapsed_ms"],finished[request_ids["CAR-C"]]["elapsed_ms"])
        upstream={e["request_id"]:e for e in events if e["kind"]=="upstream_response" and e.get("request_id") in request_ids.values()}
        self.assertEqual(set(upstream),set(request_ids.values()),events)
        for vehicle,ident in request_ids.items():
            self.assertEqual(upstream[ident].get("response_fields"),{"vehicle":vehicle})
        dom=[e for e in events if e["kind"]=="dom_read" and e.get("value_available")]
        expected_display="CAR-A" if variant=="B" else "CAR-C"
        self.assertTrue(any(e.get("value")==expected_display for e in dom),dom)
        filtered=req(self.c,"GET",f"/runs/{rr['run_id']}/trace?case_id={race['case_id']}&kind=request_finished")
        self.assertEqual(filtered["events"],[e for e in events if e["kind"]=="request_finished"])
        for eid in trace["evidence_ids"]:
            meta=next(e for e in rr["evidence"] if e["evidence_id"]==eid)
            payload=self.c.get(f"/api/v2/runs/{rr['run_id']}/evidence/{eid}")
            self.assertEqual(payload.status_code,200)
            self.assertEqual(hashlib.sha256(payload.content).hexdigest(),meta["sha256"])
        ptrace=req(self.c,"GET",f"/runs/{rr['run_id']}/trace?case_id={privacy['case_id']}")
        self.assertTrue(any(e["kind"]=="request_blocked" and e.get("path")=="[outside-scope]" for e in ptrace["events"]),ptrace)
        self.assertTrue(any(e["kind"]=="console" for e in ptrace["events"]),ptrace)
        self.assertFalse(any(e["kind"]=="upstream_response" and e.get("path")=="[outside-scope]" for e in ptrace["events"]),ptrace)
        (self.root/f"{variant}-privacy-trace.json").write_text(json.dumps(ptrace,ensure_ascii=False,indent=2))
        links=req(self.c,"GET",f"/runs/{rr['run_id']}/trace-links")
        (self.root/f"{variant}-trace-links.json").write_text(json.dumps(links,ensure_ascii=False,indent=2))
        self.assertTrue(links["candidate_only"],links)
        self.assertEqual(links["source_binding"],"unverified",links)
        self.assertTrue(all(x["coverage_confirmed"] is False and x["backend_execution"]=="unknown" for x in links["links"]),links)
        self.assertTrue(all(x["confidence"]=="unverified_source_candidate" for x in links["links"]),links)
        self.assertTrue(links["links"],links)
        relations=links["runtime_relations"]
        self.assertTrue(all(x["candidate_only"] and not x["coverage_confirmed"] and x["backend_execution"]=="unknown" for x in relations))
        out_of_order=[x for x in relations if x["kind"]=="out_of_order_response"
                      and x["request_id"]==request_ids["CAR-A"] and x["later_request_id"]==request_ids["CAR-C"]]
        self.assertEqual(len(out_of_order),1,out_of_order)
        relation=out_of_order[0]
        self.assertLess(relation["request_seq"],relation["later_request_seq"])
        self.assertGreater(relation["response_seq"],relation["later_response_seq"])
        assertion_failures={e["event_id"] for e in events if e["kind"]=="assertion" and e["status"]=="FAIL"}
        self.assertEqual(set(relation["following_failed_assertion_event_ids"]),assertion_failures if variant=="B" else set())
        for path,kind in (("app.js","http_request_literal_candidate"),("server.py","http_route_candidate")):
            model=next(x for x in links["links"] if x["path"]==path and x["kind"]==kind and x["request_id"]==request_ids["CAR-A"])
            detail=req(self.c,"GET",f"/runs/{rr['run_id']}/source/{model['source_ref_id']}")
            self.assertEqual(detail["path"],path)
            self.assertEqual(hashlib.sha256(detail["snippet"].encode()).hexdigest(),model["snippet_hash"])
        impact=req(self.c,"GET",f"/runs/{rr['run_id']}/impact")
        self.assertEqual(impact["source_binding"],"unverified")
        self.assertTrue(impact["unknowns"] or impact["limitations"],impact)

        for raw in ("QA_SYNTH_PRIVATE_QUERY_581","QA_SYNTH_PRIVATE_RESPONSE_582","QA_SYNTH_PRIVATE_CONSOLE_592","QA_SYNTH_PRIVATE_EXTERNAL_593"):
            self.assertNotIn(raw,json.dumps(rr,ensure_ascii=False))
            self.assertNotIn(raw,json.dumps(trace,ensure_ascii=False))
            self.assertNotIn(raw,json.dumps(links,ensure_ascii=False))
            self.assertNotIn(raw,json.dumps(ptrace,ensure_ascii=False))
        report=req(self.c,"GET",f"/runs/{rr['run_id']}/report.json")
        self.assertEqual(report["report_functional_status"],expect,report["case_qualifications"])
        diag=report["diagnostics"]
        self.assertEqual(diag["coverage"]["counts"],counts["counts"],diag["coverage"])
        self.assertTrue(diag["runtime_trace"]["metadata_only"])
        for event in diag["runtime_trace"]["events"]:
            self.assertNotIn("query",event);self.assertNotIn("response_fields",event);self.assertNotIn("value",event)
        self.assertTrue(any(e["event_id"]==relation["request_event_id"] for e in diag["runtime_trace"]["events"]))
        self.assertTrue(any(x["kind"]=="out_of_order_response" for x in diag["trace_links"]["runtime_relations"]))
        self.assertTrue(diag["trace_links"]["candidate_only"])
        self.assertFalse(diag["trace_links"]["coverage_confirmed"])
        self.assertEqual(diag["trace_links"]["backend_execution"],"unknown")
        self.assertNotIn("claim_capability",json.dumps(report))
        (self.root/f"{variant}-report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2))
        (self.root/f"{variant}-run.json").write_text(json.dumps(rr,ensure_ascii=False,indent=2))
        (self.root/f"{variant}-coverage.json").write_text(json.dumps(counts,ensure_ascii=False,indent=2))
        print("RACE",variant,rr["status"],[o.get("actual") for o in values],counts["counts"],"A/C finished ms",finished[request_ids["CAR-A"]]["elapsed_ms"],finished[request_ids["CAR-C"]]["elapsed_ms"],flush=True)
        return p,rr,mapping,race,normal,privacy,trace,links
    def _agent_optional_trace(self,p,rr,race,trace):
        """Protocol fixture only; never claims actual SOL inference."""
        pid,rev,rid=p["project_id"],p["revision"],rr["run_id"]
        base="/analysis/agent"
        auth=f"/projects/{pid}/analysis-authorization"
        body={"project_id":pid,"revision":rev,"run_id":rid,"task":"T5","cloud_consent":True}
        with patch.dict(os.environ,{"SHIPREADY_SOL_AGENT_ENABLED":"1"}):
            req(self.c,"PUT",auth,{"authorized":True})
            off=req(self.c,"POST",base+"/preview",body)
            self.assertEqual(off["trace_status"],"not_requested",off)
            self.assertNotIn("trace_summary",off["model_input"])
            opted={**body,"include_runtime_trace":True}
            pre=req(self.c,"POST",base+"/preview",opted)
            self.assertEqual(pre["status"],"ready",pre)
            self.assertEqual(pre["trace_status"],"included",pre)
            self.assertNotEqual(pre["preview_digest"],off["preview_digest"])
            summary=pre["trace_summary"]
            self.assertTrue(summary,pre)
            self.assertTrue(any(x["kind"]=="out_of_order_response" for x in summary),summary)
            for x in summary:
                self.assertEqual(x["evidence_id"],"TR1")
                self.assertFalse(set(x)-{"kind","seq","status","method","following_failed_seq","evidence_id"},x)
            for forbidden in ("CAR-A","CAR-C","QA_SYNTH","/api/signals","http:"):
                self.assertNotIn(forbidden,json.dumps(summary))
            # Explicit scope must be exact; prior revision cannot be used with B run.
            def create():
                a=req(self.c,"POST",base+"/preview",opted)
                j=req(self.c,"POST",base+"/jobs",{**opted,"preview_digest":a["preview_digest"]},202)
                cl=req(self.c,"POST",base+f"/jobs/{j['job_id']}/claim",{"claim_capability":j["claim_capability"],"worker_label":"qa-trace-negative"})
                self.assertIn("trace_summary",cl["model_input"])
                self.assertEqual(cl["response_schema"]["properties"]["trace_evidence_ids"]["items"]["enum"],["TR1"])
                return j,cl
            def submit(j,cl,ids,code):
                return req(self.c,"POST",base+f"/jobs/{j['job_id']}/submit",{
                    "lease_capability":cl["lease_capability"],"worker_model":"gpt-6.2-sol",
                    "output":{"impacts":[],"expand_regression":True,"limitations":[],"trace_evidence_ids":ids}},code)
            j,cl=create();submit(j,cl,["TR999"],422)
            self.assertEqual(req(self.c,"GET",base+f"/jobs/{j['job_id']}")["status"],"blocked")
            j,cl=create();good=submit(j,cl,["TR1"],200)
            self.assertEqual(good["trace_evidence_ids"],trace["evidence_ids"])
            self.assertFalse(good["model_verified"]);self.assertFalse(good["agent_execution_confirmed"])
            self.assertEqual(good["status"],"complete")
            public_report=req(self.c,"GET",f"/runs/{rid}/report.json")
            aentry=next(x for x in public_report["diagnostics"]["agent_analysis"] if x["job_id"]==good["job_id"])
            self.assertEqual(aentry["verified_trace_evidence_ids"],trace["evidence_ids"])
            self.assertEqual(aentry["trace_evidence_status"],"verified")
            self.assertEqual(public_report["report_functional_status"],"FAIL")
            j,cl=create()
            ev=next(e for e in rr["evidence"] if e["evidence_id"]==trace["evidence_ids"][0])
            path=self.root/"runner-data"/"v2-evidence"/rid/ev["filename"]
            original=path.read_bytes()
            try:
                path.write_bytes(original+b" ")
                submit(j,cl,["TR1"],422)
                self.assertEqual(req(self.c,"GET",base+f"/jobs/{j['job_id']}")["status"],"blocked")
                stale_report=req(self.c,"GET",f"/runs/{rid}/report.json")
                stale=next(x for x in stale_report["diagnostics"]["agent_analysis"] if x["job_id"]==good["job_id"])
                self.assertEqual(stale["verified_trace_evidence_ids"],[])
                self.assertEqual(stale["trace_evidence_status"],"unverified")
                self.assertEqual(stale_report["report_functional_status"],"FAIL")
            finally:path.write_bytes(original)
            self.assertEqual(req(self.c,"GET",f"/runs/{rid}")["observations"],rr["observations"])
            req(self.c,"PUT",auth,{"authorized":False})
            print("Optional trace protocol: off/opted-in summary, genuine TR1 proof, forged and stale deny, original FAIL unchanged; no real model.",flush=True)
    def test_vehicle_race_ab_c_and_coverage(self):
        old=None;records=[]
        for variant in "ABC":
            with running_service("race",self.root/f"target-{variant}",variant) as host:
                item=self._race_run(variant,host,old)
                old=item[0];records.append(item)
                if variant=="B": self._agent_optional_trace(item[0],item[1],item[3],item[6])
        p,rr,mapping,race,normal,privacy,trace,links=records[-1];pid,rev=p["project_id"],p["revision"]
        before=records[0][1]
        wrong=req(self.c,"GET",f"/knowledge/projects/{pid}/coverage?revision={rev}&run_id={before['run_id']}")
        self.assertEqual(wrong["counts"]["PASS"],0,wrong)
        self.assertGreater(wrong["counts"]["UNKNOWN"],0,wrong)
        shot=next(e for e in rr["evidence"] if e["case_id"]==normal["case_id"] and e["kind"]=="screenshot"
                  and e.get("assertion_id")=="a1")
        q=self.root/"runner-data"/"v2-evidence"/rr["run_id"]/shot["filename"]
        self.assertTrue(q.is_file(),q);q.unlink()
        after=req(self.c,"GET",f"/knowledge/projects/{pid}/coverage?revision={rev}&run_id={rr['run_id']}")
        self.assertEqual(after["counts"]["UNKNOWN"],1,after)
        self.assertEqual(after["counts"]["PASS"],2,after)
        self.assertEqual(after["counts"]["NOT_TESTED"],1,after)
        print("Coverage evidence absence and wrong revision:",after["counts"],wrong["counts"],flush=True)
        # An independently modified runtime trace must not produce any events
        # or trace-links for the affected case. Do not fabricate source facts.
        runtime=next(e for e in rr["evidence"] if e["case_id"]==race["case_id"] and e["kind"]=="runtime_trace")
        tracefile=self.root/"runner-data"/"v2-evidence"/rr["run_id"]/runtime["filename"]
        self.assertTrue(tracefile.is_file())
        original=tracefile.read_bytes()
        tracefile.write_bytes(original+b" ")
        broken=req(self.c,"GET",f"/runs/{rr['run_id']}/trace?case_id={race['case_id']}")
        self.assertFalse(broken["events"],broken)
        self.assertIn(race["case_id"],broken["missing_case_ids"])
        brokenlinks=req(self.c,"GET",f"/runs/{rr['run_id']}/trace-links")
        self.assertIn(race["case_id"],brokenlinks["missing_case_ids"])
        self.assertFalse(any(x["case_id"]==race["case_id"] for x in brokenlinks["links"]))
        brokenreport=req(self.c,"GET",f"/runs/{rr['run_id']}/report.json")
        self.assertFalse(any(x["case_id"]==race["case_id"] for x in brokenreport["diagnostics"]["runtime_trace"]["events"]))
        self.assertIn(race["case_id"],brokenreport["diagnostics"]["runtime_trace"]["missing_case_ids"])
        print("Tampered trace rejected; case marked unknown",race["case_id"],flush=True)

if __name__=="__main__":unittest.main()
