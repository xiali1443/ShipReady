"""Opt-in, loopback-only human/Agent work orders.

The service does not launch cloud models. A trusted operator may claim the
redacted work order, execute an independently authorized agent, and submit
its complete JSON. Claim/lease capabilities are hashed at rest and one-use.
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import time
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import local_analysis as la
from .model_gateway import GatewayError, _exhaustive_json
from .v2_common import connect, data_dir, error, new_id, utc_now

router=APIRouter(prefix="/analysis/agent")
PROVIDER="sol_agent"
MODEL="gpt-6.2-sol"
PROTOCOL="agent-work-order-v1"
MAX_ACTIVE=8
QUEUE_TTL=900
LEASE_TTL=900
_ACTIVE=("queued","claimed")
_KEY=r"^[A-Za-z0-9_-]{32,128}$"


class Strict(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)


class RuleInput(Strict):
    rule_id:str=Field(min_length=1,max_length=120,pattern=r"^[A-Za-z0-9_.:-]+$")
    condition:str=Field(default="",max_length=400)
    action:str=Field(min_length=1,max_length=400)
    expected:str=Field(min_length=1,max_length=400)
    passage_ids:list[str]=Field(default_factory=list,max_length=20)


class TargetInput(Strict):
    target_id:str=Field(min_length=1,max_length=120,pattern=r"^[A-Za-z0-9_.:-]+$")
    test_id:str|None=Field(default=None,max_length=120)
    role:str|None=Field(default=None,max_length=40)
    name:str|None=Field(default=None,max_length=240)


class AgentRequest(Strict):
    project_id:str=Field(min_length=1,max_length=120)
    revision:str=Field(min_length=1,max_length=120)
    task:Literal["T1","T2","T3","T4","T5"]="T3"
    run_id:str|None=Field(default=None,max_length=120)
    case_id:str|None=Field(default=None,max_length=120)
    requirements:str|None=Field(default=None,max_length=12000)
    rules:list[RuleInput]=Field(default_factory=list,max_length=24)
    targets:list[TargetInput]=Field(default_factory=list,max_length=40)
    related_job_id:str|None=Field(default=None,max_length=120)
    provider:Literal["sol_agent"]="sol_agent"
    cloud_consent:bool=False
    include_runtime_trace:bool=False
    preview_digest:str|None=Field(default=None,pattern=r"^[a-f0-9]{64}$")


class Claim(Strict):
    claim_capability:str=Field(pattern=_KEY)
    worker_label:str=Field(min_length=1,max_length=64,pattern=r"^[A-Za-z0-9_.:-]+$")
    project_id:str|None=Field(default=None,max_length=120)


class Submit(Strict):
    lease_capability:str=Field(pattern=_KEY)
    output:dict
    worker_model:Literal["gpt-6.2-sol"]
    project_id:str|None=Field(default=None,max_length=120)


def enabled():
    return os.environ.get("SHIPREADY_SOL_AGENT_ENABLED","").lower() in ("1","true","yes")


def _loopback(request:Request):
    """Reject forwarded, rebinding, and nonlocal web origins; no proxy trust."""
    try:
        peer=ipaddress.ip_address(request.client.host if request.client else "")
        host=urlsplit("http://"+request.headers.get("host",""))
        local_host=host.hostname=="localhost" or ipaddress.ip_address(host.hostname or "").is_loopback
        if not peer.is_loopback or not local_host or host.username or host.password or host.path or host.query or host.fragment:
            raise ValueError
        if any(n in request.headers for n in ("forwarded","x-forwarded-for","x-real-ip","x-forwarded-host")):
            raise ValueError
        origin=request.headers.get("origin")
        if origin:
            u=urlsplit(origin)
            if u.scheme!="http" or u.netloc.lower()!=host.netloc.lower() or u.path or u.query or u.fragment:
                raise ValueError
        if request.headers.get("sec-fetch-site") in ("cross-site","same-site"):
            raise ValueError
    except (ValueError,TypeError):
        error(403,"AGENT_LOOPBACK_ONLY","Agent工单仅允许可信本机回环操作。")


def _hash(token):return sha256(token.encode()).hexdigest()


def _new_token():return secrets.token_urlsafe(32)


def _match(token,stored):
    return isinstance(stored,str) and secrets.compare_digest(_hash(token),stored)


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS v2_agent_analysis_jobs(
        job_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, revision TEXT NOT NULL,
        run_id TEXT, case_id TEXT, task TEXT NOT NULL, status TEXT NOT NULL,
        created_at TEXT NOT NULL, claimed_at TEXT, submitted_at TEXT, finished_at TEXT,
        expires_at REAL, claim_hash TEXT, lease_hash TEXT, worker_label TEXT, worker_model TEXT,
        input_digest TEXT NOT NULL, wire_digest TEXT NOT NULL, input_bytes INTEGER NOT NULL,
        request_json TEXT, output_json TEXT, limitations_json TEXT NOT NULL,
        submission_digest TEXT, validation_ms INTEGER
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS v2_agent_analysis_run ON v2_agent_analysis_jobs(run_id,project_id)")
    db.execute("CREATE INDEX IF NOT EXISTS v2_agent_analysis_status ON v2_agent_analysis_jobs(status,expires_at)")


@contextmanager
def _db():
    with api._db() as db:
        ensure_schema(db)
        db.commit()
        yield db


def _expire(db):
    db.execute("""UPDATE v2_agent_analysis_jobs SET status='expired', finished_at=?, claim_hash=NULL,
        lease_hash=NULL, request_json=NULL WHERE status IN ('queued','claimed') AND expires_at<=?""",
        (utc_now(),time.time()))


def revoke_project(db,project_id):
    ensure_schema(db)
    db.execute("""UPDATE v2_agent_analysis_jobs SET status='cancelled',finished_at=?,claim_hash=NULL,
        lease_hash=NULL,request_json=NULL WHERE project_id=? AND status IN ('queued','claimed')""",(utc_now(),project_id))


def recover_interrupted():
    with _db() as db:
        db.execute("""UPDATE v2_agent_analysis_jobs SET status='blocked',finished_at=?,claim_hash=NULL,
          lease_hash=NULL,request_json=NULL WHERE status IN ('queued','claimed')""",(utc_now(),))


def _auth(db,project_id):
    row=db.execute("SELECT authorized FROM v2_analysis_auth WHERE project_id=?",(project_id,)).fetchone()
    return bool(row and row["authorized"])


def _row(db,job_id):
    row=db.execute("SELECT * FROM v2_agent_analysis_jobs WHERE job_id=?",(job_id,)).fetchone()
    if row is None:error(404,"AGENT_JOB_NOT_FOUND","Agent工单不存在。")
    return row


def _public(row):
    data=dict(row);out=json.loads(data.pop("output_json") or "{}")
    limits=json.loads(data.pop("limitations_json"))
    for key in ("request_json","claim_hash","lease_hash"):
        data.pop(key,None)
    data.update(provider=PROVIDER,model=MODEL,model_verified=False,worker_model_is_declaration=True,
                model_calls=None,input_tokens=None,output_tokens=None,inference_ms=None,advisory_only=True,
                drafts_require_review=True,cached=False,local_only=False,phase=data["status"])
    # 'submitted' is observable, not a verified count or inference duration.
    data["worker_submission_received"]=bool(data["submitted_at"])
    data["agent_execution_confirmed"]=False
    data["platform_model_calls"]=0
    data["calls"]=None
    for key in ("facts","hypotheses","suggestions","rules","conflicts","drafts","questions","impacts"):
        data[key]=out.get(key,[])
    data["source_ref_ids"]=sorted({r for h in data["hypotheses"] for r in h["source_ref_ids"]}
                                    | {s["source_ref_id"] for s in data["suggestions"]})
    data["evidence_ids"]=sorted({e for r in data["facts"]+data["hypotheses"]+data["suggestions"] for e in r["evidence_ids"]})
    data["trace_status"]=out.get("trace_status","not_requested")
    data["trace_evidence_ids"]=out.get("trace_evidence_ids",[])
    data["evidence_ids"]=sorted(set(data["evidence_ids"])|set(data["trace_evidence_ids"]))
    data["expand_regression"]=out.get("expand_regression",False)
    data["limitations"]=list(dict.fromkeys(limits+out.get("limitations",[])))
    if data["status"] in ("queued","claimed"):
        data["limitations"]+=["平台仅创建/领取工单；尚未保存已验证的模型结果。"]
    elif data["status"]=="expired":data["limitations"]+=["工单或领取租约已过期，未自动重试。"]
    elif data["status"]=="cancelled":data["limitations"]+=["工单已取消，迟到结果不会保存。"]
    return data


def get_agent_analysis(job_id):
    with _db() as db:
        _expire(db)
        return _public(_row(db,job_id))


def list_agent_analysis(run_id):
    with _db() as db:
        _expire(db)
        return [_public(r) for r in db.execute("SELECT * FROM v2_agent_analysis_jobs WHERE run_id=? ORDER BY created_at,job_id",(run_id,))]


def list_agent_analysis_readonly(run_id):
    """Report-safe snapshot reader; never initializes storage or changes jobs.

    Read the live SQLite database in read-only mode (including its committed
    WAL state). Expired leases are projected as expired for display only;
    the normal claim/submit lifecycle remains responsible for persisting
    terminal state and clearing capabilities. No token hashes or request
    bodies are even selected by this reader.
    """
    path=data_dir()/"upgrade.sqlite3"
    if not path.is_file():
        return []
    try:
        db=sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=10)
    except sqlite3.OperationalError:
        # A concurrent removal of a never-initialized sidecar is equivalent to
        # no data. Other access/corruption errors are not silently swallowed.
        if not path.is_file():
            return []
        raise
    try:
        db.row_factory=sqlite3.Row
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_agent_analysis_jobs'").fetchone() is None:
            return []
        public_fields=(
            "job_id,project_id,revision,run_id,case_id,task,status,created_at,"
            "claimed_at,submitted_at,finished_at,expires_at,worker_label,worker_model,"
            "input_digest,wire_digest,input_bytes,output_json,limitations_json,"
            "submission_digest,validation_ms"
        )
        now=time.time()
        out=[]
        for row in db.execute(
                "SELECT "+public_fields+" FROM v2_agent_analysis_jobs WHERE run_id=? ORDER BY created_at,job_id",
                (run_id,)):
            item=dict(row)
            if item["status"] in _ACTIVE and item["expires_at"] is not None and item["expires_at"]<=now:
                item["status"]="expired"
                # No persisted terminal event yet: do not fabricate finished_at.
            out.append(_public(item))
        return out
    finally:
        db.close()


def _sanitize(req):
    """Persist only a bounded redacted request (IDs, or approved input text)."""
    body=req.model_dump()
    # The baseline builder enforces task semantics and exact IDs.
    if req.requirements is not None:
        chunks=[p.strip() for p in re.split(r"\n\s*\n",req.requirements.replace("\r\n","\n")) if p.strip()]
        body["requirements"]="\n\n".join(la.redacted(p,400) for p in chunks[:24])
    for row in body["rules"]:
        for k in ("condition","action","expected"):row[k]=la.redacted(row[k],400)
        row["passage_ids"]=[la.redacted(p,100) for p in row["passage_ids"]]
    for row in body["targets"]:
        # reject rather than silently replace a target used as an identifier
        for k,n in (("test_id",120),("role",40),("name",240)):
            if row[k] is not None and la.redacted(row[k],n)!=row[k]:
                error(422,"SENSITIVE_TARGET","研究工单不发送敏感定位字段。")
    body["preview_digest"]=None
    return AgentRequest.model_validate(body,strict=True)


def _run_proof(req,data,identity):
    from .v2_runs import get_run,verified_evidence_path
    if not req.run_id:return {}
    run=get_run(req.run_id)
    if (run.get("project_id"),run.get("revision"),run.get("run_id"))!=(req.project_id,req.revision,req.run_id):
        error(404,"RUN_NOT_IN_REVISION","运行不属于固定项目快照。")
    proof={"status":run.get("functional_status"),"source_binding":run.get("source_binding"),
        "planned":run.get("planned_cases",[]),"case_status":[(r.get("case_id"),r.get("case_version"),r.get("status")) for r in run.get("cases",[])]}
    if req.task in ("T3","T4"):
        from .v2_cases import get_case,rule_digest
        case_id=identity["case_id"]
        rows=[r for r in run.get("planned_cases",[]) if r.get("case_id")==case_id]
        version=identity["case_version"]
        if len(rows)!=1 or rows[0].get("case_version")!=version or rows[0].get("rule_digest")!=identity["rule_digest"]:
            error(409,"AGENT_CASE_VERSION_CHANGED","运行固定用例版本不一致。")
        case=get_case(case_id,version)
        if case.get("review_state")!="approved" or case.get("project_id")!=req.project_id or rule_digest(case)!=identity["rule_digest"]:
            error(409,"AGENT_CASE_VERSION_CHANGED","用例审批或规则摘要不一致。")
        lookup={r["evidence_id"]:r for r in run.get("evidence",[]) if isinstance(r,dict) and r.get("evidence_id")}
        proof["evidence"]={}
        for obs in data["observations"]:
            actual=[r for r in run.get("observations",[]) if r.get("case_id")==case_id and r.get("case_version")==version
                    and r.get("assertion_id")==obs["assertion_id"] and r.get("step_id")==obs["step_id"] and r.get("status")=="FAIL"]
            if len(actual)!=1 or set(actual[0].get("evidence_ids",[]))!=set(obs["evidence_ids"]):
                error(422,"AGENT_EVIDENCE_REQUIRED","失败观察缺少完整证据。")
            kinds=set()
            for eid in obs["evidence_ids"]:
                row=lookup.get(eid)
                if not row or row.get("case_id")!=case_id or row.get("assertion_id")!=obs["assertion_id"]:
                    error(422,"AGENT_EVIDENCE_REQUIRED","证据与失败断言不匹配。")
                path=verified_evidence_path(req.run_id,eid)
                checksum=sha256(path.read_bytes()).hexdigest()
                if checksum!=row.get("sha256"):
                    error(422,"AGENT_EVIDENCE_REQUIRED","证据摘要无法校验。")
                kinds.add(row["kind"])
                proof["evidence"][eid]=checksum
            needed={"api_observation"} if str(obs["kind"]).startswith("api_") else {"observation","screenshot"}
            if not needed<=kinds:error(422,"AGENT_EVIDENCE_REQUIRED","缺少必要证据类型。")
    return proof


def _verified_refs(req,data):
    from .v2_source import get_source_detail
    key="candidates" if req.task=="T3" else "source_refs"
    rows=[]
    for row in data[key]:
        if not row.get("snippet") or not row.get("evidence_ids"):continue
        try:
            detail=get_source_detail(req.run_id,row["ref_id"])
            if (detail.get("project_id"),detail.get("revision"),detail.get("ref_id"))!=(req.project_id,req.revision,row["ref_id"]):continue
            if any(detail.get(k)!=row.get(k) for k in ("path","symbol","start_line","end_line","snippet_hash")):continue
            full=detail["snippet"]
            if sha256(full.encode()).hexdigest()!=row["snippet_hash"] or la.safe_snippet(row["path"],full)!=row["snippet"]:continue
            rows.append(row)
        except (HTTPException,ValueError,TypeError,KeyError,OSError):
            continue
    data[key]=rows
    if req.task=="T4":
        allowed={r["ref_id"] for r in rows}
        data["diagnosis"]=[h for h in data["diagnosis"] if set(h["source_ref_ids"])<=allowed]
    return bool(rows)


def _prepare(req):
    req=_sanitize(req)
    if req.include_runtime_trace and req.task not in ("T3","T5"):
        error(422,"TRACE_NOT_APPLICABLE","仅T3和T5接受可选运行时摘要。")
    data,case_id,limits,identity=api._build(req)
    proof=_run_proof(req,data,identity)
    policy={"mode":"model"}
    if req.task=="T3":policy["facts"]=api._program_facts(data)
    if req.task in ("T3","T4"):
        verified=(proof.get("source_binding")=="verified" and data.get("source_binding")=="verified" and _verified_refs(req,data))
        if not verified:
            policy["mode"]="program_facts" if req.task=="T3" else "program_blocked"
            data["candidates" if req.task=="T3" else "source_refs"]=[]
            limits.append(api._UNVERIFIED_FACTS if req.task=="T3" else api._UNVERIFIED_PATCH)
    if req.task=="T5":
        policy.update(identity["t5_safety"]);before=la.digest(data)
    if policy["mode"]=="model":api._budget(req.task,data,limits)
    if req.task=="T5" and before!=la.digest(data):policy["relations_truncated"]=True

    trace_status="not_requested";trace_ids={};trace_summary=[]
    trace_proof={}
    system=la.prompt(req.task) if policy["mode"]=="model" else ""
    wire,aliases=la.compact_payload(req.task,data) if policy["mode"]=="model" else ({},{})
    schema=la.response_schema(req.task,aliases,wire) if policy["mode"]=="model" else {}

    def measured(w,s,p):
        return len(s.encode())+len(la.canonical(w).encode()),len(la.canonical(p).encode())

    def fits(w,s,p):
        n,m=measured(w,s,p)
        return n+la.MAX_OUTPUT+128<=la.MAX_CONTEXT and n+m<=12288

    if req.include_runtime_trace:
        trace_status="unavailable"
        if policy["mode"]!="model":
            trace_status="not_sent"
            limits.append("无已核实源码归因/外部模型路径，运行时摘要未发送。")
        else:
            from .agent_trace_summary import collect
            summary=collect(req.run_id,req.project_id,req.revision,case_id,
                            [r["case_id"] for r in data.get("cases",[])])
            limits.extend(summary["limitations"])
            # Trace evidence belongs to the same current fixed run/case. A
            # distinct optional top-level citation prevents replacing the
            # independently verified functional observation evidence.
            if summary["rows"] and len(summary["evidence"])==1:
                trace_proof=summary["evidence"]
                mapped={"TR1":next(iter(trace_proof))}
                extra="\n运行时摘要仅为客户端事件顺序、不证明因果；可选 trace_evidence_ids=[TR1]，功能断言和源码引用仍用原字段。"
                trial=deepcopy(data)
                rows=deepcopy(summary["rows"])
                # Remove lower-ranked source candidates only if necessary;
                # never remove functional failure observations/evidence or
                # the last code candidate to fit optional trace metadata.
                while rows:
                    w,a=la.compact_payload(req.task,trial)
                    p=la.response_schema(req.task,a,w)
                    p["properties"]["trace_evidence_ids"]={"type":"array","items":{"type":"string","enum":["TR1"]},"maxItems":1,"uniqueItems":True}
                    w["trace_summary"]=[{**r,"evidence_id":"TR1"} for r in rows]
                    if fits(w,system+extra,p):
                        pruned=trial!=data
                        data=trial;wire=w;aliases=a;schema=p;system+=extra
                        trace_status="included";trace_ids=mapped;trace_summary=w["trace_summary"]
                        if len(rows)<len(summary["rows"]) or pruned:
                            limits.append("运行时摘要受预算限制，仅发送部分关系。")
                        break
                    if req.task=="T3" and len(trial.get("candidates",[]))>1:
                        trial["candidates"].pop()
                        # Existing aliases are regenerated from this subset.
                        limits.append("为保留功能证据及运行摘要，删去较低排序的源码候选。")
                    elif len(rows)>1:
                        # Retain the failure assertion; otherwise retain the
                        # only remaining verified relation.
                        rows=[rows[-1]]
                    else:rows=[]
                if trace_status!="included":
                    trace_status="budget_omitted";trace_proof={}
                    limits.append("运行时摘要预算不足，未发送；原功能证据保留。")
    size=len(system.encode())+len(la.canonical(wire).encode()) if policy["mode"]=="model" else 0
    fitted=policy["mode"]!="model" or fits(wire,system,schema)
    wire_digest=la.digest({"system_prompt":system,"model_input":wire,"response_schema":schema})
    identity["related_job_id"]=req.related_job_id
    digest=la.digest({"protocol":PROTOCOL,"provider":PROVIDER,"model":MODEL,"identity":identity,"data":data,
                      "proof":proof,"policy":policy,"wire":wire_digest,
                      "trace_requested":req.include_runtime_trace,"trace_status":trace_status,"trace_proof":trace_proof})
    return {"request":req,"data":data,"case_id":case_id,"limits":list(dict.fromkeys(limits)),
            "policy":policy,"wire":wire,"aliases":aliases,"system":system,"schema":schema,
            "size":size,"fitted":fitted,"digest":digest,"wire_digest":wire_digest,
            "trace_status":trace_status,"trace_summary":trace_summary,"trace_ids":trace_ids}


def _initial(plan):
    return {"facts":plan["policy"].get("facts",[]),"hypotheses":[],
            "trace_status":plan.get("trace_status","not_requested")}


@router.post("/preview")
def preview(req:AgentRequest,request:Request):
    _loopback(request)
    plan=_prepare(req)
    allowed=api._authorized(req.project_id)
    status=("blocked" if not enabled() or not plan["fitted"] or plan["policy"]["mode"]=="program_blocked" else
            "authorization_required" if not allowed else "consent_required" if not req.cloud_consent else "ready")
    limits=plan["limits"]+([] if enabled() else ["Agent工单模式默认关闭。"])
    return {"provider":PROVIDER,"model":MODEL,"project_id":req.project_id,"revision":req.revision,
            "run_id":req.run_id,"case_id":plan["case_id"],"task":req.task,"status":status,"authorized":allowed,
            "cloud_consent":req.cloud_consent,"enabled":enabled(),"preview_digest":plan["digest"],
            "wire_digest":plan["wire_digest"],"model_input":plan["wire"],"response_schema":plan["schema"],
            "system_prompt":plan["system"],"input_bytes":plan["size"],"limitations":limits,
            "omissions":plan["limits"],"local_only":False,"mode":plan["policy"]["mode"],
            "requires_trusted_operator":True,"automatic_cloud_call":False,
            "trace_status":plan["trace_status"],"trace_summary":plan["trace_summary"]}


@router.post("/jobs",status_code=202)
def create_job(req:AgentRequest,request:Request):
    _loopback(request)
    if not enabled() or not req.cloud_consent or not req.preview_digest or not api._authorized(req.project_id):
        error(403,"AGENT_NOT_AUTHORIZED","需启用Agent工单、项目授权并逐次确认预览及外部传输。")
    plan=_prepare(req)
    if req.preview_digest!=plan["digest"]:error(409,"PREVIEW_CHANGED","工单输入已变化，请重新预览。")
    initial="queued";limits=plan["limits"];mode=plan["policy"]["mode"]
    if mode=="program_facts":initial="complete"
    elif mode=="program_blocked" or not plan["fitted"]:initial="blocked"
    if not plan["fitted"]:limits=limits+["必要资料超出工单输入预算，未创建外部执行请求。"]
    token=_new_token() if initial=="queued" else None
    job_id=new_id("agentanalysis")
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        _expire(db)
        if not enabled() or not _auth(db,req.project_id):
            error(403,"AGENT_NOT_AUTHORIZED","Agent授权已撤销。")
        if initial=="queued" and db.execute("SELECT count(*) FROM v2_agent_analysis_jobs WHERE status IN ('queued','claimed')").fetchone()[0]>=MAX_ACTIVE:
            error(429,"AGENT_QUEUE_FULL","Agent工单队列已满。")
        db.execute("""INSERT INTO v2_agent_analysis_jobs
            (job_id,project_id,revision,run_id,case_id,task,status,created_at,finished_at,expires_at,claim_hash,
            input_digest,wire_digest,input_bytes,request_json,output_json,limitations_json)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (job_id,req.project_id,req.revision,req.run_id,plan["case_id"],req.task,initial,utc_now(),
            None if token else utc_now(),time.time()+QUEUE_TTL if token else None,_hash(token) if token else None,
            plan["digest"],plan["wire_digest"],plan["size"],
            la.canonical(plan["request"].model_dump()) if token else None,la.canonical(_initial(plan)),la.canonical(limits)))
    result=get_agent_analysis(job_id)
    if token:result["claim_capability"]=token
    return result


