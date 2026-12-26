"""Verify public record returned by root's actual SOL agent submission.
No model call, capability read/print, or original data mutation. Start API only
on a copied isolated test directory, never the original worker evidence.
"""
from pathlib import Path
import argparse, tempfile, json, hashlib, shutil, os
from fastapi.testclient import TestClient
from shipready.api import create_app
from qa.runtime.harness import req, MODELS_OFF, assert_evidence

def main():
    args=argparse.ArgumentParser(description="Independent verification of already-authorized synthetic SOL public record")
    args.add_argument("--data",type=Path,required=True,help="Explicit isolated synthetic evidence data directory")
    args.add_argument("--public",type=Path,required=True,help="Previously exported PUBLIC job JSON only")
    args.add_argument("--outcome",type=Path,required=True,help="Previously exported public outcome JSON")
    options=args.parse_args()
    original=options.data.resolve()
    actual=json.loads(options.public.read_text());outcome=json.loads(options.outcome.read_text())
    jid,rid=actual["job_id"],actual["run_id"]
    assert jid==outcome["job_id"] and rid==outcome["run_id"] and outcome["functional_status"]=="FAIL"
    if "payload_equal_to_original" in outcome:assert outcome["payload_equal_to_original"] is True
    if "status" in outcome:assert outcome["status"]=="complete"
    hashes=lambda p:{x.relative_to(p).as_posix():hashlib.sha256(x.read_bytes()).hexdigest() for x in p.rglob("*") if x.is_file()}
    original_hash=hashes(original)
    with tempfile.TemporaryDirectory(prefix="shipready-independent-sol-proof-") as td:
        dest=Path(td)/"data";shutil.copytree(original,dest)
        os.environ.update(MODELS_OFF,SHIPREADY_SOL_AGENT_ENABLED="0")
        # Public agent status is readable even with new job creation disabled if
        # implementation permits; never ask to claim, preview, submit or enable.
        with TestClient(create_app(data_dir=dest),base_url="http://127.0.0.1",client=("127.0.0.1",40022)) as c:
            job=req(c,"GET",f"/analysis/agent/jobs/{jid}")
            assert job["status"]=="complete" and job["worker_submission_received"]
            assert job["worker_model"]=="gpt-6.2-sol" and job["model_verified"] is False and job["agent_execution_confirmed"] is False
            assert job["facts"]==actual["facts"] and job["hypotheses"]==actual["hypotheses"]
            assert "-3375" in json.dumps(job["facts"])
            assert all(v.startswith("src_") for h in job["hypotheses"] for v in h["source_ref_ids"])
            for k in ("claim_capability","lease_capability","claim_hash","lease_hash","request_json"):
                assert k not in job
            run=req(c,"GET",f"/runs/{rid}")
            assert run["functional_status"]=="FAIL"
            assert_evidence(c,run)
            ids={x["evidence_id"] for x in run["evidence"]}
            # Real proof evidence must be in the exact original run and hash-valid.
            for eid in job["evidence_ids"]:
                assert eid in ids
                e=next(x for x in run["evidence"] if x["evidence_id"]==eid)
                payload=c.get(f"/api/v2/runs/{rid}/evidence/{eid}")
                assert payload.status_code==200 and hashlib.sha256(payload.content).hexdigest()==e["sha256"]
            for h in job["hypotheses"]:
                for sid in h["source_ref_ids"]:
                    source=req(c,"GET",f"/runs/{rid}/source/{sid}")
                    assert source["revision"]==run["revision"]
                    assert hashlib.sha256(source["snippet"].encode()).hexdigest()==source["snippet_hash"]
            report=req(c,"GET",f"/runs/{rid}/report.json")
            assert report["report_functional_status"]=="FAIL"
            entry=next(x for x in report["diagnostics"]["agent_analysis"] if x["job_id"]==jid)
            assert entry["status"]=="complete" and entry["model_verified"] is False and entry["agent_execution_confirmed"] is False
            trace_ids=actual.get("trace_evidence_ids",[])
            if trace_ids:
                assert actual["trace_status"]=="included" and job["trace_status"]=="included"
                assert job["trace_evidence_ids"]==trace_ids
                assert entry["trace_evidence_status"]=="verified" and entry["verified_trace_evidence_ids"]==trace_ids
                trace=req(c,"GET",f"/runs/{rid}/trace?case_id={job['case_id']}")
                assert set(trace_ids)<=set(trace["evidence_ids"]) and trace["events"]
                assert all(not(set(h["evidence_ids"])&set(trace_ids)) for h in job["hypotheses"])
                # The actual trace and functional observations have distinct proof identities.
                assert all(next(e for e in run["evidence"] if e["evidence_id"]==tid)["kind"]=="runtime_trace" for tid in trace_ids)
                assert all(tid in entry["evidence_ids"] for tid in trace_ids)
                print("Verified opt-in actual trace citation restored to digest-confirmed trace, distinct functional evidence, report trace verified.",flush=True)

            all_jobs=req(c,"GET",f"/analysis/agent/jobs?project_id={run['project_id']}&run_id={rid}")
            # Preserve earlier interrupted job as a distinct public status.
            print("Verified real worker submission complete, measured -3375, source/ev hash, run/report FAIL, earlier jobs:",
                  [(x["status"],x.get("worker_submission_received")) for x in all_jobs],flush=True)
    assert hashes(original)==original_hash,"Original worker evidence directory modified"
    print("Verified original SOL worker evidence unchanged; no new model call or capability access.",flush=True)
if __name__=="__main__":main()
