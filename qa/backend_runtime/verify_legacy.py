"""Generate an actual previous-version trace, then inspect a copied history
through the current service. No models, no user data, no modification to
previous source/data. Explicit previous source argument is required.
"""
from __future__ import annotations
import argparse,hashlib,json,os,shutil,subprocess,sys
from pathlib import Path
from fastapi.testclient import TestClient
from shipready.api import create_app
from qa.backend_runtime.harness import MODELS_OFF, evidence_root, run_service, coverage_api
from qa.runtime.harness import req,assert_evidence

PREVIOUS_CODE = r'''
import os,json,sys
from pathlib import Path
from fastapi.testclient import TestClient
from shipready.api import create_app
from qa.runtime.harness import req,case,run,service_meta,assert_evidence
path=Path(sys.argv[1]);host=sys.argv[2]
with TestClient(create_app(data_dir=path)) as c:
 p=req(c,"POST","/projects/import",{"name":"Legacy actual HTTP","mode":"service","service":service_meta(host)},201)
 a=case(c,p["project_id"],"Actual prior version health",[{"action":"api","method":"GET","path":"/health"}],
                 [{"kind":"api_status","expected":200},{"kind":"api_field","field":"status","expected":"ok"}],["Independent legacy health"])
 rr=run(c,p,[a]);assert rr["status"]=="PASS",rr
 assert_evidence(c,rr)
 tr=req(c,"GET",f"/runs/{rr['run_id']}/trace");assert tr["events"]
 assert not any(e["kind"]=="backend_span" for e in tr["events"])
 outcome={"project":p,"run_id":rr["run_id"],"events":tr["events"],"functional_status":rr["functional_status"]}
 (path.parent/"legacy-outcome.json").write_text(json.dumps(outcome,ensure_ascii=False))
'''

def hashes(p):
    return {x.relative_to(p).as_posix():hashlib.sha256(x.read_bytes()).hexdigest()
            for x in p.rglob("*") if x.is_file()}

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--previous-source",type=Path,required=True)
    prev=parser.parse_args().previous_source.resolve()
    assert (prev/"shipready"/"api.py").is_file() and (prev/"qa"/"runtime"/"harness.py").is_file()
    assert not (prev/"shipready"/"backend_trace_sdk.py").exists(),"Previous source is not from before backend spans"
    root,cleanup=evidence_root()
    original=root/"legacy-data"
    try:
        with run_service("bare",root/"legacy-service","A") as host:
            env={**os.environ,**MODELS_OFF,"PYTHONPATH":str(prev),"SHIPREADY_DATA_DIR":str(original)}
            proc=subprocess.run([sys.executable,"-B","-c",PREVIOUS_CODE,str(original),host],
                                cwd=prev,env=env,capture_output=True,text=True,timeout=90)
            assert proc.returncode==0,(proc.stdout,proc.stderr)
        baseline=json.loads((root/"legacy-outcome.json").read_text())
        snapshot=hashes(original);copied=root/"legacy-copy";shutil.copytree(original,copied)
        with TestClient(create_app(data_dir=copied),base_url="http://127.0.0.1",client=("127.0.0.1",50001)) as c:
            rid=baseline["run_id"];p=baseline["project"]
            rr=req(c,"GET",f"/runs/{rid}");assert rr["functional_status"]=="PASS"
            assert_evidence(c,rr)
            trace=req(c,"GET",f"/runs/{rid}/trace")
            assert trace["events"]==baseline["events"],trace
            assert not trace["backend_trace_received_case_ids"] and not trace["backend_trace_enabled_case_ids"]
            report=req(c,"GET",f"/runs/{rid}/report.json");assert report["report_functional_status"]=="PASS"
            assert not any(x["kind"]=="backend_span" for x in report["diagnostics"]["runtime_trace"]["events"])
            # The historical actual HTTP evidence is eligible for newly,
            # explicitly approved inventory of the exact fixed revision.
            base=f"/knowledge/projects/{p['project_id']}/api-inventory"
            a=req(c,"POST",base,{"revision":p["revision"],"document":"Independent authorized legacy service inventory",
                     "endpoints":[{"method":"GET","path_template":"/health"},{"method":"GET","path_template":"/api/signals"}]},201)
            req(c,"POST",base+f"/{a['inventory_id']}/approve",{"version":a["version"]})
            cov=coverage_api(c,p,rr)
            assert cov["counts"]["OBSERVED_HTTP_SUCCESS"]==1 and cov["counts"]["NOT_TESTED"]==1,cov
        assert hashes(original)==snapshot
        print("Legacy real HTTP run PASS unchanged; identical prior events; no invented backend spans; approved historical API coverage observed 1/unmeasured 1; original evidence identical.",root)
    finally:
        if cleanup:cleanup.cleanup()

if __name__=="__main__":main()