@router.get("/jobs")
def jobs(project_id:str,request:Request,run_id:str|None=None):
    _loopback(request);api._project(project_id)
    if run_id:
        from .v2_runs import get_run
        if get_run(run_id).get("project_id")!=project_id:error(404,"RUN_NOT_IN_PROJECT","运行不属于项目。")
    with _db() as db:
        _expire(db)
        rows=db.execute("SELECT * FROM v2_agent_analysis_jobs WHERE project_id=?"+(" AND run_id=?" if run_id else "")+
            " ORDER BY created_at DESC LIMIT 100",(project_id,run_id) if run_id else (project_id,))
        return [_public(r) for r in rows]


@router.get("/jobs/{job_id}")
def detail(job_id:str,request:Request):
    _loopback(request);return get_agent_analysis(job_id)


def _rebuild(row):
    req=AgentRequest.model_validate(json.loads(row["request_json"]),strict=True)
    plan=_prepare(req)
    if not plan["fitted"] or plan["policy"]["mode"]!="model" or plan["digest"]!=row["input_digest"] or plan["wire_digest"]!=row["wire_digest"]:
        raise GatewayError("工单预览、证据、规则或源码已变化。")
    return plan


def _terminal(db,job_id,status,limit=None):
    row=_row(db,job_id)
    limits=json.loads(row["limitations_json"])
    if limit:limits.append(limit)
    db.execute("""UPDATE v2_agent_analysis_jobs SET status=?,finished_at=?,claim_hash=NULL,lease_hash=NULL,
        request_json=NULL,limitations_json=? WHERE job_id=? AND status IN ('queued','claimed')""",
        (status,utc_now(),la.canonical(limits),job_id))


