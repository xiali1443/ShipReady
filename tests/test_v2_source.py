"""HTTP-level source candidate tests; browser is explicitly simulated.

This validates persistence, reference binding and route contracts, not browser
execution. Independent qa/upgrade remains responsible for real browser results.
"""
from __future__ import annotations

import base64
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from shipready.api import create_app
from shipready import v2_execution


async def simulated_failure(revision, cases, run_id, directory, publish):
    """Test-only deterministic fixture with clearly synthetic evidence."""
    for case in cases:
        observations, evidence = [], []
        for assertion in case["assertions"]:
            obs = v2_execution._observation(run_id, revision, case, assertion, 31, "FAIL", assertion.get("step_id"))
            obs["trace_refs"] = [{"kind": "loaded_asset", "path": "src/math.py"}]
            info = v2_execution._record(directory, case["case_id"], assertion["assertion_id"], "api_observation",
                json.dumps({**obs, "simulation": True, "observed": {"kind": "synthetic_fixture_not_browser", "status_code": 200}}).encode())
            obs["evidence_ids"] = [info["evidence_id"]]
            observations.append(obs)
            evidence.append(info)
        publish(v2_execution._case_result(case, observations, evidence), observations, evidence)


class SourceApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        self.env = patch.dict(os.environ, {"SHIPREADY_DATA_DIR":str(self.data),"SHIPREADY_LIVE_ENABLED":"0"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.patcher = patch("shipready.v2_execution.execute_cases", simulated_failure)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.client = TestClient(create_app(data_dir=self.data))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__,None,None,None)

    def req(self, method, endpoint, payload=None, status=200):
        res = self.client.request(method, "/api/v2"+endpoint, **({"json":payload} if payload is not None else {}))
        self.assertEqual(res.status_code,status,res.text[:400])
        return res.json()

    @staticmethod
    def files(value):
        source={"index.html":"<main>synthetic</main>",
                "src/math.py": f"def calculate():\n    return {value}\n",
                "src/routes.py":"from .math import calculate\n\n@router.get('/total')\ndef view():\n    return calculate()\n"}
        return [{"path":path, "content_base64":base64.b64encode(text.encode()).decode()} for path,text in source.items()]

    def prepare(self):
        service={"base_url":"http://127.0.0.1:49147","path_prefix":"/total","allowed_methods":["GET"],"authorized":True}
        a = self.req("POST","/projects/import",
            {"name":"Synthetic source API fixture","mode":"combined","service":service,"files":self.files(62)},201)
        pid=a["project_id"]
        b=self.req("POST",f"/projects/{pid}/revisions",
            {"mode":"combined","service":service,"parent_revision":a["revision"],"files":self.files(31)},201)
        case=self.req("POST","/cases",{"project_id":pid,"title":"calculate","requirement_refs":["R1"],"steps":[{"action":"api","method":"GET","path":"/total","step_id":"s1"}],
            "assertions":[{"kind":"api_field","field":"total","step_id":"s1","expected":62}],
            "oracle_source":"Independent synthetic expectation of 31 x 2 = 62."},201)
        approved=self.req("POST",f"/cases/{case['case_id']}/approve",{})
        return pid,a,b,approved

    def execute(self,pid,b,case):
        queued=self.req("POST","/runs",{"project_id":pid,"revision":b["revision"],"case_ids":[case["case_id"]]},202)
        rid=queued["run_id"]
        end=time.monotonic()+12
        while time.monotonic()<end:
            run=self.req("GET",f"/runs/{rid}")
            if run["status"] not in {"QUEUED","RUNNING"}:
                self.assertEqual(run["functional_status"],"FAIL")  # Explicit simulated observation, not real browser.
                return run
            time.sleep(.05)
        self.fail("Simulated run not completed")

    def test_source_ref_scoped_to_revision_and_evidence(self):
        pid,a,b,case=self.prepare()
        run=self.execute(pid,b,case)
        rid=run["run_id"]
        src=self.req("GET",f"/runs/{rid}/source")
        refs=src["source_refs"]
        self.assertTrue(refs,src)
        ref=next(r for r in refs if r["symbol"]=="calculate")
        self.assertEqual(ref["revision"],b["revision"])
        self.assertTrue(ref["candidate_only"])
        detail=self.req("GET",f"/runs/{rid}/source/{ref['ref_id']}")
        self.assertEqual(ref["snippet_hash"],sha256(detail["snippet"].encode()).hexdigest())
        self.assertIn("return 31",detail["snippet"])
        self.req("GET",f"/runs/{rid}/source/src_unknown",status=404)
        prior=self.execute(pid,a,case)
        self.req("GET",f"/runs/{prior['run_id']}/source/{ref['ref_id']}",status=404)
        impact=self.req("GET",f"/runs/{rid}/impact")
        self.assertTrue(any(r["ref_id"]==ref["ref_id"] for r in impact["changed_refs"]),impact)
        self.assertEqual(impact["recommended_case_versions"],{case["case_id"]:case["case_version"]})
        self.req("PUT",f"/cases/{case['case_id']}",{"base_case_version":case["case_version"],
            "title":"Changed draft title"},status=201)
        fixed=self.req("GET",f"/runs/{rid}/impact")
        self.assertEqual(fixed["recommended_case_versions"],{case["case_id"]:case["case_version"]})
        self.req("POST",f"/cases/{case['case_id']}/retire",{"case_version":case["case_version"]})
        retired=self.req("GET",f"/runs/{rid}/impact")
        self.assertNotIn(case["case_id"],retired["recommended_case_ids"])
        self.assertNotIn(case["case_id"],retired["recommended_case_versions"])
        self.assertTrue(any("已退役" in reason for reason in retired["unknowns"]))
        evidence=run["evidence"][0]["evidence_id"]
        from shipready.v2_runs import verified_evidence_path
        path=verified_evidence_path(rid,evidence)
        path.unlink()  # disposable, test-only simulation of lost evidence
        after=self.req("GET",f"/runs/{rid}/source")
        self.assertFalse(after["source_refs"],after)
        self.assertTrue(after["candidate_only"])


if __name__=="__main__":
    unittest.main()
