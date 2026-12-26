"""Actual service/runner utilities used only by the independent QA suite."""
from __future__ import annotations
from contextlib import contextmanager
import hashlib, json, os, socket, subprocess, sys, tempfile, time
from pathlib import Path
import httpx

REPO=Path(__file__).resolve().parents[2]
FIXTURE=REPO/"examples/runtime-race"
MODELS_OFF={"SHIPREADY_LIVE_ENABLED":"0","SHIPREADY_API_BASE_URL":"http://127.0.0.1:1/v1",
            "SHIPREADY_API_KEY":"synthetic-no-model","PYTHONDONTWRITEBYTECODE":"1"}

@contextmanager
def running_service(kind, data, variant=None):
    """Port is pre-bound and passed to the child, so no arbitrary port conflict.
    Explicitly starts only the trusted synthetic fixture or ShipReady itself.
    """
    sock=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
    sock.bind(("127.0.0.1",0));sock.listen(128)
    port=sock.getsockname()[1]; host=f"http://127.0.0.1:{port}"
    data.mkdir(parents=True,exist_ok=True)
    if kind=="self":
        module="shipready.api:app";cwd=REPO;health="/api/v2/health"
        extra={"SHIPREADY_DATA_DIR":str(data/"service-data")}
    elif kind=="race":
        module="server:app";cwd=FIXTURE;health="/health"
        extra={"SR_RACE_VARIANT":variant or "B"}
    else:raise ValueError(kind)
    log=data/(kind+".log")
    fd=sock.fileno()
    with log.open("wb") as stream:
        p=subprocess.Popen([sys.executable,"-B","-m","uvicorn",module,"--fd",str(fd),
                            "--access-log","--log-level","warning"],
                           cwd=cwd,pass_fds=(fd,),env={**os.environ,**MODELS_OFF,**extra},
                           stdout=stream,stderr=subprocess.STDOUT)
        sock.close()
        try:
            deadline=time.monotonic()+30
            while time.monotonic()<deadline:
                if p.poll() is not None:raise RuntimeError(f"QA service {kind} exited: {log.read_text()[:3000]}")
                try:
                    with httpx.Client(timeout=.5,trust_env=False) as client:
                        if client.get(host+health).status_code==200:break
                except httpx.HTTPError:pass
                time.sleep(.1)
            else:raise RuntimeError(f"QA service did not boot: {log.read_text()[:3000]}")
            yield host
        finally:
            if p.poll() is None:
                p.terminate()
                try:p.wait(10)
                except subprocess.TimeoutExpired:p.kill();p.wait(5)

def req(c,method,path,payload=None,code=200):
    r=c.request(method,"/api/v2"+path,**({"json":payload} if payload is not None else {}))
    assert r.status_code==code,(method,path,r.status_code,r.text[:1200])
    return r.json()

def service_meta(host):
    return {"base_url":host,"path_prefix":"/","allowed_methods":["GET"],"authorized":True}

def fixture_files(variant):
    return [{"path":n,"content":(FIXTURE/n).read_text()} for n in ("index.html","style.css","server.py")]+[
        {"path":"app.js","content":(FIXTURE/f"app.{variant}.js").read_text()}]

def rule(c,p,rev,title,expected,approve=True):
    base=f"/knowledge/projects/{p}/requirements"
    d=req(c,"POST",base,{"revision":rev,"title":title,"source":{"document":"Independent synthetic runtime QA",
              "paragraph":title,"text":expected},"expected":expected,"scope":"Only registered synthetic fixture",
              "conflicts":[],"unknowns":[]},201)
    if approve:d=req(c,"POST",f"{base}/{d['requirement_id']}/approve",{"requirement_version":d["requirement_version"]})
    return d

def case(c,p,title,steps,assertions,refs,trace_policy=None,approve=True):
    payload={"project_id":p,"title":title,"steps":steps,"assertions":assertions,
             "requirement_refs":refs,"oracle_source":"Independent QA requirement and predetermined synthetic fixture values"}
    if trace_policy:payload["trace_policy"]=trace_policy
    d=req(c,"POST","/cases",payload,201)
    return req(c,"POST",f"/cases/{d['case_id']}/approve",{}) if approve else d

def run(c,project,cases):
    d=req(c,"POST","/runs",{"project_id":project["project_id"],"revision":project["revision"],
          "case_ids":[x["case_id"] for x in cases],
          "case_versions":{x["case_id"]:x["case_version"] for x in cases}},202)
    end=time.monotonic()+90
    while time.monotonic()<end:
        d=req(c,"GET",f"/runs/{d['run_id']}")
        if d["status"] not in {"QUEUED","RUNNING"}:return d
        time.sleep(.10)
    raise AssertionError("QA runner deadline")

def assert_evidence(c,run):
    rows={e["evidence_id"]:e for e in run["evidence"]}
    for o in run["observations"]:
        if o["status"] not in {"PASS","FAIL"}:continue
        assert o.get("evidence_ids"),o
        kinds=[]
        for eid in o["evidence_ids"]:
            meta=rows[eid]
            r=c.get(f"/api/v2/runs/{run['run_id']}/evidence/{eid}")
            assert r.status_code==200,(r.status_code,meta)
            assert hashlib.sha256(r.content).hexdigest()==meta["sha256"],meta
            kinds.append(meta["kind"])
        if o["kind"].startswith("api_"):assert "api_observation" in kinds,(o,kinds)
        elif o.get("kind")!="step":assert "screenshot" in kinds and "observation" in kinds,(o,kinds)

def step(action,tid=None,**extras):
    return {"action":action,**({"target":{"test_id":tid}} if tid else {}),**extras}

def text(tid,expected,**extras):
    return {"kind":"text","target":{"test_id":tid},"expected":expected,**extras}

TRACE_POLICY={"synthetic":True,"paths":["/api/signals"],
              "query_values":{"vehicle":["CAR-A","CAR-B","CAR-C"]},
              "response_values":{"vehicle":["CAR-A","CAR-B","CAR-C"]},
              "dom_values":["CAR-A","CAR-B","CAR-C","110","220","330","complete","request blocked"]}

def race_steps():
    return [step("open"),step("click","vehicle-a"),step("click","vehicle-b"),step("click","vehicle-c"),
            step("wait_requests",value={"path":"/api/signals","count":3},timeout_ms=5000),
            step("observe","chart-vehicle"),step("observe","chart-value")]

def normal_steps():
    return [step("open"),step("click","vehicle-b"),step("wait_requests",value={"path":"/api/signals","count":1},timeout_ms=5000),
            step("observe","chart-vehicle"),step("observe","chart-value")]

def privacy_steps():
    return [step("open"),step("click","privacy-probe"),step("wait","privacy-status",value="request blocked",timeout_ms=5000),
            step("observe","privacy-status")]
