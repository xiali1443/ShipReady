"""Synthetic CLI boundary tests. Never contact OpenAI."""
import os
import sys
import json
import unittest
from unittest.mock import patch

from shipready import sol
from shipready import local_analysis as la
import test_v2_local_analysis as base

CONFIG = {"SHIPREADY_ENABLE_SOL":"1", "SHIPREADY_CODEX_EXE":sys.executable}


class CloudRoute(unittest.TestCase):
    setUp = base.AdvisoryLifecycle.setUp
    wait_job = base.AdvisoryLifecycle.wait_job

    @patch.dict(os.environ, CONFIG)
    def test_cloud_preview_and_consent(self):
        url = "/api/v2/analysis"
        req = dict(self.req, provider="sol")
        with patch.object(sol, "invoke") as cli, patch.object(la, "request_local") as local:
            cli.return_value = json.dumps({"rules":[{"passage_ids":["P1"],"condition":"","action":"保存",
                            "expected":"合计按数量计算"}],"conflicts":[],"limitations":[]})
            self.assertTrue(self.client.get(self.auth).json()["sol_enabled"])
            local_pv = self.client.post(url+"/preview",json=self.req).json()
            pv = self.client.post(url+"/preview",json=req).json()
            self.assertFalse(pv["local_only"])
            self.assertEqual(pv["status"],"ready")
            self.assertNotEqual(pv["preview_digest"], local_pv["preview_digest"])
            self.assertEqual(self.client.post(url,json=dict(req,cloud_consent=True)).status_code,403)
            req["preview_digest"] = pv["preview_digest"]
            self.assertEqual(self.client.post(url,json=req).status_code,403)
            req["cloud_consent"] = True
            self.assertEqual(self.client.post(url,json=dict(req,requirements="其他内容")).status_code,409)
            with patch.dict(os.environ, {"SHIPREADY_ENABLE_SOL":"0"}):
                self.assertEqual(self.client.post(url,json=req).status_code,403)
            cli.assert_not_called()
            job = self.wait_job(self.client.post(url,json=req).json()["job_id"])
            self.assertEqual(job["status"],"complete",job)
            self.assertEqual(job["model"],sol.MODEL)
            self.assertTrue(self.client.post(url,json=req).json()["cached"])
            self.assertFalse(self.client.get(self.auth).json()["authorized"])
            cli.assert_awaited_once()
            local.assert_not_called()


class SolProtocol(unittest.IsolatedAsyncioTestCase):
    def test_schemas(self):
        for task in la.SCHEMAS:
            original = la.response_schema(task,{}, {})
            schema = sol.strict_schema(original)
            for name, obj in original.get("$defs",{}).items():
                if obj.get("type") == "object":
                    self.assertEqual(set(obj["properties"]),set(schema["$defs"][name]["required"]))

    @patch.dict(os.environ, CONFIG)
    async def test_source_match_and_aliases(self):
        data = {"evidence":[{"id":"original"}],"source_refs":[{"ref_id":"src","snippet":"return price"}]}
        row = {"source_ref_id":"S1","evidence_ids":["E1"],"change":"数量","before":"return qty",
               "after":"return price * qty","side_effects":[],"retest_case_ids":[]}
        with patch.object(sol,"invoke") as cli:
            async def attempt():
                cli.return_value=json.dumps({"suggestions":[row],"limitations":[]})
                return await sol.request_sol(sol.SolSettings.configured(),"T4",data)
            with self.assertRaises(sol.GatewayError):
                await attempt()
            row["before"]="return price"
            result=await attempt()
            self.assertEqual(result.output["suggestions"][0]["source_ref_id"],"src")
            row["evidence_ids"]=["E99"]
            with self.assertRaises(sol.GatewayError):
                await attempt()

    @patch.dict(os.environ, CONFIG)
    async def test_five_synthetic_tasks(self):
        from scripts.check_sol import examples
        responses = [
            {"rules":[{"passage_ids":["P1"],"condition":"2件","action":"打开","expected":"600分"}],"conflicts":[]},
            {"drafts":[{"title":"合计","requirement_refs":["R1"],"preconditions":[],"steps":[
                {"action":"open","target_id":None,"value":None}],"assertions":[
                {"kind":"money_cents","target_id":"T1","expected":600}],"oracle_source":"R1"}],"questions":[]},
            {"facts":[],"hypotheses":[{"cause":"遗漏数量","evidence_ids":["E1"],"source_ref_ids":["S1"],"verify":"改变数量"}]},
            {"suggestions":[{"source_ref_id":"S1","evidence_ids":["E1"],"change":"乘数量","before":"return price;",
             "after":"return price * qty;","side_effects":[],"retest_case_ids":["C1"]}]},
            {"impacts":[{"feature_id":"F1","path_ids":["P1"],"reason":"合计","case_ids":["C1"],"priority":"HIGH"}],
             "expand_regression":False}
        ]
        for (task,(data,key)),answer in zip(examples().items(),responses,strict=True):
            with self.subTest(task=task), patch.object(sol,"invoke",return_value=json.dumps(dict(answer,limitations=[]))):
                result=await sol.request_sol(sol.SolSettings.configured(),task,data)
                self.assertTrue(result.output[key])
