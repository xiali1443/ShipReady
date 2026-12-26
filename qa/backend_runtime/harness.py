"""Real trusted synthetic service helper for second-round independent QA."""
from __future__ import annotations
from contextlib import contextmanager
import os,sys,socket,subprocess,time,tempfile
from pathlib import Path
import httpx
from qa.runtime.harness import REPO,FIXTURE,MODELS_OFF,req,case,run,step,text,assert_evidence,rule

MODELS_OFF={**MODELS_OFF,"SHIPREADY_SOL_AGENT_ENABLED":"0"}
@contextmanager
def run_service(kind,data,variant="B"):
    if kind not in ("instrumented","adversary","self","bare"):raise ValueError(kind)
    sock=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
    sock.bind(("127.0.0.1",0));sock.listen(128);fd=sock.fileno()
    host=f"http://127.0.0.1:{sock.getsockname()[1]}"
    data.mkdir(parents=True,exist_ok=True)
    module={"instrumented":"instrumented_server:app","adversary":"backend_adversary:app",
            "bare":"server:app","self":"shipready.api:app"}[kind]
    cwd=REPO if kind=="self" else FIXTURE
    url="/api/v2/health" if kind=="self" else "/health"
    env={**os.environ,**MODELS_OFF,"PYTHONPATH":str(REPO),"SR_RACE_VARIANT":variant,
         "SHIPREADY_DATA_DIR":str(data/"service-data")}
    with (data/"service.log").open("wb") as log:
        p=subprocess.Popen([sys.executable,"-B","-m","uvicorn",module,"--fd",str(fd),"--log-level","warning"],
                           cwd=cwd,env=env,pass_fds=(fd,),stdout=log,stderr=subprocess.STDOUT)
        sock.close()
        try:
            until=time.monotonic()+30
            while time.monotonic()<until:
                if p.poll() is not None:raise RuntimeError((data/"service.log").read_text()[:2500])
                try:
                    with httpx.Client(timeout=.5,trust_env=False) as c:
                        if c.get(host+url).status_code==200:break
                except httpx.HTTPError:pass
                time.sleep(.08)
            else:raise RuntimeError("Isolated service did not become ready")
            yield host
        finally:
            if p.poll() is None:
                p.terminate()
                try:p.wait(8)
                except subprocess.TimeoutExpired:p.kill();p.wait(5)

def service_registration(host,authorized,methods=("GET",)):
    return {"base_url":host,"path_prefix":"/","allowed_methods":list(methods),"authorized":True,
            "backend_trace_authorized":authorized}

def instrumented_files(variant):
    return [{"path":name,"content":(FIXTURE/name).read_text()} for name in
            ("index.html","style.css","instrumented_server.py")]+[
            {"path":"app.js","content":(FIXTURE/f"app.{variant}.js").read_text()}]

def policy(enable=True,paths=("/api/signals",),dom_values=None):
    return {"synthetic":True,"backend_trace":enable,"paths":list(paths),
            "query_values":{"vehicle":["CAR-A","CAR-B","CAR-C"]},
            "response_values":{"vehicle":["CAR-A","CAR-B","CAR-C"]},
            "dom_values":dom_values or ["CAR-A","CAR-B","CAR-C","110","220","330","complete"]}

def api_case(c,pid,title,path,expected_status=200,extra=(),policy_value=None,method="GET"):
    return case(c,pid,title,[{"action":"api","method":method,"path":path}],
                [{"kind":"api_status","expected":expected_status},*extra],["synthetic-independent-rule"],
                trace_policy=policy_value)

def inventory(c,p,endpoint_specs,approve=True,document="Independent synthetic API declarations"):
    d=req(c,"POST",f"/knowledge/projects/{p['project_id']}/api-inventory",
          {"revision":p["revision"],"document":document,"endpoints":endpoint_specs},201)
    if approve:
        d=req(c,"POST",f"/knowledge/projects/{p['project_id']}/api-inventory/{d['inventory_id']}/approve",
              {"version":d["version"]})
    return d

def coverage_api(c,p,rr):
    return req(c,"GET",f"/knowledge/projects/{p['project_id']}/api-coverage?revision={p['revision']}&run_id={rr['run_id']}")

def by_endpoint(coverage):
    return {(x["method"],x["path_template"]):x["status"] for x in coverage["rows"]}

def evidence_root():
    parent=os.environ.get("SHIPREADY_BACKEND_QA_PRIVATE_ROOT")
    if parent:
        target=Path(parent).resolve();target.mkdir(parents=True,exist_ok=True)
        if target.is_relative_to(REPO.resolve()):
            raise ValueError("Private test evidence cannot be inside tracked source")
        return Path(tempfile.mkdtemp(prefix="backend-runtime-qa-",dir=target)),None
    t=tempfile.TemporaryDirectory(prefix="backend-runtime-qa-")
    return Path(t.name),t
