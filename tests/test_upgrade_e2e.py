"""G01-G13 independent upgraded HTTP contract tests (real Chromium).

Run explicitly with SHIPREADY_UPGRADE_QA=1 after all v2 routers are mounted.
No production var, external URL, or existing user's model is contacted.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch
import asyncio

from fastapi.testclient import TestClient
from qa.upgrade.scenarios import PUBLIC, ORACLE, files, base64_zip, case_definitions, blind_scenario, step, assertion

ACTIVE = {"QUEUED", "RUNNING"}
PREFIX = "/api/v2"


def file_list(source):
    return [{"path": path, "content_base64": base64.b64encode(data).decode("ascii")} for path, data in sorted(source.items())]


def all_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values(): yield from all_dicts(child)
    elif isinstance(value, list):
        for child in value: yield from all_dicts(child)


@unittest.skipUnless(os.environ.get("SHIPREADY_UPGRADE_QA") == "1", "Explicit integrated v2 run required; not an acceptance pass")
class UpgradeE2E(unittest.TestCase):
    def setUp(self):
        from shipready.api import create_app
        self.data = Path(tempfile.mkdtemp(prefix="shipready-qa-v2-"))
        self.env = patch.dict(os.environ, {"SHIPREADY_DATA_DIR": str(self.data), "SHIPREADY_LIVE_ENABLED": "0", "SHIPREADY_REQUIRE_BROWSER":"1"})
        self.env.start(); self.addCleanup(self.env.stop)
        self.client = TestClient(create_app(data_dir=self.data)); self.client.__enter__(); self.addCleanup(self._close_client)
        print(f"\nQA isolated data: {self.data}")

    def _close_client(self):
        self.client.__exit__(None,None,None)

    def req(self, method, path, payload=None, *, status=200):
        r = self.client.request(method, PREFIX + path, **({"json":payload} if payload is not None else {}))
        self.assertIn(r.status_code, [status] if isinstance(status,int) else status, (method,path,r.status_code,r.text[:900]))
        return r.json()

    def create_project(self, source, name="合成订单", mode="static", **options):
        return self.req("POST","/projects/import",{"name":name,"mode":mode,**({"entry":"index.html"} if mode=="static" else {}),"files":file_list(source),**options},status=201)

    def add_revision(self, project_id, parent, source):
        result=self.req("POST",f"/projects/{project_id}/revisions",{"mode":"static","entry":"index.html","parent_revision":parent,"files":file_list(source)},status=201)
        self.assertEqual(result["parent_revision"],parent)
        self.assertNotEqual(result["revision"],parent)
        return result

    def create_cases(self, project_id, **kwargs):
        definitions=case_definitions(project_id,**kwargs)
        cases={}
        for key,definition in definitions.items():
            created=self.req("POST","/cases",definition,status=201)
            self.assertEqual(created["review_state"],"draft")
            case_id=created["case_id"]
            approved=self.req("POST",f"/cases/{case_id}/approve",{})
            self.assertEqual(approved["review_state"],"approved")
            self.assertEqual(approved["rule_digest"],created["rule_digest"])
            cases[key]=approved
        return cases

    def run_revision(self, project_id, revision, case_ids):
        queued=self.req("POST","/runs",{"project_id":project_id,"revision":revision,"case_ids":list(case_ids)},status=202)
        run_id=queued["run_id"]
        return self.wait_v2(run_id)

    def wait_v2(self, run_id, deadline=100):
        end=time.monotonic()+deadline
        while time.monotonic()<end:
            run=self.req("GET",f"/runs/{run_id}")
            if run["functional_status"] not in ACTIVE:
                self.assertEqual(run["run_id"],run_id)
                return run
            time.sleep(.12)
        self.fail(f"Run {run_id} did not settle before deadline")

    def obs(self, run, case_id):
        selected=[row for row in run["observations"] if row["case_id"]==case_id and row["kind"]!="step"]
        self.assertTrue(selected, (run["run_id"],case_id,"missing observations"))
        return selected

    def check_result(self, run, cases, expected, actual):
        for name in ("dashboard","preview"):
            row=self.obs(run,cases[name]["case_id"])[0]
            self.assertEqual(row["expected"],expected,row)
            self.assertEqual(row["actual"],actual,row)
            self.assertEqual(row["difference_cents"],actual-expected,row)
            self.assertEqual(row["status"],"PASS" if actual==expected else "FAIL",row)
            self.assertTrue(row["evidence_ids"],row)
        for name in ("persistence","duplicate","csv","mobile"):
            rows=self.obs(run,cases[name]["case_id"])
            self.assertTrue(all(row["status"]=="PASS" and row["evidence_ids"] for row in rows), rows)

    def assert_comparison(self, baseline, current, cases, expected):
        result=self.req("GET",f"/runs/{current['run_id']}/compare?baseline_run_id={baseline['run_id']}")
        for name in ("dashboard","preview"):
            matching=[r for r in all_dicts(result) if r.get("case_id")==cases[name]["case_id"]]
            self.assertTrue(matching, result)
            self.assertTrue(any(expected in r.values() for r in matching), (expected,matching))
        return result

    def check_source_impact(self, run, cases, source_files, calc_path, calc_symbol, dashboard, preview, export_symbol):
        refs=self.req("GET",f"/runs/{run['run_id']}/source")
        ordered=refs["source_refs"]
        matching=[r for r in ordered[:3] if r["path"]==calc_path and r["symbol"]==calc_symbol]
        self.assertTrue(matching, ordered[:3])
        ref=matching[0]
        self.assertEqual(ref["revision"],run["revision"])
        lines=source_files[calc_path].decode("utf-8").splitlines()
        self.assertTrue(1<=ref["start_line"]<=ref["end_line"]<=len(lines),ref)
        segment="\n".join(lines[ref["start_line"]-1:ref["end_line"]])
        self.assertIn(calc_symbol,segment)
        self.assertEqual(ref["snippet_hash"],hashlib.sha256(segment.encode("utf-8")).hexdigest())
        details=self.req("GET",f"/runs/{run['run_id']}/source/{ref['ref_id']}")
        self.assertEqual(details["revision"],run["revision"])
        self.assertIn(calc_symbol,details["snippet"])
        for item in details["lines"]:
            self.assertEqual(item["text"],lines[item["line"]-1])
        impact=self.req("GET",f"/runs/{run['run_id']}/impact")
        found={x.get("target_id"):x for x in impact["affected_features"]}
        self.assertIn(dashboard,found,impact)
        self.assertIn(preview,found,impact)
        self.assertTrue(found[dashboard].get("path_ref_ids") or found[dashboard].get("path_ids"),found[dashboard])
        self.assertTrue(found[preview].get("path_ref_ids") or found[preview].get("path_ids"),found[preview])
        self.assertIn(cases["dashboard"]["case_id"],impact["recommended_case_ids"])
        self.assertIn(cases["preview"]["case_id"],impact["recommended_case_ids"])
        # No unproven export failure or certain affected relation may be alleged.
        obvious_export=[x for x in impact["affected_features"] if x.get("target_id") in {"export-csv",export_symbol} and x.get("relationship") in {"direct","indirect"}]
        self.assertFalse(obvious_export,impact)
        return impact

    def test_G01_legacy_browser_and_reports_mock(self):
        # No live provider credentials configured; the old mock runner is still real.
        for variant,verdicts in (("good",{"PASS":7}),("faulty",{"PASS":1,"FAIL":6})):
            r=self.client.post("/api/runs",json={"fixture":variant,"model_mode":"mock"}); self.assertEqual(r.status_code,202,r.text)
            run_id=r.json()["id"]
            end=time.monotonic()+70
            while time.monotonic()<end:
                run=self.client.get(f"/api/runs/{run_id}").json()
                if run["status"] not in ACTIVE: break
                time.sleep(.12)
            self.assertEqual(dict(Counter(c["status"] for c in run["cases"])),verdicts,run)
            self.assertEqual(run["model_mode"],"mock")
            self.assertTrue(all(c["evidence"] for c in run["cases"]))
            self.assertEqual(self.client.get(f"/api/runs/{run_id}/report.json").json(),run)
            for ext in ("html","pdf"):
                self.assertEqual(self.client.get(f"/api/runs/{run_id}/report.{ext}").status_code,200)
        old=PUBLIC.parent/"offline-project"
        payload={"name":"历史单页 QA","html":(old/"index.html").read_text(encoding="utf-8"),"checks":json.loads((old/"checks.json").read_text(encoding="utf-8"))}
        project=self.client.post("/api/projects",json=payload); self.assertEqual(project.status_code,201,project.text)
        run=self.client.post(f"/api/projects/{project.json()['id']}/runs",json={}); self.assertEqual(run.status_code,202,run.text)
        run_id=run.json()["id"]
        end=time.monotonic()+70
        while time.monotonic()<end:
            data=self.client.get(f"/api/runs/{run_id}").json()
            if data["status"] not in ACTIVE: break
            time.sleep(.12)
        self.assertEqual(data["status"],"PASS",data)

    def test_G02_directory_zip_and_exclusions(self):
        src=files("A")
        source={**src,".env":b"SYNTHETIC_QA_SECRET=must-not-store","node_modules/fake.js":b"unused",".git/config":b"synthetic"}
        directory=self.create_project(source)
        zipped=self.req("POST","/projects/import",{"name":"同内容 ZIP","mode":"static","entry":"index.html","zip_base64":base64_zip(source)},status=201)
        self.assertEqual(directory["files"],zipped["files"])
        self.assertEqual({row["path"] for row in directory["files"]},set(src))
        self.assertNotIn("must-not-store",json.dumps(directory))
        self.assertIn(".env",json.dumps(directory,ensure_ascii=False))
        appended=self.add_revision(directory["project_id"],directory["revision"],files("B"))
        initial=self.req("GET",f"/projects/{directory['project_id']}/revisions/{directory['revision']}")
        self.assertEqual(initial["files"],directory["files"])
        self.assertEqual(initial["revision"],directory["revision"])
        stale=self.req("POST",f"/projects/{directory['project_id']}/revisions",{"mode":"static","entry":"index.html","parent_revision":directory["revision"],"files":file_list(files("C"))},status=409)
        self.assertIn("code",stale)
        bad=self.req("POST","/projects/import",{"name":"Traversal","mode":"static","entry":"index.html","files":file_list({"index.html":b"<p>safe</p>","../outside.txt":b"synthetic"})},status=[400,422])
        self.assertIn("code",bad)

    def test_G03_source_only_and_unverified_binding(self):
        p=self.create_project({"app.py":b"def total(rows):\n    return sum(rows)\n"},name="仅源码",mode="source")
        self.assertEqual(p["mode"],"source")
        self.assertFalse(p["can_run"])
        defs=case_definitions(p["project_id"])
        c=self.req("POST","/cases",defs["dashboard"],status=201)
        self.req("POST",f"/cases/{c['case_id']}/approve",{})
        r=self.client.post(PREFIX+"/runs",json={"project_id":p["project_id"],"revision":p["revision"],"case_ids":[c["case_id"]]})
        if r.status_code==202:
            settled=self.wait_v2(r.json()["run_id"])
            self.assertIn(settled["functional_status"],{"BLOCKED","UNVERIFIED"},settled)
        else: self.assertIn(r.status_code,{400,409,422},r.text)
        service={"base_url":"http://127.0.0.1:49153","path_prefix":"/qa/","allowed_methods":["GET"],"authorized":True}
        combined=self.create_project({"app.py":b"def total(rows):\n    return sum(rows)\n"},name="服务不可核实",mode="combined",service=service)
        self.assertEqual(combined["source_binding"],"unverified")

    def test_G04_draft_approval_and_rule_provenance(self):
        p=self.create_project(files("A")); definitions=case_definitions(p["project_id"])
        d=copy.deepcopy(definitions["dashboard"]); d["requirement_refs"]=["R1 conflicting condition: Q1", "R1 conflicting condition: Q2"]
        d["oracle_source"]=None
        created=self.req("POST","/cases",d,status=201)
        self.assertEqual(created["requirement_refs"],d["requirement_refs"])
        self.assertEqual(created["review_state"],"draft")
        self.req("POST",f"/cases/{created['case_id']}/approve",{},status=[409,422])
        self.req("POST","/runs",{"project_id":p["project_id"],"revision":p["revision"],"case_ids":[created["case_id"]]},status=[409,422])
        forbidden=copy.deepcopy(definitions["dashboard"]); forbidden["steps"]=[{"action":"eval","value":"1+1"}]
        self.req("POST","/cases",forbidden,status=422)

    def test_G05_G06_G07_G08_public_chain(self):
        a=self.create_project(files("A")); pid=a["project_id"]
        cases=self.create_cases(pid); case_ids=[x["case_id"] for x in cases.values()]
        rr_a=self.run_revision(pid,a["revision"],case_ids); self.check_result(rr_a,cases,5500,5500)
        b=self.add_revision(pid,a["revision"],files("B"))
        rr_b=self.run_revision(pid,b["revision"],case_ids); self.check_result(rr_b,cases,5500,2125)
        self.assert_comparison(rr_a,rr_b,cases,"REGRESSION")
        impact=self.check_source_impact(rr_b,cases,files("B"),"src/math.js","calculateTotal","dashboard-total","preview-total","exportRows")
        c=self.add_revision(pid,b["revision"],files("C"))
        rr_c=self.run_revision(pid,c["revision"],case_ids); self.check_result(rr_c,cases,5500,5500)
        self.assert_comparison(rr_b,rr_c,cases,"FIXED")
        rec_ids=impact["recommended_case_ids"]
        rr_retest=self.run_revision(pid,c["revision"],rec_ids)
        self.assertNotIn(rr_retest["run_id"],{rr_a["run_id"],rr_b["run_id"],rr_c["run_id"]})
        self.assertEqual(rr_retest["revision"],c["revision"])
        self.assertEqual(rr_retest["functional_status"],"PASS",rr_retest)
        self.assertTrue(all(x["status"]=="PASS" for x in rr_retest["observations"] if x["kind"]!="step"),rr_retest)
        # A new approved rule version cannot retroactively change old run facts.
        cid=cases["dashboard"]["case_id"]
        changed={"base_case_version":cases["dashboard"]["case_version"],"assertions":[assertion("money_cents","dashboard-total",expected=2125)],"oracle_source":"R1 test-only changed criterion"}
        draft=self.req("PUT",f"/cases/{cid}",changed,status=201)
        self.assertEqual(draft["review_state"],"draft")
        self.assertNotEqual(draft["rule_digest"],cases["dashboard"]["rule_digest"])
        new_draft=self.req("POST","/cases",{**case_definitions(pid)["dashboard"],"title":"尚未人工批准的新规则"},status=201)
        pinned=self.req("GET",f"/runs/{rr_b['run_id']}/impact")
        self.assertNotIn(new_draft["case_id"],pinned["recommended_case_ids"])
        self.assertEqual(pinned["recommended_case_versions"][cid],cases["dashboard"]["case_version"])
        pending=self.req("POST","/runs",{"project_id":pid,"revision":c["revision"],"case_ids":[cid],"case_versions":{cid:pinned["recommended_case_versions"][cid]}},status=202)
        old_rule_retest=self.wait_v2(pending["run_id"])
        self.assertEqual(old_rule_retest["functional_status"],"PASS")
        old_obs=self.obs(old_rule_retest,cid)[0]
        self.assertEqual(old_obs["case_version"],cases["dashboard"]["case_version"])
        self.assertEqual(old_obs["expected"],5500)
        self.req("POST",f"/cases/{cid}/approve",{})
        rr_rule=self.run_revision(pid,b["revision"],[cid])
        comp=self.req("GET",f"/runs/{rr_rule['run_id']}/compare?baseline_run_id={rr_b['run_id']}")
        matching=[row for row in all_dicts(comp) if row.get("case_id")==cid]
        self.assertTrue(any("INCOMPARABLE" in r.values() for r in matching),matching)
        self.assertFalse(any("FIXED" in r.values() for r in matching),matching)
        self.assertEqual(self.req("GET",f"/runs/{rr_b['run_id']}")["observations"],rr_b["observations"])
        for report in ("report.json", "report.html", "report.pdf", "FIX_TASKS.md"):
            response=self.client.get(PREFIX+f"/runs/{rr_b['run_id']}/{report}")
            self.assertEqual(response.status_code,200,(report,response.text[:300]))
        # Remove a screenshot only inside this disposable QA run, verify denial
        # and incomparable classification, then restore the original exact bytes.
        shot=next(e for e in rr_c["evidence"] if e["case_id"]==cid and e["kind"]=="screenshot")
        path=(self.data/"v2-evidence"/rr_c["run_id"]/shot["filename"]).resolve()
        self.assertTrue(path.is_relative_to(self.data.resolve()))
        original=path.read_bytes()
        response=self.client.get(PREFIX+f"/runs/{rr_c['run_id']}/evidence/{shot['evidence_id']}")
        self.assertEqual(response.content,original)
        path.unlink()
        try:
            self.assertEqual(self.client.get(PREFIX+f"/runs/{rr_c['run_id']}/evidence/{shot['evidence_id']}").status_code,409)
            missing=self.req("GET",f"/runs/{rr_c['run_id']}/compare?baseline_run_id={rr_b['run_id']}")
            row=next(x for x in missing["cases"] if x["case_id"]==cid)
            self.assertEqual(row["classification"],"INCOMPARABLE",row)
            self.assertEqual(self.obs(self.req("GET",f"/runs/{rr_c['run_id']}"),cid)[0]["status"],"UNVERIFIED")
        finally: path.write_bytes(original)
        print("Public run IDs:",rr_a["run_id"],rr_b["run_id"],rr_c["run_id"],"changed rule",rr_rule["run_id"])

    def test_G12_blind_renamed_random(self):
        blind=blind_scenario()
        a=self.create_project(blind["variants"]["A"],name="盲测 "+blind["tag"])
        cases=self.create_cases(a["project_id"],total=blind["expected_cents"],targets=blind["targets"],requirements=blind["requirements"])
        case_ids=[c["case_id"] for c in cases.values()]
        rr_a=self.run_revision(a["project_id"],a["revision"],case_ids); self.check_result(rr_a,cases,blind["expected_cents"],blind["expected_cents"])
        b=self.add_revision(a["project_id"],a["revision"],blind["variants"]["B"])
        rr_b=self.run_revision(a["project_id"],b["revision"],case_ids); self.check_result(rr_b,cases,blind["expected_cents"],blind["faulty_cents"])
        self.assert_comparison(rr_a,rr_b,cases,"REGRESSION")
        self.check_source_impact(rr_b,cases,blind["variants"]["B"],blind["calculation_path"],blind["symbols"]["calculateTotal"],blind["targets"]["dashboard-total"],blind["targets"]["preview-total"],blind["symbols"]["exportRows"])
        c=self.add_revision(a["project_id"],b["revision"],blind["variants"]["C"])
        rr_c=self.run_revision(a["project_id"],c["revision"],case_ids); self.check_result(rr_c,cases,blind["expected_cents"],blind["expected_cents"])
        self.assert_comparison(rr_b,rr_c,cases,"FIXED")
        print("Blind run IDs:",rr_a["run_id"],rr_b["run_id"],rr_c["run_id"],"calculation",blind["calculation_path"],"expected",blind["expected_cents"],"faulty",blind["faulty_cents"])

    def test_G11_registered_service_api_and_page_separate(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread
        received=[]
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(self.path)
                if self.path=="/qa/page":
                    body=b'<!doctype html><p data-testid="amount">$9.99</p>'
                    self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8")
                elif self.path=="/qa/api":
                    body=json.dumps({"amount_cents":700,"token":"synthetic-qa-placeholder"}).encode()
                    self.send_response(200); self.send_header("Content-Type","application/json")
                else:
                    body=b"not found"; self.send_response(404)
                self.send_header("Content-Length",str(len(body))); self.end_headers(); self.wfile.write(body)
            def log_message(self,*unused): pass
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        thread=Thread(target=server.serve_forever,daemon=True); thread.start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        service={"base_url":f"http://127.0.0.1:{server.server_port}","path_prefix":"/qa/","allowed_methods":["GET"],"authorized":True}
        p=self.req("POST","/projects/import",{"name":"独立本地服务 QA","mode":"service","service":service},status=201)
        self.assertEqual(p["source_binding"],"unverified")
        case={"project_id":p["project_id"],"title":"同一需求的页面和 API 证据不同","requirement_refs":["R-QA"],"steps":[step("open",path="/qa/page"),step("api",path="/qa/api",method="GET")],
              "assertions":[assertion("money_cents","amount",expected=700,step_id="s1"),assertion("api_status",expected=200,step_id="s2"),assertion("api_field",field="amount_cents",expected=700,step_id="s2")],"oracle_source":"独立 QA 规则：700 分。"}
        draft=self.req("POST","/cases",case,status=201); cid=draft["case_id"]
        self.req("POST",f"/cases/{cid}/approve",{})
        run=self.run_revision(p["project_id"],p["revision"],[cid])
        obs=self.obs(run,cid)
        self.assertEqual([row["status"] for row in obs],["FAIL","PASS","PASS"],obs)
        self.assertTrue(all(row["evidence_ids"] for row in obs),obs)
        self.assertIn("/qa/page",received); self.assertIn("/qa/api",received)
        self.assertNotIn("synthetic-qa-placeholder",json.dumps(run))
        unauthorized={**service,"authorized":False}
        self.req("POST","/projects/import",{"name":"未授权服务","mode":"service","service":unauthorized},status=[400,403,422])
        external={**service,"base_url":"http://example.invalid"}
        self.req("POST","/projects/import",{"name":"非回环地址","mode":"service","service":external},status=[400,403,422])
        unregistered={**case,"title":"未登记路径","steps":[step("api",path="/outside",method="GET")],"assertions":[assertion("api_status",expected=200)]}
        forbidden=self.req("POST","/cases",unregistered,status=201)
        self.req("POST",f"/cases/{forbidden['case_id']}/approve",{})
        denied=self.run_revision(p["project_id"],p["revision"],[forbidden["case_id"]])
        self.assertNotEqual(denied["functional_status"],"PASS")
        self.assertNotIn("/outside",received,"unauthorized path was requested")

    def wait_job(self, job_id, deadline=15):
        end=time.monotonic()+deadline
        while time.monotonic()<end:
            job=self.req("GET",f"/analysis/{job_id}")
            if job["status"] not in {"queued","running"}: return job
            time.sleep(.05)
        self.fail(f"Advisory job {job_id} did not finish")

    def test_G09_mock_loopback_authorization_and_invalid_outputs(self):
        """Actual HTTP to isolated synthetic Ollama-shaped service, NOT Qwen."""
        from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
        from threading import Thread
        calls=[]; reply={"mode":"valid"}
        class ModelStub(BaseHTTPRequestHandler):
            def do_POST(inner):
                body=json.loads(inner.rfile.read(int(inner.headers.get("Content-Length",0))))
                calls.append((inner.path,body))
                mode=reply["mode"]
                if mode=="timeout": time.sleep(1.6)
                content=json.dumps({"rules":[{"passage_ids":["P1" if mode!="forged" else "P999"],"condition":"数量","action":"求和","expected":"按独立金额公式"}],"conflicts":[{"passage_ids":["P1","P2"],"detail":"需求冲突"}],"limitations":[]},ensure_ascii=False)
                if mode=="invalid": content="not a JSON object"
                out=json.dumps({"choices":[{"message":{"content":content},"finish_reason":"stop"}],"usage":{"prompt_tokens":17,"completion_tokens":21}},ensure_ascii=False).encode("utf-8")
                try:
                    inner.send_response(200); inner.send_header("Content-Type","application/json"); inner.send_header("Content-Length",str(len(out))); inner.end_headers(); inner.wfile.write(out)
                except (BrokenPipeError,ConnectionResetError): pass
            def log_message(inner,*unused): pass
        server=ThreadingHTTPServer(("127.0.0.1",0),ModelStub); Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        settings={"SHIPREADY_LIVE_ENABLED":"1","SHIPREADY_API_KEY":"ollama","SHIPREADY_MODEL":"qwen3.5:9b-q4_K_M","SHIPREADY_API_BASE_URL":f"http://127.0.0.1:{server.server_port}/v1","SHIPREADY_MODEL_ALLOW_LOOPBACK_HTTP":"1","SHIPREADY_MODEL_TIMEOUT_S":"1","SHIPREADY_MODEL_MAX_TOKENS":"320","SHIPREADY_MODEL_TOKEN_FIELD":"max_tokens"}
        with patch.dict(os.environ,settings):
            p=self.create_project(files("A")); pid=p["project_id"]
            endpoint=f"/projects/{pid}/analysis-authorization"
            req={"project_id":pid,"revision":p["revision"],"task":"T1","requirements":"金额按数量乘单价。 password=synthetic-unshared-qa\n\n金额不得包含数量，需澄清。"}
            preview=self.req("POST","/analysis/preview",req)
            self.assertFalse(preview["authorized"])
            self.assertNotIn("synthetic-unshared-qa",json.dumps(preview,ensure_ascii=False))
            self.req("POST","/analysis",req,status=403)
            self.assertEqual(calls,[])
            self.assertTrue(self.req("PUT",endpoint,{"authorized":True})["authorized"])
            preview=self.req("POST","/analysis/preview",req)
            first=self.req("POST","/analysis",{**req,"preview_digest":preview["preview_digest"]},status=202)
            done=self.wait_job(first["job_id"])
            self.assertEqual(done["status"],"complete",done)
            self.assertTrue(done["advisory_only"])
            self.assertEqual(done["conflicts"][0]["passage_ids"],["P1","P2"])
            self.assertEqual(len(calls),1)
            self.assertEqual(calls[0][0],"/v1/chat/completions")
            self.assertEqual(calls[0][1]["model"],"qwen3.5:9b-q4_K_M")
            self.assertNotIn("synthetic-unshared-qa",json.dumps(calls,ensure_ascii=False))
            self.assertEqual(self.req("GET",f"/cases?project_id={pid}"),[],"AI created an unreviewed executable case")
            for mode in ("forged","invalid","timeout"):
                reply["mode"]=mode
                job=self.req("POST","/analysis",{**req,"requirements":req["requirements"]+f"\n\n附加合成段落 {mode}"},status=202)
                bad=self.wait_job(job["job_id"])
                self.assertEqual(bad["status"],"blocked",bad)
                self.assertFalse(bad["rules"],bad)
            self.assertFalse(self.req("PUT",endpoint,{"authorized":False})["authorized"])
            before=len(calls)
            self.req("POST","/analysis",req,status=403)
            self.assertEqual(len(calls),before)
            # Non-loopback misconfiguration is blocked before network access.
            self.req("PUT",endpoint,{"authorized":True})
            with patch.dict(os.environ,{"SHIPREADY_API_BASE_URL":"https://example.invalid/v1"}):
                denied=self.req("POST","/analysis",req,status=202)
                self.assertEqual(denied["status"],"blocked")
            self.assertEqual(len(calls),before)

    def test_G10_cancel_replay_project_isolation_restart(self):
        """Controlled non-finishing executor tests lifecycle, never browser PASS."""
        from shipready.api import create_app
        async def hold(*args,**kwargs): await asyncio.sleep(30)
        p1=self.create_project(files("A")); p2=self.create_project(files("B")); pid=p1["project_id"]
        d=self.req("POST","/cases",case_definitions(pid)["dashboard"],status=201); cid=d["case_id"]
        self.req("POST",f"/cases/{cid}/approve",{})
        with patch("shipready.v2_execution.execute_cases",new=hold):
            initial=self.req("POST","/runs",{"project_id":pid,"revision":p1["revision"],"case_ids":[cid]},status=202)
            rid=initial["run_id"]
            cancelled=self.req("POST",f"/runs/{rid}/cancel",{})
            self.assertEqual(cancelled["functional_status"],"CANCELLED")
            self.assertEqual(self.wait_v2(rid)["functional_status"],"CANCELLED")
        self.assertFalse(self.req("GET",f"/runs?project_id={p2['project_id']}"))
        events=cancelled["events"]; seqs=[e["seq"] for e in events]
        replay=self.client.get(PREFIX+f"/runs/{rid}/events",headers={"Last-Event-ID":str(seqs[0])})
        self.assertEqual(replay.status_code,200,replay.text)
        decoded=[json.loads(line[6:]) for line in replay.text.splitlines() if line.startswith("data: ")]
        self.assertEqual([e["seq"] for e in decoded],seqs[1:])
        self.assertTrue(all(e["seq"]>seqs[0] for e in decoded))
        self._close_client(); self.client=TestClient(create_app(data_dir=self.data)); self.client.__enter__()
        restarted=self.req("GET",f"/runs/{rid}")
        self.assertEqual(restarted["functional_status"],"CANCELLED")
        self.assertEqual(restarted["events"],events)
        self.assertEqual(restarted["revision"],p1["revision"])

    def test_G11_api_only_actual_without_browser(self):
        from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
        from threading import Thread
        received=[]
        class Service(BaseHTTPRequestHandler):
            def do_GET(inner):
                received.append(inner.path)
                content=b'{"amount_cents":700,"token":"synthetic-qa-placeholder"}'
                inner.send_response(200); inner.send_header("Content-Type","application/json"); inner.send_header("Content-Length",str(len(content))); inner.end_headers(); inner.wfile.write(content)
            def log_message(inner,*unused): pass
        server=ThreadingHTTPServer(("127.0.0.1",0),Service); Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        service={"base_url":f"http://127.0.0.1:{server.server_port}","path_prefix":"/qa/","allowed_methods":["GET"],"authorized":True}
        p=self.req("POST","/projects/import",{"name":"仅接口独立验收","mode":"service","service":service},status=201)
        d={"project_id":p["project_id"],"title":"API-only","requirement_refs":["R-QA"],"steps":[step("api",path="/qa/api",method="GET")],"assertions":[assertion("api_status",expected=200),assertion("api_field",field="amount_cents",expected=700)],"oracle_source":"合成 API 独立预期 700 分"}
        draft=self.req("POST","/cases",d,status=201); cid=draft["case_id"]
        self.req("POST",f"/cases/{cid}/approve",{})
        rr=self.run_revision(p["project_id"],p["revision"],[cid]); rows=self.obs(rr,cid)
        self.assertEqual([r["status"] for r in rows],["PASS","PASS"],rows)
        self.assertEqual(received,["/qa/api"])
        for row in rows:
            for eid in row["evidence_ids"]:
                result=self.client.get(PREFIX+f"/runs/{rr['run_id']}/evidence/{eid}")
                self.assertEqual(result.status_code,200)
                self.assertNotIn("synthetic-qa-placeholder",result.text)
        d["steps"]=[step("api",path="/outside",method="GET")]
        denied=self.req("POST","/cases",d,status=201); self.req("POST",f"/cases/{denied['case_id']}/approve",{})
        refused=self.run_revision(p["project_id"],p["revision"],[denied["case_id"]])
        self.assertNotEqual(refused["functional_status"],"PASS")
        self.assertNotIn("/outside",received)

    def test_G09_failure_diagnosis_and_code_advice_are_only_advisory(self):
        """Real faulty UI+evidence and actual synthetic loopback HTTP advice."""
        from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
        from threading import Thread
        a=self.create_project(files("A")); pid=a["project_id"]
        b=self.add_revision(pid,a["revision"],files("B"))
        case=self.req("POST","/cases",case_definitions(pid)["dashboard"],status=201)
        cid=case["case_id"]; self.req("POST",f"/cases/{cid}/approve",{})
        run=self.run_revision(pid,b["revision"],[cid]); rid=run["run_id"]
        self.assertEqual(self.obs(run,cid)[0]["actual"],2125)
        self.assertEqual(run["functional_status"],"FAIL")
        calls=[]; reply={"forge_long_case_id":False}
        class ModelStub(BaseHTTPRequestHandler):
            def do_POST(inner):
                body=json.loads(inner.rfile.read(int(inner.headers["Content-Length"])))
                data=json.loads(body["messages"][-1]["content"])
                calls.append(data)
                eid=data["evidence"][0]["id"]
                if "candidates" in data:
                    candidate=next((x for x in data["candidates"] if x["symbol"]=="calculateTotal"),None)
                    refs=[candidate["ref_id"]] if candidate else []
                    output={"facts":[{"text":"页面金额与独立预期不符","evidence_ids":[eid]}],"hypotheses":[{"cause":"检查金额累计是否使用数量","evidence_ids":[eid],"source_ref_ids":refs,"verify":"使用相同用例实际复测"}],"limitations":[]}
                else:
                    candidate=next((x for x in data["source_refs"] if x["symbol"]=="calculateTotal"),None)
                    if candidate and "sum + order.cents" in candidate.get("snippet", ""):
                        # The provider sees only its current request's short aliases.
                        # It must not know the outer, real case ID. The negative
                        # mode deliberately tries that forbidden real ID.
                        wire_case=data["case_id"]
                        assert wire_case in {x["case_id"] for x in data["related_cases"]}
                        output={"suggestions":[{"source_ref_id":candidate["ref_id"],"evidence_ids":[eid],"change":"按数量和单价累计","before":"sum + order.cents","after":"sum + order.units * order.cents","side_effects":[],"retest_case_ids":[cid if reply["forge_long_case_id"] else wire_case]}],"limitations":[]}
                    else: output={"suggestions":[],"limitations":["候选片段不足"]}
                out=json.dumps({"choices":[{"message":{"content":json.dumps(output,ensure_ascii=False)},"finish_reason":"stop"}]},ensure_ascii=False).encode()
                inner.send_response(200); inner.send_header("Content-Type","application/json"); inner.send_header("Content-Length",str(len(out))); inner.end_headers(); inner.wfile.write(out)
            def log_message(inner,*unused): pass
        server=ThreadingHTTPServer(("127.0.0.1",0),ModelStub); Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        settings={"SHIPREADY_LIVE_ENABLED":"1","SHIPREADY_API_KEY":"ollama","SHIPREADY_MODEL":"qwen3.5:9b-q4_K_M","SHIPREADY_API_BASE_URL":f"http://127.0.0.1:{server.server_port}/v1","SHIPREADY_MODEL_ALLOW_LOOPBACK_HTTP":"1","SHIPREADY_MODEL_TIMEOUT_S":"4","SHIPREADY_MODEL_MAX_TOKENS":"320","SHIPREADY_MODEL_TOKEN_FIELD":"max_tokens"}
        with patch.dict(os.environ,settings):
            self.req("PUT",f"/projects/{pid}/analysis-authorization",{"authorized":True})
            req={"project_id":pid,"revision":b["revision"],"run_id":rid,"case_id":cid,"task":"T3"}
            preview=self.req("POST","/analysis/preview",req)
            self.assertTrue(any(x["symbol"]=="calculateTotal" for x in preview["input"]["candidates"]),preview)
            diagnosis=self.wait_job(self.req("POST","/analysis",{**req,"preview_digest":preview["preview_digest"]},status=202)["job_id"])
            self.assertEqual(diagnosis["status"],"complete",diagnosis)
            self.assertTrue(diagnosis["source_ref_ids"] and diagnosis["evidence_ids"])
            req4={**req,"task":"T4","related_job_id":diagnosis["job_id"]}
            advice=self.wait_job(self.req("POST","/analysis",req4,status=202)["job_id"])
            self.assertEqual(advice["status"],"complete",advice)
            self.assertEqual(advice["suggestions"][0]["before"],"sum + order.cents",advice)
            self.assertEqual(advice["suggestions"][0]["after"],"sum + order.units * order.cents")
            self.assertEqual(len(calls),2)
            self.assertEqual(advice["suggestions"][0]["retest_case_ids"],[cid])
            self.assertNotEqual(calls[1]["case_id"],cid)
            self.assertIn(calls[1]["case_id"],{x["case_id"] for x in calls[1]["related_cases"]})
            self.assertNotIn(cid,json.dumps(calls,ensure_ascii=False))
            self.assertTrue(set(advice["evidence_ids"]) <= set(self.obs(run,cid)[0]["evidence_ids"]))
            # A fresh actual run is deliberately not cache-equivalent. A hostile
            # provider returning the original long ID must be rejected, even
            # though that ID would be valid after server-side restoration.
            negative_run=self.run_revision(pid,b["revision"],[cid])
            self.assertEqual(negative_run["functional_status"],"FAIL")
            reply["forge_long_case_id"]=True
            denied=self.wait_job(self.req("POST","/analysis",{**req,"run_id":negative_run["run_id"],"task":"T4"},status=202)["job_id"])
            self.assertEqual(denied["status"],"blocked",denied)
            self.assertFalse(denied["suggestions"],denied)
            self.assertEqual(len(calls),3)
            self.assertNotIn(cid,json.dumps(calls[2],ensure_ascii=False))
            self.assertEqual(self.req("GET",f"/runs/{negative_run['run_id']}")["functional_status"],"FAIL")
        unchanged=self.req("GET",f"/runs/{rid}")
        self.assertEqual(unchanged["functional_status"],"FAIL")
        self.assertEqual(unchanged["observations"],run["observations"])
        snapshot=self.req("GET",f"/projects/{pid}/revisions/{b['revision']}/source?path=src%2Fmath.js")
        self.assertIn("sum + order.cents",snapshot["content"])
        self.assertNotIn("sum + order.units * order.cents",snapshot["content"])
        print("Advisory mock only linked run:",rid,diagnosis["job_id"],advice["job_id"])

    def test_G13_static_network_isolation(self):
        """Probe with a local synthetic listener only. No actual external site."""
        from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
        from threading import Thread
        contacts=[]
        class ShouldNotBeCalled(BaseHTTPRequestHandler):
            def do_GET(inner): contacts.append(inner.path); inner.send_response(200); inner.end_headers()
            def log_message(inner,*unused): pass
        server=ThreadingHTTPServer(("127.0.0.1",0),ShouldNotBeCalled); Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        html=f'<!doctype html><p data-testid="net">pending</p><script>fetch("http://127.0.0.1:{server.server_port}/not-registered").then(()=>document.querySelector("p").textContent="bad").catch(()=>document.querySelector("p").textContent="isolated")</script>'
        p=self.create_project({"index.html":html.encode()})
        d={"project_id":p["project_id"],"title":"离线隔离","requirement_refs":["R-network"],"steps":[step("open"),step("wait","net",value="isolated")],"assertions":[assertion("text","net",expected="isolated")],"oracle_source":"静态快照禁止访问未登记的任何服务"}
        created=self.req("POST","/cases",d,status=201); cid=created["case_id"]; self.req("POST",f"/cases/{cid}/approve",{})
        q=self.run_revision(p["project_id"],p["revision"],[cid]); self.assertEqual(q["functional_status"],"PASS",q)
        self.assertEqual(contacts,[],"静态项目意外连接未登记本地服务")