@router.post("/jobs/{job_id}/claim")
def claim(job_id:str,body:Claim,request:Request):
    _loopback(request)
    with _db() as db:
        _expire(db);row=dict(_row(db,job_id))
    if row["status"]!="queued":error(409,"AGENT_JOB_TERMINAL","工单不可领取或已领取。")
    if body.project_id and body.project_id!=row["project_id"]:error(404,"AGENT_JOB_NOT_FOUND","项目工单不存在。")
    if not _match(body.claim_capability,row["claim_hash"]):error(403,"AGENT_CAPABILITY_INVALID","领取能力无效。")
    if not enabled() or not api._authorized(row["project_id"]):error(403,"AGENT_NOT_AUTHORIZED","授权已撤销。")
    try:plan=_rebuild(row)
    except (GatewayError,HTTPException,ValueError,KeyError,TypeError):
        with _db() as db:_terminal(db,job_id,"blocked","工单证据或输入已变更，未领取。")
        error(409,"PREVIEW_CHANGED","工单已变化，请重新预览。")
    lease=_new_token()
    with _db() as db:
        db.execute("BEGIN IMMEDIATE");_expire(db)
        current=_row(db,job_id)
        if current["status"]!="queued" or not _match(body.claim_capability,current["claim_hash"]):
            error(409,"AGENT_JOB_TERMINAL","工单已被领取或取消。")
        if not enabled() or not _auth(db,row["project_id"]):error(403,"AGENT_NOT_AUTHORIZED","授权已撤销。")
        db.execute("""UPDATE v2_agent_analysis_jobs SET status='claimed',claimed_at=?,worker_label=?,expires_at=?,
            claim_hash=NULL,lease_hash=? WHERE job_id=?""",(utc_now(),body.worker_label,time.time()+LEASE_TTL,_hash(lease),job_id))
    return {**get_agent_analysis(job_id),"lease_capability":lease,"model_input":plan["wire"],
            "response_schema":plan["schema"],"system_prompt":plan["system"],"requires_trusted_operator":True,
            "trace_status":plan["trace_status"],
            "operator_notice":"仅将system_prompt、model_input和response_schema提供给已授权Agent。能力密钥、真实标识映射及工单其他字段不发送。"}


