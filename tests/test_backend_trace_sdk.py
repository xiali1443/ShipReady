"""SDK tests with actual synthetic FastAPI execution.

Includes a real loopback Uvicorn HTTP concurrency check. No imported project
code is executed, no network other than the disposable authorized loopback
server is used, and no existing project/history data is read or changed.
"""
from __future__ import annotations
import asyncio
import base64
import json
import socket
import unittest
import uuid
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
import uvicorn

from shipready import backend_trace_sdk as sdk
from shipready.backend_trace_sdk import BackendTraceMiddleware, DEFAULT_GENERIC_SPANS, span


def request_id():
    return "rq_"+uuid.uuid4().hex


def decode(response):
    raw=response.headers["X-ShipReady-Trace"]
    if "=" in raw:
        raise AssertionError("padded trace header")
    data=base64.urlsafe_b64decode(raw+"="*((-len(raw))%4))
    return json.loads(data),data,raw


class BackendTraceSDKTests(unittest.IsolatedAsyncioTestCase):
    def check(self, response, ident):
        packet,data,raw=decode(response)
        self.assertEqual(set(packet),{"version","request_id","spans","truncated"})
        self.assertEqual(packet["version"],1)
        self.assertEqual(packet["request_id"],ident)
        self.assertIs(type(packet["truncated"]),bool)
        self.assertLessEqual(len(packet["spans"]),sdk.MAX_SPANS)
        self.assertLessEqual(len(data),sdk.MAX_JSON_BYTES)
        self.assertLessEqual(len(raw.encode("ascii")),sdk.MAX_HEADER_BYTES)
        seen={}
        for row in packet["spans"]:
            self.assertEqual(set(row),{"span_id","parent_id","name","kind","start_offset_ms","end_offset_ms","status"})
            self.assertTrue(sdk.SPAN_ID_RE.fullmatch(row["span_id"]))
            self.assertNotIn(row["span_id"],seen)
            self.assertTrue(sdk.is_safe_span_name(row["name"]))
            self.assertIn(row["kind"],sdk.SPAN_KINDS)
            self.assertIn(row["status"],sdk.SPAN_STATUSES)
            self.assertLessEqual(0,row["start_offset_ms"])
            self.assertLessEqual(row["start_offset_ms"],row["end_offset_ms"])
            self.assertLessEqual(row["end_offset_ms"],sdk.MAX_OFFSET_MS)
            if row["parent_id"] is not None:
                parent=seen[row["parent_id"]]
                self.assertLessEqual(parent["start_offset_ms"],row["start_offset_ms"])
                self.assertLessEqual(row["end_offset_ms"],parent["end_offset_ms"])
            seen[row["span_id"]]=row
        return packet

    async def test_real_loopback_concurrent_actual_handler_scope_no_payload(self):
        app=FastAPI()
        app.add_middleware(BackendTraceMiddleware,allowed_spans=DEFAULT_GENERIC_SPANS)

        async def business(value):
            with span("service.operation"):
                await asyncio.sleep(.01)
                with span("db.query",kind="db"):
                    await asyncio.sleep(.005)
                    return value

        @app.post("/probe")
        async def probe(payload: dict):
            with span("http.handler",kind="handler"):
                value=await business(payload["probe"])
                return {"reply":value}

        sock=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
        sock.bind(("127.0.0.1",0));sock.listen(128);port=sock.getsockname()[1]
        config=uvicorn.Config(app,host="127.0.0.1",port=port,log_level="critical",access_log=False,lifespan="off")
        server=uvicorn.Server(config)
        task=asyncio.create_task(server.serve(sockets=[sock]))
        try:
            for _ in range(100):
                if server.started:break
                if task.done():raise AssertionError("synthetic loopback server failed")
                await asyncio.sleep(.02)
            self.assertTrue(server.started)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}",trust_env=False,timeout=5) as client:
                ids=[request_id() for _ in range(8)]
                async def request(i,ident):
                    marker="do-not-record-payload-"+str(i)
                    r=await client.post("/probe?private_query=do-not-record-query",
                        json={"probe":marker},headers={"X-ShipReady-Trace-Request":ident,
                                "Authorization":"Bearer do-not-record-credential","Cookie":"do-not-record-cookie",
                                "X-Private":"do-not-record-header"})
                    self.assertEqual(r.status_code,200)
                    self.assertEqual(r.json(),{"reply":marker})
                    packet=self.check(r,ident)
                    self.assertEqual([x["name"] for x in packet["spans"]],["http.handler","service.operation","db.query"])
                    self.assertFalse(packet["truncated"])
                    self.assertTrue(all(x["status"]=="ok" for x in packet["spans"]))
                    self.assertEqual(packet["spans"][1]["parent_id"],packet["spans"][0]["span_id"])
                    self.assertEqual(packet["spans"][2]["parent_id"],packet["spans"][1]["span_id"])
                    self.assertNotIn(b"do-not-record",decode(r)[1])
                    return {x["span_id"] for x in packet["spans"]}
                all_ids=await asyncio.gather(*(request(i,ident) for i,ident in enumerate(ids)))
                self.assertEqual(len(set().union(*all_ids)),len(ids)*3)
                no=await client.post("/probe",json={"probe":"not-enabled"})
                self.assertEqual(no.status_code,200)
                self.assertNotIn("X-ShipReady-Trace",no.headers)
        finally:
            server.should_exit=True
            try:await asyncio.wait_for(task,5)
            finally:sock.close()

    async def test_disabled_invalid_duplicate_and_spoofed_header(self):
        app=FastAPI()
        app.add_middleware(BackendTraceMiddleware,allowed_spans=DEFAULT_GENERIC_SPANS)
        @app.get("/")
        async def handler():
            with span("service.operation"):
                return JSONResponse({"ok":True},headers={"X-ShipReady-Trace":"spoofed"})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test",trust_env=False) as c:
            for headers in ([],[("X-ShipReady-Trace-Request","invalid")],
                            [("X-ShipReady-Trace-Request","rq_"+"A"*32)],
                            [("X-ShipReady-Trace-Request",request_id()),("X-ShipReady-Trace-Request",request_id())]):
                r=await c.get("/",headers=headers)
                self.assertEqual(r.status_code,200);self.assertNotIn("X-ShipReady-Trace",r.headers)
            ident=request_id();r=await c.get("/",headers={"X-ShipReady-Trace-Request":ident})
            self.assertEqual(len(self.check(r,ident)["spans"]),1)
        disabled=FastAPI()
        disabled.add_middleware(BackendTraceMiddleware)
        @disabled.get("/")
        async def closed():
            with span("service.operation"):return {"ok":True}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=disabled),base_url="http://test",trust_env=False) as c:
            r=await c.get("/",headers={"X-ShipReady-Trace-Request":request_id()})
            self.assertNotIn("X-ShipReady-Trace",r.headers)

    async def test_static_labels_invalid_values_and_subtree_omission(self):
        rejected=["service.password","service.token","service.123456789","service.user_id","db.sql",
                  "service."+"a"*100,"service.敏感","service.some email@example.com","https://x.invalid"]
        for label in rejected:
            self.assertFalse(sdk.is_safe_span_name(label))
            with self.assertRaisesRegex(ValueError,"invalid backend trace static label"):
                BackendTraceMiddleware(lambda *_:None,allowed_spans={label:"service"})
        with self.assertRaises(ValueError):
            BackendTraceMiddleware(lambda *_:None,allowed_spans={"http.handler":"db"})
        app=FastAPI()
        app.add_middleware(BackendTraceMiddleware,allowed_spans=DEFAULT_GENERIC_SPANS)
        @app.get("/")
        async def f():
            with span("http.handler","handler"):
                for bad in rejected+["service.not_registered"]:
                    with span(bad):
                        with span("db.query","db"):pass
                with span("service.operation","handler"):pass
                with span("service.operation"):pass
            return {"ok":True}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test",trust_env=False) as c:
            ident=request_id();r=await c.get("/",headers={"X-ShipReady-Trace-Request":ident})
            packet=self.check(r,ident)
            self.assertTrue(packet["truncated"])
            self.assertEqual([x["name"] for x in packet["spans"]],["http.handler","service.operation"])
            self.assertNotIn(b"not_registered",decode(r)[1])

    async def test_span_count_and_header_size_bound(self):
        app=FastAPI()
        app.add_middleware(BackendTraceMiddleware,allowed_spans=DEFAULT_GENERIC_SPANS)
        @app.get("/")
        async def limit():
            with span("http.handler","handler"):
                for _ in range(100):
                    with span("service.operation"):
                        with span("db.query","db"):pass
            return {"ok":True}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test",trust_env=False) as c:
            ident=request_id();r=await c.get("/",headers={"X-ShipReady-Trace-Request":ident})
            packet=self.check(r,ident)
            self.assertTrue(packet["truncated"])
            self.assertEqual(len(packet["spans"]),sdk.MAX_SPANS)
            # Exercise actual suffix trimming independently of the fixed count.
            with patch.object(sdk,"MAX_JSON_BYTES",500),patch.object(sdk,"MAX_HEADER_BYTES",670):
                ident=request_id();r=await c.get("/",headers={"X-ShipReady-Trace-Request":ident})
                short=self.check(r,ident)
                self.assertTrue(short["truncated"]);self.assertLess(len(short["spans"]),sdk.MAX_SPANS)

    async def test_handled_error_cancel_and_unhandled_request_cleanup(self):
        app=FastAPI()
        app.add_middleware(BackendTraceMiddleware,allowed_spans=DEFAULT_GENERIC_SPANS)
        entered=asyncio.Event()
        @app.get("/errors")
        async def handled():
            with span("http.handler","handler"):
                try:
                    with span("service.operation"):raise ValueError("never-record-secret-message")
                except ValueError:pass
                async def cancelled_task():
                    with span("task.operation","task"):
                        entered.set()
                        await asyncio.sleep(30)
                t=asyncio.create_task(cancelled_task());await entered.wait();t.cancel()
                try:await t
                except asyncio.CancelledError:pass
                with span("db.query","db"):pass
            return {"handled":True}
        @app.get("/unhandled")
        async def unhandled():
            with span("http.handler","handler"):raise RuntimeError("do-not-record-unhandled")
        @app.get("/ok")
        async def ok():
            with span("service.operation"):return {"ok":True}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app,raise_app_exceptions=False),base_url="http://test",trust_env=False) as c:
            ident=request_id();r=await c.get("/errors",headers={"X-ShipReady-Trace-Request":ident})
            packet=self.check(r,ident)
            self.assertEqual([x["status"] for x in packet["spans"]],["ok","error","cancelled","ok"])
            self.assertNotIn(b"never-record",decode(r)[1])
            r=await c.get("/unhandled",headers={"X-ShipReady-Trace-Request":request_id()})
            self.assertEqual(r.status_code,500)
            self.assertNotIn("X-ShipReady-Trace",r.headers)
            ident=request_id();r=await c.get("/ok",headers={"X-ShipReady-Trace-Request":ident})
            self.assertEqual([x["name"] for x in self.check(r,ident)["spans"]],["service.operation"])

    async def test_cancelled_whole_request_no_cross_context_and_sync_threadpool(self):
        app=FastAPI();app.add_middleware(BackendTraceMiddleware,allowed_spans=DEFAULT_GENERIC_SPANS)
        entered=asyncio.Event()
        @app.get("/wait")
        async def waiting():
            with span("http.handler","handler"):
                entered.set();await asyncio.sleep(30)
        @app.get("/sync")
        def sync():
            with span("http.handler","handler"):
                with span("service.operation"):return {"ok":True}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test",trust_env=False) as c:
            t=asyncio.create_task(c.get("/wait",headers={"X-ShipReady-Trace-Request":request_id()}))
            await entered.wait();t.cancel()
            with self.assertRaises(asyncio.CancelledError):await t
            ids=[request_id() for _ in range(5)]
            packets=await asyncio.gather(*(c.get("/sync",headers={"X-ShipReady-Trace-Request":ident}) for ident in ids))
            seen=set()
            for ident,r in zip(ids,packets):
                packet=self.check(r,ident)
                self.assertEqual([x["name"] for x in packet["spans"]],["http.handler","service.operation"])
                rowids={x["span_id"] for x in packet["spans"]}
                self.assertFalse(seen&rowids);seen.update(rowids)

    async def test_detached_child_outlives_parent_and_response(self):
        app=FastAPI();app.add_middleware(BackendTraceMiddleware,allowed_spans=DEFAULT_GENERIC_SPANS)
        entered=asyncio.Event();release=asyncio.Event();tasks=[]
        @app.get("/background")
        async def background():
            async def child():
                with span("task.operation","task"):
                    entered.set();await release.wait()
                    with span("db.query","db"):pass
            with span("http.handler","handler"):
                tasks.append(asyncio.create_task(child()));await entered.wait()
            return {"ok":True}
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test",trust_env=False) as c:
                ident=request_id();r=await c.get("/background",headers={"X-ShipReady-Trace-Request":ident})
                packet=self.check(r,ident)
                self.assertTrue(packet["truncated"])
                self.assertEqual([x["name"] for x in packet["spans"]],["http.handler"])
        finally:
            release.set()
            if tasks:await asyncio.gather(*tasks)

    async def test_instrumentation_fault_does_not_replace_business_response(self):
        app=FastAPI();app.add_middleware(BackendTraceMiddleware,allowed_spans=DEFAULT_GENERIC_SPANS)
        @app.get("/")
        async def f():
            with span("service.operation"):return {"ok":True}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test",trust_env=False) as c:
            with patch.object(sdk,"_encoded",side_effect=ValueError("synthetic encoding failure")):
                r=await c.get("/",headers={"X-ShipReady-Trace-Request":request_id()})
            self.assertEqual(r.json(),{"ok":True})
            self.assertNotIn("X-ShipReady-Trace",r.headers)
            ident=request_id();r=await c.get("/",headers={"X-ShipReady-Trace-Request":ident})
            self.assertEqual(len(self.check(r,ident)["spans"]),1)




