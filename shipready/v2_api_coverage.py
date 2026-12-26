"""Operator-reviewed API inventory and runtime-observed HTTP coverage.

Registration never requests an API. Persist only bounded endpoint metadata.
Coverage reads verified runtime trace events, not source guesses or verdicts.
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Body

from .v2_common import connect, error, new_id, utc_now
from .v2_projects import get_revision
from .runtime_trace import SENSITIVE_VALUE

router = APIRouter()
_METHODS = {"GET","HEAD","POST","PUT","PATCH","DELETE","OPTIONS"}
_ID = re.compile(r"apiinv_[0-9a-f]{32}\Z")
_SEGMENT = re.compile(r"[A-Za-z0-9._~-]{1,120}\Z",re.ASCII)
_PARAMETER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_.-]{0,63})\}\Z",re.ASCII)
_OPERATION = re.compile(r"[A-Za-z_][A-Za-z0-9_.:-]{0,149}\Z",re.ASCII)
_MAX_BODY = 4*1024*1024
_MAX_ENDPOINTS = 400
_MAX_BATCHES = 40
_MAX_VERSIONS = 100
_MAX_INVENTORY = 1000
_STARTS = {"api_request","request_start"}
_LIFECYCLE = _STARTS | {"upstream_start","upstream_response","upstream_error","api_response","api_finished",
                        "api_failed","request_response","request_finished","request_failed",
                        "request_blocked","redirect_blocked"}


def _check(condition, message, field=None):
    if not condition:
        error(422,"INVALID_API_INVENTORY",message,field)


def _json(value):
    try:
        text=json.dumps(value,ensure_ascii=False,separators=(",",":"),allow_nan=False)
        if len(text.encode("utf-8"))>_MAX_BODY:
            error(413,"API_INVENTORY_LIMIT","API 目录输入超过 4 MiB 上限。")
        return text
    except (TypeError,ValueError,UnicodeError,RecursionError):
        error(422,"INVALID_API_INVENTORY","API 目录必须为有效有限 JSON。")


def _label(value,field,limit,optional=False):
    if value is None and optional:
        return None
    _check(isinstance(value,str) and bool(value.strip()),"需要非空文字。",field)
    if len(value)>limit:
        error(413,"API_INVENTORY_LIMIT","目录文字字段超过长度限制。",field)
    _check(not any(ord(c)<32 or 0xD800<=ord(c)<=0xDFFF for c in value),"文字字段包含不支持的控制字符。",field)
    _check(not SENSITIVE_VALUE.search(value),"不得在目录元数据中登记凭据或敏感值。",field)
    return value.strip()


def _version(value,field="version"):
    _check(type(value) is int and 1<=value<=_MAX_VERSIONS,"必须指定有效目录版本。",field)
    return value


def _segments(path,templates=True):
    if not isinstance(path,str) or not path.startswith("/") or path.startswith("//") or len(path)>240:
        return None
    if path=="/":
        return ()
    parts=path[1:].split("/")
    if parts[-1]=="":
        parts=parts[:-1]+[""]  # trailing slash is an explicit routing distinction
    parameters=set()
    for i,part in enumerate(parts):
        if part=="" and i==len(parts)-1:
            continue
        param=_PARAMETER.fullmatch(part) if templates else None
        if param:
            if param.group(1) in parameters:
                return None
            parameters.add(param.group(1))
        elif not _SEGMENT.fullmatch(part) or part in {".",".."}:
            return None
    return tuple(parts)


def _path(path,templates=True):
    parsed=_segments(path,templates)
    _check(parsed is not None and not SENSITIVE_VALUE.search(path),
           "仅支持无查询、无主机、无转义的安全绝对路径；参数必须占据完整路径段。","path_template")
    return path


def _shape(path):
    return tuple("{}" if _PARAMETER.fullmatch(s) else s for s in _segments(path))


def _match(template,actual):
    left,right=_segments(template),_segments(actual,False)
    return left is not None and right is not None and len(left)==len(right) and all(
        a==b or (_PARAMETER.fullmatch(a) and bool(b)) for a,b in zip(left,right))


def _endpoint(raw):
    _check(isinstance(raw,dict) and not set(raw)-{"method","path_template","operation_id","purpose"},
           "接口登记仅接受方法、路径模板、操作标识和简短用途。","endpoints")
    method=raw.get("method")
    _check(isinstance(method,str) and method in _METHODS,"不支持的 HTTP 方法。","method")
    path=_path(raw.get("path_template"))
    op=raw.get("operation_id")
    if op is not None:
        _check(isinstance(op,str) and bool(_OPERATION.fullmatch(op)) and not SENSITIVE_VALUE.search(op),
               "操作标识格式不正确或包含敏感值。","operation_id")
    purpose=_label(raw.get("purpose"),"purpose",240,optional=True)
    return {"method":method,"path_template":path,"operation_id":op,"purpose":purpose}


def _dedup(entries):
    keys=set();opids=set()
    for item in entries:
        key=item["method"],_shape(item["path_template"])
        if key in keys:
            error(409,"DUPLICATE_API_ENDPOINT","目录存在重复或仅参数名不同的等价接口。")
        keys.add(key)
        if item["operation_id"]:
            if item["operation_id"] in opids:
                error(409,"DUPLICATE_OPERATION_ID","目录存在重复 operationId，请人工核验。")
            opids.add(item["operation_id"])


def _server_prefix(servers,revision):
    """Return one safe relative server prefix; never fetch or expand variables."""
    if servers is None:
        return ""
    _check(isinstance(servers,list) and 1<=len(servers)<=20,"OpenAPI servers 必须是有限非空列表。","openapi.servers")
    prefixes=set()
    service=revision.get("service") or {}
    for server in servers:
        _check(isinstance(server,dict) and isinstance(server.get("url"),str),"OpenAPI server URL 格式错误。","openapi.servers")
        url=server["url"]
        _check(len(url)<=300 and not any(c in url for c in "{}\\") and not any(c.isspace() for c in url),
               "不解析服务器变量、转义或模糊地址。","openapi.servers")
        try:
            parsed=urlsplit(url)
            port=parsed.port
        except ValueError:
            error(422,"INVALID_API_SERVER","OpenAPI 服务器地址不合法。")
        _check(not parsed.query and not parsed.fragment and parsed.username is None and parsed.password is None,
               "OpenAPI server 不得含查询、片段或凭据。","openapi.servers")
        if parsed.scheme or parsed.netloc:
            _check(parsed.scheme in {"http","https"} and parsed.hostname in {"127.0.0.1","localhost","::1"},
                   "拒绝外部或非 HTTP OpenAPI server；未发起请求。","openapi.servers")
            if service.get("authorized") is True:
                base=urlsplit(service["base_url"])
                server_host="127.0.0.1" if parsed.hostname=="localhost" else parsed.hostname
                actual_port=port or (443 if parsed.scheme=="https" else 80)
                base_port=base.port or (443 if base.scheme=="https" else 80)
                _check((parsed.scheme,server_host,actual_port)==(base.scheme,base.hostname,base_port),
                       "OpenAPI server 与该版本登记回环服务不一致。","openapi.servers")
        prefix=parsed.path or "/"
        _path(prefix,templates=False)
        prefixes.add(prefix.rstrip("/"))
    _check(len(prefixes)==1,"多个不同 server 路径前缀存在歧义，须人工选择。","openapi.servers")
    return next(iter(prefixes))


def _extract(document,revision):
    _check(isinstance(document,dict) and isinstance(document.get("openapi"),str) and document["openapi"].startswith("3.")
           and isinstance(document.get("paths"),dict),"需要本地提供的 OpenAPI 3.x JSON paths 对象。","openapi")
    paths=document["paths"]
    if len(paths)>2000:
        error(413,"API_INVENTORY_LIMIT","OpenAPI 路径条目超过上限。")
    root_prefix=_server_prefix(document.get("servers"),revision)
    result=[];ignored=Counter()
    if document.get("webhooks"):
        ignored["WEBHOOKS_NOT_IMPORTED"]+=1
    for path,path_item in paths.items():
        _path(path)
        _check(isinstance(path_item,dict),"OpenAPI 路径内容必须为对象。","openapi.paths")
        if "$ref" in path_item:
            ignored["PATH_REFERENCE_NOT_RESOLVED"]+=1
            continue
        prefix=_server_prefix(path_item["servers"],revision) if "servers" in path_item else root_prefix
        for method,operation in path_item.items():
            if not isinstance(method,str) or method.upper() not in _METHODS:
                if method not in {"parameters","summary","description","servers"} and not str(method).startswith("x-"):
                    ignored["NON_SUPPORTED_HTTP_OPERATION"]+=1
                continue
            _check(isinstance(operation,dict),"OpenAPI HTTP operation 必须为对象。","openapi.paths")
            if "$ref" in operation:
                ignored["OPERATION_REFERENCE_NOT_RESOLVED"]+=1
                continue
            op_prefix=_server_prefix(operation["servers"],revision) if "servers" in operation else prefix
            op=operation.get("operationId")
            if not isinstance(op,str) or not _OPERATION.fullmatch(op) or SENSITIVE_VALUE.search(op):
                if op is not None:ignored["OPERATION_ID_OMITTED"]+=1
                op=None
            purpose=operation.get("summary")
            if (not isinstance(purpose,str) or not purpose.strip() or len(purpose)>240
                or SENSITIVE_VALUE.search(purpose) or any(ord(c)<32 or 0xD800<=ord(c)<=0xDFFF for c in purpose)):
                if purpose is not None:ignored["SUMMARY_OMITTED"]+=1
                purpose=None
            result.append(_endpoint({"method":method.upper(),"path_template":op_prefix+path,
                                     "operation_id":op,"purpose":purpose}))
            if len(result)>_MAX_ENDPOINTS:
                error(413,"API_INVENTORY_LIMIT","目录接口数量超过上限。")
    _check(bool(result),"OpenAPI 没有可登记的明确 HTTP 接口。","openapi.paths")
    _dedup(result)
    return result,[{"reason":reason,"count":count} for reason,count in sorted(ignored.items())]


@contextmanager
def _db(init=True):
    conn=connect()
    try:
        if init:
            conn.execute("""CREATE TABLE IF NOT EXISTS v2_api_inventories(
                project_id TEXT NOT NULL, inventory_id TEXT NOT NULL, version INTEGER NOT NULL,
                revision TEXT NOT NULL, document TEXT NOT NULL, entries_json TEXT NOT NULL, ignored_json TEXT NOT NULL,
                review_state TEXT NOT NULL CHECK(review_state IN('draft','approved','retired')),
                created_at TEXT NOT NULL, reviewed_at TEXT,
                PRIMARY KEY(project_id,inventory_id,version),UNIQUE(inventory_id,version))""")
            conn.execute("""CREATE INDEX IF NOT EXISTS v2_api_inventory_project_revision_idx
                ON v2_api_inventories(project_id,revision,inventory_id,version)""")
            conn.commit()
        yield conn
    finally:
        conn.close()


def _has_table(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_api_inventories'").fetchone() is not None


def _view(row):
    if row is None:
        error(404,"API_INVENTORY_NOT_FOUND","接口目录或版本不存在。")
    return {"project_id":row["project_id"],"inventory_id":row["inventory_id"],"version":row["version"],
            "revision":row["revision"],"document":row["document"],"entries":json.loads(row["entries_json"]),
            "ignored":json.loads(row["ignored_json"]),"review_state":row["review_state"],
            "created_at":row["created_at"],"reviewed_at":row["reviewed_at"]}


def _load(conn,project_id,inventory_id,version=None):
    if not isinstance(inventory_id,str) or not _ID.fullmatch(inventory_id):
        error(404,"API_INVENTORY_NOT_FOUND","接口目录或版本不存在。")
    if version is None:
        return conn.execute("""SELECT * FROM v2_api_inventories WHERE project_id=? AND inventory_id=?
            ORDER BY version DESC LIMIT 1""",(project_id,inventory_id)).fetchone()
    return conn.execute("SELECT * FROM v2_api_inventories WHERE project_id=? AND inventory_id=? AND version=?",
                        (project_id,inventory_id,version)).fetchone()


def create_inventory(project_id,payload,openapi=False):
    _check(isinstance(payload,dict) and not set(payload)-{"revision","document","openapi" if openapi else "endpoints",
                                                         "inventory_id","base_version"},"目录请求字段无效。")
    _json(payload)
    revision=payload.get("revision")
    _check(isinstance(revision,str) and 1<=len(revision)<=128,"必须明确项目版本。","revision")
    project=get_revision(project_id,revision)
    document=_label(payload.get("document"),"document",300)
    if openapi:
        entries,ignored=_extract(payload.get("openapi"),project)
    else:
        raw=payload.get("endpoints")
        _check(isinstance(raw,list) and bool(raw),"手工登记需要明确接口列表。","endpoints")
        if len(raw)>_MAX_ENDPOINTS:
            error(413,"API_INVENTORY_LIMIT","目录接口数量超过上限。")
        entries=[_endpoint(endpoint) for endpoint in raw]
        _dedup(entries)
        ignored=[]
    ident,base=payload.get("inventory_id"),payload.get("base_version")
    _check((ident is None)==(base is None),"修订必须同时指定目录 ID 和基准版本。")
    with _db() as conn,conn:
        conn.execute("BEGIN IMMEDIATE")
        if ident is None:
            count=conn.execute("SELECT COUNT(DISTINCT inventory_id) FROM v2_api_inventories WHERE project_id=?",
                               (project_id,)).fetchone()[0]
            if count>=_MAX_BATCHES:error(409,"API_INVENTORY_LIMIT","该项目达到目录批次数量上限。")
            ident=new_id("apiinv");version=1
        else:
            base=_version(base,"base_version")
            old=_view(_load(conn,project_id,ident))
            if old["version"]!=base:error(409,"STALE_API_INVENTORY","目录已有更新版本，请刷新。")
            if base>=_MAX_VERSIONS:error(409,"API_INVENTORY_LIMIT","目录达到版本数量上限。")
            version=base+1
        for entry in entries:
            entry["endpoint_id"]=new_id("apiop")
            entry["reference"]=f"{ident}@{version}:{entry['endpoint_id']}"
            entry["source"]=document
        conn.execute("INSERT INTO v2_api_inventories VALUES (?,?,?,?,?,?,?,'draft',?,NULL)",
                     (project_id,ident,version,revision,document,_json(entries),_json(ignored),utc_now()))
        return _view(_load(conn,project_id,ident,version))


def _reviewed(conn,project_id,revision):
    if not _has_table(conn):
        return {}
    rows=conn.execute("""SELECT * FROM v2_api_inventories WHERE project_id=? AND revision=?
        AND review_state IN ('approved','retired') ORDER BY inventory_id,version DESC""",(project_id,revision)).fetchall()
    result={}
    for row in rows:
        result.setdefault(row["inventory_id"],_view(row))
    return result


def list_inventory(project_id,revision):
    get_revision(project_id,revision)
    with _db(init=False) as conn:
        if not _has_table(conn):return []
        rows=conn.execute("""SELECT * FROM v2_api_inventories WHERE project_id=? AND revision=?
            ORDER BY inventory_id,version DESC""",(project_id,revision)).fetchall()
        latest={}
        for row in rows:
            latest.setdefault(row["inventory_id"],_view(row))
        reviewed=_reviewed(conn,project_id,revision)
        for ident,item in latest.items():
            active=reviewed.get(ident)
            item["current_approved_version"]=active["version"] if active and active["review_state"]=="approved" else None
        return sorted(latest.values(),key=lambda item:(item["created_at"],item["inventory_id"]),reverse=True)


def review_inventory(project_id,inventory_id,payload,state):
    _check(isinstance(payload,dict) and set(payload)=={"version"},"必须指定需人工确认或停用的目录版本。","version")
    version=_version(payload["version"])
    with _db() as conn,conn:
        conn.execute("BEGIN IMMEDIATE")
        item=_view(_load(conn,project_id,inventory_id,version))
        current=item["review_state"]
        if current==state:return item
        if state=="approved":
            if current=="retired":error(409,"API_INVENTORY_RETIRED","已停用目录须派生新版本。")
            reviewed=_reviewed(conn,project_id,item["revision"])
            if inventory_id in reviewed and reviewed[inventory_id]["version"]>version:
                error(409,"STALE_API_INVENTORY","该项目版本已有更新人工确认。")
            others=[e for ident,inventory in reviewed.items() if ident!=inventory_id and inventory["review_state"]=="approved"
                    for e in inventory["entries"]]
            if len(others)+len(item["entries"])>_MAX_INVENTORY:
                error(409,"API_INVENTORY_LIMIT","该项目版本批准的接口总数达到上限。")
            _dedup(others+item["entries"])
        elif state=="retired":
            if current!="approved":error(409,"API_INVENTORY_NOT_APPROVED","仅已批准目录可停用。")
        else:
            raise ValueError("Unknown review action")
        conn.execute("""UPDATE v2_api_inventories SET review_state=?,reviewed_at=? WHERE project_id=? AND inventory_id=? AND version=?""",
                     (state,utc_now(),project_id,inventory_id,version))
        return _view(_load(conn,project_id,inventory_id,version))


def _permitted_template(endpoint,service):
    if service.get("authorized") is not True:
        return False
    if endpoint["method"] not in service.get("allowed_methods",[]):
        return False
    prefix=(service.get("path_prefix") or "/").rstrip("/") or "/"
    a,b=_segments(endpoint["path_template"]),_segments(prefix,False)
    if a is None or b is None or len(a)<len(b):
        return False
    return all(x==y or bool(_PARAMETER.fullmatch(x)) for x,y in zip(a,b))


def _event_refs(events):
    return [{"event_id":e["event_id"],"evidence_id":e["evidence_id"],"kind":e["kind"],"seq":e["seq"]}
            for e in events]


def _request_summary(start,events):
    # get_trace has already verified scopes/bytes of every event document.
    # Correlate one lifecycle rather than inferring from a response alone.
    forwarded=[e for e in events if e["kind"]=="upstream_start"]
    responses=[e for e in events if e["kind"]=="upstream_response"]
    api=start["kind"]=="api_request"
    finish_kind="api_finished" if api else "request_finished"
    finishes=[e for e in events if e["kind"]==finish_kind]
    blocked=any(e["kind"] in {"upstream_error","api_failed","request_failed","request_blocked","redirect_blocked"} for e in events)
    same=all(all(e.get(k)==start.get(k) for k in ("case_id","case_version","request_id","method","path","source")) for e in events)
    status=responses[0].get("status") if len(responses)==1 else None
    if status is None:
        redirects=[e.get("status") for e in events if e["kind"]=="redirect_blocked"]
        if len(redirects)==1:status=redirects[0]
    if type(status) is not int or not 100<=status<=599:
        status=None
    complete=(same and not blocked and len(forwarded)==len(responses)==len(finishes)==1 and
              len([e for e in events if e["kind"] in _STARTS])==1 and status is not None and
              start["seq"]<forwarded[0]["seq"]<responses[0]["seq"]<finishes[0]["seq"] and
              finishes[0].get("status")==status)
    return {"request_id":start["request_id"],"case_id":start["case_id"],"case_version":start.get("case_version"),
            "method":start["method"],"path":start["path"],"http_status":status,"forwarded":bool(forwarded),
            "completed":bool(complete),"trace_refs":_event_refs(events)}


def get_api_coverage(project_id,revision,run_id=None):
    from .v2_runs import get_trace,get_run
    _check(isinstance(revision,str) and 1<=len(revision)<=128,"必须明确项目版本。","revision")
    project=get_revision(project_id,revision)
    with _db(init=False) as conn:
        approved=[item for item in _reviewed(conn,project_id,revision).values() if item["review_state"]=="approved"]
    rows=[]
    for inventory in sorted(approved,key=lambda item:item["inventory_id"]):
        for entry in inventory["entries"]:
            rows.append({**entry,"inventory_id":inventory["inventory_id"],"version":inventory["version"],
                         "requests":[],"status":"UNKNOWN","reason":""})
    run=None;trace=None;selection="NO_RUN_SELECTED"
    if run_id is not None:
        _check(isinstance(run_id,str) and 1<=len(run_id)<=128,"运行标识无效。","run_id")
        run=get_run(run_id)
        if run["project_id"]!=project_id:
            error(409,"RUN_PROJECT_MISMATCH","不能查看其他项目的运行覆盖。")
        selection="EXPLICIT_RUN" if run["revision"]==revision else "RUN_REVISION_MISMATCH"
        if selection=="EXPLICIT_RUN":
            trace=get_trace(run_id)
            if trace.get("project_id")!=project_id or trace.get("revision")!=revision or trace.get("run_id")!=run_id:
                trace=None
    evidence_available=bool(trace and trace.get("evidence_ids"))
    incomplete_trace=(not evidence_available or bool(trace.get("missing_case_ids")) or
                      bool(trace.get("truncated")) or bool(run and run["status"] in {"QUEUED","RUNNING","CANCELLED","BLOCKED"}))
    hidden_methods=set();ambiguous=set()
    if trace is not None:
        groups=defaultdict(list)
        for event in trace.get("events",[]):
            if event.get("kind") in _LIFECYCLE and isinstance(event.get("request_id"),str):
                groups[(event["case_id"],event["request_id"])].append(event)
        for events in groups.values():
            events.sort(key=lambda e:e["seq"])
            starts=[e for e in events if e["kind"] in _STARTS]
            if len(starts)!=1:
                # Partial isolated response may be real, but must not be
                # attributed to an endpoint without its start correlation.
                for event in events:
                    if event.get("method") in _METHODS and event.get("source") in {"api_step","browser"}:
                        hidden_methods.add(event["method"])
                continue
            start=starts[0]
            api=(start["kind"]=="api_request" and start.get("source")=="api_step") or (
                start["kind"]=="request_start" and start.get("source")=="browser" and start.get("resource_type") in {"xhr","fetch"})
            if not api:
                # Document, script, CSS, image, font, etc. are not API coverage.
                if start.get("source")=="browser" and start.get("resource_type") is None:
                    hidden_methods.add(start.get("method"))
                continue
            method,path=start.get("method"),start.get("path")
            if path=="[outside-scope]":
                continue
            if _segments(path,False) is None:
                hidden_methods.add(method)
                continue
            matches=[row for row in rows if row["method"]==method and _match(row["path_template"],path)]
            if len(matches)>1:
                ambiguous.update(row["endpoint_id"] for row in matches)
                for row in matches:
                    note=_request_summary(start,events)
                    note["ambiguous"]=True
                    row["requests"].append(note)
            elif len(matches)==1:
                matches[0]["requests"].append(_request_summary(start,events))
    service=project.get("service") or {}
    for row in rows:
        requests=row["requests"]
        if selection!="EXPLICIT_RUN":
            status,reason="UNKNOWN",selection
        elif row["endpoint_id"] in ambiguous:
            status,reason="UNKNOWN","AMBIGUOUS_PATH_TEMPLATE"
        elif not _permitted_template(row,service):
            status,reason="UNKNOWN","OUTSIDE_REGISTERED_TARGET_SCOPE"
        elif requests and any(not item["completed"] for item in requests):
            status,reason="INCOMPLETE","REQUEST_WITHOUT_VERIFIED_HTTP_COMPLETION"
        elif requests:
            if all(200<=item["http_status"]<300 for item in requests):
                status,reason="OBSERVED_HTTP_SUCCESS","VERIFIED_HTTP_2XX_COMPLETION"
            else:
                status,reason="OBSERVED_HTTP_ERROR","VERIFIED_HTTP_NON_2XX_COMPLETION"
        elif incomplete_trace or row["method"] in hidden_methods:
            status,reason="UNKNOWN","TRACE_MISSING_TRUNCATED_OR_PATH_WITHHELD"
        else:
            status,reason="NOT_TESTED","NO_MATCHING_AUTHORIZED_API_REQUEST_IN_TRACE"
        row.update(status=status,reason=reason)
    labels=("OBSERVED_HTTP_SUCCESS","OBSERVED_HTTP_ERROR","NOT_TESTED","INCOMPLETE","UNKNOWN")
    counts={"approved_total":len(rows),**{s:sum(row["status"]==s for row in rows) for s in labels}}
    return {"project_id":project_id,"revision":revision,"run_id":run_id,"run_selection":selection,
            "run_revision":run["revision"] if run else None,"run_status":run["status"] if run else None,
            "trace_available":evidence_available,"trace_truncated":bool(trace and trace.get("truncated")),
            "counts":counts,"rows":rows,"limitations":[
                "分母仅为该项目版本人工批准的显式 HTTP 接口目录，未登记接口不推断。",
                "仅认已核验追踪中明确 API 步骤或浏览器 fetch/XHR 的实际回环转发与响应完成；普通页面/资源不计。",
                "HTTP 2xx/non-2xx 仅为传输层实测观察，不等同于业务规则 PASS/FAIL。forwarded 指实际转发尝试。",
                "路径被安全隐去、模板多重匹配、追踪缺失或截断等情况不补造请求；未命中项标未知。"]}


@router.post("/knowledge/projects/{project_id}/api-inventory",status_code=201)
def manual_route(project_id:str,payload:dict=Body(...)):
    return create_inventory(project_id,payload)


@router.post("/knowledge/projects/{project_id}/api-inventory/import",status_code=201)
def openapi_route(project_id:str,payload:dict=Body(...)):
    return create_inventory(project_id,payload,openapi=True)


@router.get("/knowledge/projects/{project_id}/api-inventory")
def list_route(project_id:str,revision:str):
    return list_inventory(project_id,revision)


@router.get("/knowledge/projects/{project_id}/api-inventory/{inventory_id}")
def detail_route(project_id:str,inventory_id:str,version:int|None=None):
    if version is not None:_version(version)
    with _db() as conn:return _view(_load(conn,project_id,inventory_id,version))


@router.get("/knowledge/projects/{project_id}/api-inventory/{inventory_id}/versions")
def versions_route(project_id:str,inventory_id:str):
    with _db() as conn:
        _view(_load(conn,project_id,inventory_id))
        return [_view(row) for row in conn.execute("""SELECT * FROM v2_api_inventories WHERE project_id=? AND inventory_id=?
            ORDER BY version DESC""",(project_id,inventory_id)).fetchall()]


@router.post("/knowledge/projects/{project_id}/api-inventory/{inventory_id}/revisions",status_code=201)
def revisions_route(project_id:str,inventory_id:str,payload:dict=Body(...)):
    _check("inventory_id" not in payload,"目录 ID 已由路径固定。")
    return create_inventory(project_id,{**payload,"inventory_id":inventory_id},openapi="openapi" in payload)


@router.post("/knowledge/projects/{project_id}/api-inventory/{inventory_id}/approve")
def approve_route(project_id:str,inventory_id:str,payload:dict=Body(...)):
    return review_inventory(project_id,inventory_id,payload,"approved")


@router.post("/knowledge/projects/{project_id}/api-inventory/{inventory_id}/retire")
def retire_route(project_id:str,inventory_id:str,payload:dict=Body(...)):
    return review_inventory(project_id,inventory_id,payload,"retired")


@router.get("/knowledge/projects/{project_id}/api-coverage")
def coverage_route(project_id:str,revision:str,run_id:str|None=None):
    return get_api_coverage(project_id,revision,run_id)