def _validate(plan,output):
    task=plan["request"].task
    output=dict(output)
    trace_refs=[]
    if "trace_evidence_ids" in output:
        if not plan.get("trace_ids"):
            raise GatewayError("本工单没有可引用的运行时摘要。")
        raw=output.pop("trace_evidence_ids")
        if (not isinstance(raw,list) or len(raw)!=len(set(r for r in raw if isinstance(r,str)))
                or any(not isinstance(r,str) or r not in plan["trace_ids"] for r in raw)):
            raise GatewayError("运行时证据引用不存在或重复。")
        trace_refs=[plan["trace_ids"][r] for r in raw]
    encoded=la.canonical(output)
    if len(encoded.encode())>16000:raise GatewayError("Agent返回超出允许大小。")
    alias=la.validate_output(task,plan["wire"],encoded)
    restored=la.restore_references(alias,plan["aliases"])
    checked=la.validate_output(task,plan["data"],la.canonical(restored))
    if task in ("T3","T4"):
        refs={r["ref_id"]:r for r in plan["data"]["candidates" if task=="T3" else "source_refs"]}
        for result in checked["hypotheses" if task=="T3" else "suggestions"]:
            ids=result["source_ref_ids"] if task=="T3" else [result["source_ref_id"]]
            for ref_id in ids:
                if not set(result["evidence_ids"])&set(refs[ref_id]["evidence_ids"]):
                    raise GatewayError("Agent归因或修改未关联当前候选的失败证据。")
            if task=="T4" and result["before"] is not None:
                from .v2_source import get_source_detail
                detail=get_source_detail(plan["request"].run_id,result["source_ref_id"])
                if detail.get("snippet_hash")!=refs[result["source_ref_id"]].get("snippet_hash") or detail["snippet"].count(result["before"])!=1:
                    raise GatewayError("修改原文在完整固定符号中不能唯一匹配。")
    result=api._postvalidate(task,plan["data"],checked,plan["request"].project_id,plan["policy"])
    if trace_refs:result["trace_evidence_ids"]=trace_refs
    result["trace_status"]=plan["trace_status"]
    return result