class ServiceReportedLinkTests(unittest.TestCase):
    """Pure link-view tests with explicit synthetic trace records, not runtime proof."""
    def fixture(self):
        from shipready.source_index import SourceIndex
        index=SourceIndex("p_test","rev_test","unverified",{}, {}, [], [], {},True)
        case={"case_id":"case_test","project_id":"p_test","case_version":1,"rule_digest":"a"*64,
              "review_state":"approved","steps":[{"step_id":"s1"}],"assertions":[],
              "trace_policy":{"synthetic":True,"backend_trace":True}}
        run={"run_id":"run_test","project_id":"p_test","revision":"rev_test","mode":"combined",
             "source_binding":"unverified","backend_trace_service_authorized":True,
             "planned_cases":[{"case_id":"case_test","case_version":1,"rule_digest":"a"*64,"backend_trace_requested":True,
                               "backend_trace_names":[]}],"observations":[]}
        rid=request_id();s1="sp_"+uuid.uuid4().hex;s2="sp_"+uuid.uuid4().hex
        def event(i,kind,**extra):
            return {"event_id":"tr_"+str(i),"seq":i,"elapsed_ms":float(i),"kind":kind,
                "case_id":"case_test","case_version":1,"request_id":rid,"source":"api_step",
                "method":"GET","path":"/qa/probe","step_id":"s1","evidence_id":"tev_test",**extra}
        data=[event(1,"api_request"),event(2,"upstream_start",active_step_id="s1"),
              event(3,"upstream_response",status=200,active_step_id="s1"),
              event(4,"backend_trace_received",basis="service_reported",status="RECEIVED",protocol_version=1,
                    service_truncated=False,span_count=2,active_step_id="s1"),
              event(5,"backend_span",basis="service_reported",status="ok",span_id=s1,parent_id=None,name="http.handler",
                    span_kind="handler",start_offset_ms=1.0,end_offset_ms=10.0,duration_ms=9.0,active_step_id="s1"),
              event(6,"backend_span",basis="service_reported",status="ok",span_id=s2,parent_id=s1,name="service.operation",
                    span_kind="service",start_offset_ms=2.0,end_offset_ms=7.0,duration_ms=5.0,active_step_id="s1"),
              event(7,"api_response",status=200,active_step_id="s1")]
        trace={"run_id":"run_test","project_id":"p_test","revision":"rev_test","events":data,
               "evidence_ids":["tev_test"],"missing_case_ids":[],"truncated":False,"backend_trace_enabled_case_ids":["case_test"]}
        return index,run,[case],trace

    def build(self,fixture,enabled=True,ev=True):
        from shipready.runtime_links import build_trace_links
        return build_trace_links(*fixture,verified_evidence_ids={"tev_test"} if ev else set(),backend_trace_authorized=enabled)

    @staticmethod
    def spans(result):
        return [r for r in result["runtime_relations"] if r["kind"]=="service_reported_span"]

    def test_self_reported_link_requires_exact_upstream_authorization(self):
        from copy import deepcopy
        fx=self.fixture();res=self.build(fx)
        spans=self.spans(res);self.assertEqual(len(spans),2,res)
        self.assertEqual(spans[1]["parent_id"],spans[0]["span_id"])
        self.assertTrue(all(s["source_ref_id"] is None and s["response_event_id"]=="tr_3" and
                            s["backend_execution"]=="service_reported_not_independently_verified" and
                            s["coverage_confirmed"] is False for s in spans))
        self.assertEqual(res["backend_observation"]["reported_span_count"],2)
        self.assertEqual(res["backend_observation"]["linked_span_count"],2)
        self.assertFalse(self.spans(self.build(fx,enabled=False)))
        self.assertFalse(self.spans(self.build(fx,ev=False)))
        for mutate in (
            lambda a:a[1].update(backend_trace_service_authorized=False),
            lambda a:a[1]["planned_cases"][0].update(backend_trace_requested=False),
            lambda a:a[3].update(backend_trace_enabled_case_ids=[]),
            lambda a:a[3]["events"][2].update(kind="upstream_error",status=None),
            lambda a:a[3]["events"][4].update(request_id=request_id()),
            lambda a:a[3]["events"][5].update(parent_id="sp_"+"0"*32),
            lambda a:a[3]["events"][5].update(name="service.unapproved"),
            lambda a:a[3]["events"][5].update(duration_ms=999),
            lambda a:a[3]["events"][3].update(span_count=1),
            lambda a:a[3]["events"][4].update(span_id=a[3]["events"][5]["span_id"]),
        ):
            bad=deepcopy(fx);mutate(bad)
            self.assertFalse(self.spans(self.build(bad)),bad[3]["events"])

    def test_missing_invalid_and_empty_envelopes_do_not_make_spans(self):
        from copy import deepcopy
        from shipready.backend_trace_ingest import INVALID_REASONS,MISSING_REASONS
        for mode,reasons in (("invalid",INVALID_REASONS),("missing",MISSING_REASONS)):
            fixture=deepcopy(self.fixture())
            data=fixture[3]["events"]
            marker=data[3]
            for key in ("span_count","service_truncated","protocol_version"):marker.pop(key,None)
            marker.update(kind="backend_trace_"+mode,basis="client_observed",status=mode.upper(),reason=sorted(reasons)[0])
            del data[4:6]
            res=self.build(fixture)
            self.assertFalse(self.spans(res))
            self.assertEqual(res["backend_observation"][mode+"_request_count"],1)
        fixture=deepcopy(self.fixture())
        data=fixture[3]["events"];data[3]["span_count"]=0;del data[4:6]
        res=self.build(fixture)
        self.assertFalse(self.spans(res))
        self.assertEqual(res["backend_observation"]["received_request_count"],1)
        self.assertEqual(res["backend_observation"]["reported_span_count"],0)


if __name__=="__main__":unittest.main()