@router.post("/jobs/{job_id}/submit")
async def submit(job_id:str,request:Request):
    _loopback(request)
    # Exhaustive decoder rejects duplicate member names and non-finite JSON.
    try:
        raw=await request.body()
        if len(raw)>24000:raise ValueError
        envelope=_exhaustive_json(raw.decode("utf-8"))
        lease=envelope.get("lease_capability")
        if not isinstance(lease,str) or not re.fullmatch(_KEY,lease):raise ValueError
    except (GatewayError,ValidationError,ValueError,UnicodeError):
        error(422,"AGENT_RESPONSE_INVALID","提交必须是完整且严格的JSON，未保存。")
    try:
        body=Submit.model_validate(envelope,strict=True)
        digest=la.digest(body.output)
    except (ValidationError,ValueError,TypeError,RecursionError):
        body=None;digest=None
    with _db() as db:
        db.execute("BEGIN IMMEDIATE");_expire(db)
        row=dict(_row(db,job_id))
        if row["status"]!="claimed" or row["submitted_at"]:error(409,"AGENT_JOB_TERMINAL","工单未领取、已过期或已提交。")
        project=envelope.get("project_id")
        if project is not None and project!=row["project_id"]:error(404,"AGENT_JOB_NOT_FOUND","项目工单不存在。")
        if not _match(lease,row["lease_hash"]):error(403,"AGENT_CAPABILITY_INVALID","租约能力无效。")
        if not enabled() or not _auth(db,row["project_id"]):error(403,"AGENT_NOT_AUTHORIZED","授权已撤销。")
        # Consume the single-use lease before validating model output. Invalid
        # content is terminal, not a free retry of the same external request.
        submitted=utc_now()
        db.execute("""UPDATE v2_agent_analysis_jobs SET lease_hash=NULL,submitted_at=?,worker_model=?,
            submission_digest=? WHERE job_id=?""",(submitted,body.worker_model if body else None,digest,job_id))
    started=time.monotonic()
    try:
        if body is None:raise GatewayError("Agent提交结构非法。")
        plan=_rebuild(row)
        output=_validate(plan,body.output)
        _rebuild(row)
    except (GatewayError,HTTPException,ValueError,KeyError,TypeError,RecursionError):
        with _db() as db:_terminal(db,job_id,"blocked","Agent输出未通过完整结构、引用、原文或证据复验；未保存模型建议。")
        error(422,"AGENT_RESPONSE_INVALID","Agent结果未通过严格核验，工单已阻止且不会重试。")
    with _db() as db:
        db.execute("BEGIN IMMEDIATE");_expire(db)
        current=_row(db,job_id)
        if current["status"]!="claimed" or current["submitted_at"]!=submitted:
            error(409,"AGENT_JOB_TERMINAL","工单已取消或过期，未保存结果。")
        if not enabled() or not _auth(db,row["project_id"]):
            _terminal(db,job_id,"cancelled","授权已撤销。")
            result="denied"
        else:
            db.execute("""UPDATE v2_agent_analysis_jobs SET status='complete',finished_at=?,request_json=NULL,
                output_json=?,validation_ms=? WHERE job_id=?""",
                (utc_now(),la.canonical(output),round((time.monotonic()-started)*1000),job_id))
            result="complete"
    if result!="complete":error(403,"AGENT_NOT_AUTHORIZED","授权已撤销，未保存结果。")
    return get_agent_analysis(job_id)


@router.post("/jobs/{job_id}/cancel")
def cancel(job_id:str,request:Request):
    _loopback(request)
    with _db() as db:
        db.execute("BEGIN IMMEDIATE");_expire(db)
        row=_row(db,job_id)
        if row["status"] in _ACTIVE:_terminal(db,job_id,"cancelled")
        elif row["status"]!="cancelled":error(409,"AGENT_JOB_TERMINAL","工单已经结束。")
    return get_agent_analysis(job_id)

# Import after the independent schema and router are defined, so importing this
# module directly (e.g. report reader) never creates a circular initialization.
from . import v2_analysis as api
