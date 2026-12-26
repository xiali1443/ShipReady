"""Bounded evidence trace of the executor, not instrumentation of the target backend.

Only the intercepting browser/HTTP client and approved execution observations
produce events. Raw URLs, bodies, credentials, arbitrary console text and
arbitrary DOM are deliberately not persisted. The optional synthetic policy
permits exact approved field values, never wildcard collection.
"""
from __future__ import annotations
import asyncio
import json
import re
import time
from collections import Counter
from urllib.parse import parse_qsl, urlsplit
from typing import Any
from .v2_common import new_id, utc_now
from .backend_trace_ingest import (REQUEST_ID_RE, SPAN_ID_RE, MAX_SPANS, INVALID_REASONS, MISSING_REASONS,
    EnvelopeError, decode_header, validate_spans, is_safe_span_name)

SOURCE = "shipready.runtime_trace.v1"
MAX_CASE_EVENTS = 600
MAX_RUN_EVENTS = 4000
MAX_CASE_BYTES = 384 * 1024
MAX_RUN_BYTES = 3 * 1024 * 1024
# Service-reported evidence must never consume the pre-existing client
# timeline budget needed for actual request/DOM verification.
MAX_BACKEND_CASE_EVENTS=192
MAX_BACKEND_RUN_EVENTS=1200
MAX_BACKEND_CASE_BYTES=160*1024
MAX_BACKEND_RUN_BYTES=1024*1024
_BACKEND_KINDS=frozenset({"backend_trace_received","backend_trace_invalid","backend_trace_missing","backend_span"})
KINDS = frozenset({"case_start","case_end","step_start","step_end","request_start","upstream_start",
                   "upstream_response","upstream_error","request_response","request_finished","request_failed",
                   "request_blocked","redirect_blocked","api_request","api_response","api_finished","api_failed",
                   "dom_read","assertion","console","page_error","wait_requests",
                   "backend_trace_received","backend_trace_invalid","backend_trace_missing","backend_span"})
SECRET = re.compile(r"(?i)password|passphrase|secret|token|cookie|authorization|credential|private.key|api.key|email|phone|address|vin|身份证|账号|密钥")
SENSITIVE_VALUE = re.compile(r"(?i)bearer\s|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|eyJ[A-Za-z0-9_-]{8,}\.|\b\d{11,}\b|(?:password|token|secret|authorization|cookie)\s*[=:]|\[redacted\]")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z", re.ASCII)
_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,39}\Z", re.ASCII)
_PATH = re.compile(r"/[A-Za-z0-9_./~%-]{0,240}\Z", re.ASCII)
_METHOD = {"GET","HEAD","POST","PUT","PATCH","DELETE","OPTIONS"}
_CURRENT=object()
_CONSOLE_TYPES = {"log","debug","info","error","warning","warn","assert","trace","dir","count","timeEnd","table"}

def safe_policy_value(value):
    if type(value) is bool:return True
    if type(value) is int:return abs(value)<=10**9
    if isinstance(value,str):
        return len(value)<=120 and not SENSITIVE_VALUE.search(value) and not any(ord(c)<32 for c in value)
    return False

def safe_policy_key(key):
    return isinstance(key,str) and bool(_KEY.fullmatch(key)) and not SECRET.search(key)

def safe_policy_path(path):
    return isinstance(path,str) and bool(_PATH.fullmatch(path)) and not path.startswith("//") and not any(
        p in (".","..") for p in path.split("/")) and "%" not in path and not SENSITIVE_VALUE.search(path) and not SECRET.search(path)

def _same(x,y):
    return type(x) is type(y) and x==y

def _allow(value,choices):
    return safe_policy_value(value) and any(_same(value,x) for x in choices)

def _json(data):
    return json.dumps(data,ensure_ascii=False,separators=(",",":"),allow_nan=False)

class TraceRun:
    def __init__(self,run_id,revision):
        self.run_id=run_id
        self.project_id=revision["project_id"]
        self.revision=revision["revision"]
        self.start=time.monotonic_ns()
        self.seq=0
        self.total_bytes=0
        self.client_count=0;self.client_bytes=0;self.backend_count=0;self.backend_bytes=0
        self.revision_meta=revision
        self.backend_span_ids=set()
    def elapsed(self):
        return round((time.monotonic_ns()-self.start)/1_000_000,3)
    def case(self,case):
        return TraceCase(self,case)

class TraceCase:
    def __init__(self,run,case):
        self.run=run
        self.case_id=case["case_id"]
        self.case_version=case["case_version"]
        self.current_step=None
        self.events=[]
        self.bytes=0
        self.client_count=0;self.client_bytes=0;self.backend_count=0;self.backend_bytes=0
        self.truncated=False
        self.limitations=set()
        self.requests={}
        self.finished=Counter()
        self.changed=asyncio.Event()
        self.closed=False
        raw=case.get("trace_policy") or {}
        self.policy=raw if raw.get("synthetic") is True else {}
        self.paths=set(p for p in self.policy.get("paths",[]) if safe_policy_path(p))
        # An explicit approved execution path is useful even without synthetic
        # field capture. Never expose unregistered arbitrary URL segments.
        for step in case.get("steps",[]):
            p=step.get("path") if step.get("action") in ("open","api") else None
            if step.get("action")=="wait_requests":p=(step.get("value") or {}).get("path")
            if isinstance(p,str):
                p="/"+p.lstrip("/")
                if safe_policy_path(p):self.paths.add(p)
        service=run.revision_meta.get("service") or {}
        names=self.policy.get("backend_trace_names",[])
        self.backend_trace_names=list(names) if isinstance(names,list) and len(names)<=MAX_SPANS and all(is_safe_span_name(n) for n in names) and len(set(names))==len(names) else []
        self.backend_enabled=(case.get("review_state")=="approved" and self.policy.get("backend_trace") is True
                              and run.revision_meta.get("mode") in {"service","combined"}
                              and service.get("authorized") is True and service.get("backend_trace_authorized") is True
                              and self.backend_trace_names==names)
        self.backend_requests=0
        if self.backend_enabled:
            self.limitations.add("后端span为已授权服务自报，不能证明独立后台执行、SQL、数据库状态、源码行或覆盖率；服务offset只在本次请求内可比。")
        else:
            self.limitations.add("未同时启用服务和已审核用例的后端追踪授权；不注入或采集后端追踪头。")
        if safe_policy_path(service.get("path_prefix")):self.paths.add(service["path_prefix"])
        if not service:
            # A snapshot path is already part of a registered immutable file
            # manifest. Expose only short syntactically safe path names.
            root=run.revision_meta.get("asset_root","").rstrip("/")
            for f in run.revision_meta.get("files",[]):
                p=f.get("path","")
                if root and p.startswith(root+"/"):p=p[len(root)+1:]
                p="/"+p.lstrip("/")
                if safe_policy_path(p) and not any(re.search(r"[0-9]{6,}",x) for x in p.split("/")):self.paths.add(p)
            self.paths.add("/")
            entry=run.revision_meta.get("entry_url")
            if safe_policy_path(entry):self.paths.add(entry)
        self.limitations.add("仅客户端拦截、实际转发及已批准读取可见；未观测到的后台函数、数据库操作或服务器内部事件不构成追踪记录。")
        self.limitations.add("默认保留元数据；未明确批准的路径、查询、响应字段、可见文本与日志原文不保存。")
        self.limitations.add("在浏览器安全策略（例如CSP）阶段已拦截、从未发出的网络请求可能只有控制台事件，不伪造请求记录。")
    def emit(self,kind,*,step_id=_CURRENT,request_id=None,method=None,path=None,status=None,duration_ms=None,summary="",**extra):
        if self.closed:return None
        try:
            if kind not in KINDS:return None
            backend=kind in _BACKEND_KINDS
            if backend:
                if self.backend_count>=MAX_BACKEND_CASE_EVENTS or self.run.backend_count>=MAX_BACKEND_RUN_EVENTS:
                    self.truncated=True;self.limitations.add("后端自报事件配额达到上限，不影响客户端事件采集。");return None
            elif self.client_count>=MAX_CASE_EVENTS or self.run.client_count>=MAX_RUN_EVENTS:
                self.truncated=True;self.limitations.add("客户端事件预算达到上限，后续事件未保存。");return None
            event={"event_id":new_id("tr"),"seq":self.run.seq+1,"elapsed_ms":self.run.elapsed(),"ts":utc_now(),
                   "kind":kind,"case_id":self.case_id,"step_id":self.current_step if step_id is _CURRENT else step_id,
                   "request_id":request_id,"method":method,"path":path,"status":status,
                   "duration_ms":None if duration_ms is None else round(max(0,duration_ms),3),"summary":summary,**extra}
            size=len(_json(event).encode("utf-8"))
            if backend:
                if self.backend_bytes+size>MAX_BACKEND_CASE_BYTES or self.run.backend_bytes+size>MAX_BACKEND_RUN_BYTES:
                    self.truncated=True;self.limitations.add("后端自报字节配额达到上限，不影响客户端采集。");return None
                self.backend_count+=1;self.backend_bytes+=size;self.run.backend_count+=1;self.run.backend_bytes+=size
            else:
                if self.client_bytes+size>MAX_CASE_BYTES or self.run.client_bytes+size>MAX_RUN_BYTES:
                    self.truncated=True;self.limitations.add("客户端追踪字节预算达到上限，后续事件未保存。");return None
                self.client_count+=1;self.client_bytes+=size;self.run.client_count+=1;self.run.client_bytes+=size
            self.run.seq+=1;self.bytes+=size;self.run.total_bytes+=size;self.events.append(event)
            return event["event_id"]
        except Exception:
            self.limitations.add("部分追踪事件未能安全记录。");return None
    def value(self,value,which="dom_values"):
        try:
            allowed=self.policy.get(which,[])
            if type(value) is bool:return {"value":value,"value_available":True}
            if _allow(value,allowed):return {"value":value,"value_available":True}
        except Exception:
            self.limitations.add("一个已批准值无法安全记录。")
        return {"value_available":False}
    def _url_meta(self,url,authorized):
        if not authorized:return "[outside-scope]",None,{}
        try:
            parsed=urlsplit(url)
            path=parsed.path or "/"
            shown=path if path in self.paths else "[path-withheld]"
            query={}
            allow=self.policy.get("query_values",{})
            if shown!="[path-withheld]" and allow and len(parsed.query)<=4096:
                pairs=parse_qsl(parsed.query,keep_blank_values=True,max_num_fields=32)
                counts=Counter(k for k,_ in pairs)
                for k,v in pairs:
                    if counts[k]==1 and safe_policy_key(k) and _allow(v,allow.get(k,[])):query[k]=v
            return shown,path if shown!="[path-withheld]" else None,query
        except (TypeError,ValueError):
            return "[path-withheld]",None,{}
    def new_request(self,method,url,authorized,*,source="browser",resource_type=None):
        try:
            path,raw_path,query=self._url_meta(url,authorized)
            ident=new_id("rq")
            meta={"request_id":ident,"method":method if method in _METHOD else "OTHER",
                  "path":path,"count_path":raw_path,"step_id":self.current_step,"started":self.run.elapsed(),
                  "source":source,"authorized":authorized,"owner":self}
            extra={"source":source}
            if query:extra["query"]=query
            if resource_type in {"document","xhr","fetch","script","stylesheet","image","font","media","other"}:extra["resource_type"]=resource_type
            meta["start_event_id"]=self.emit("api_request" if source=="api_step" else "request_start",request_id=ident,
                      step_id=meta["step_id"],method=meta["method"],path=path,
                      summary="Approved API step request." if source=="api_step" else "Browser request observed; routing authorization is enforced separately.",**extra)
            return meta
        except Exception:
            self.limitations.add('一个请求未能安全关联；功能执行继续。');return None
    def browser_request(self,request,authorized):
        try:
            if request in self.requests:return self.requests[request]
            if len(self.requests)>=MAX_CASE_EVENTS*2:
                self.truncated=True;self.limitations.add("请求关联表达到上限。");return None
            meta=self.new_request(request.method,request.url,authorized,resource_type=request.resource_type)
            if meta is not None:self.requests[request]=meta
            return meta
        except Exception:
            self.limitations.add("一个浏览器请求无法建立安全关联。");return None
    def request_event(self,meta,kind,status=None,summary="",**extra):
        if not meta or not meta.get("start_event_id"):return
        try:
            if kind in {"request_response","api_response"} and type(status) is int:
                meta["received_http_status"]=status
            if kind in {"request_finished","api_finished"} and status is None:
                status=meta.get("received_http_status")
            event_id=self.emit(kind,request_id=meta["request_id"],step_id=meta["step_id"],method=meta["method"],path=meta["path"],
                      status=status,duration_ms=self.run.elapsed()-meta["started"],summary=summary,
                      active_step_id=self.current_step,source=meta["source"],**extra)
            if event_id and kind in {"upstream_start","upstream_response"}:
                meta[kind+"_recorded"]=True
            if (kind in {"request_finished","api_finished"} and meta["authorized"] and meta["count_path"] is not None
                and meta.get("start_event_id") and event_id):
                if not meta.get("finished"):
                    meta["finished"]=True
                    self.finished[(meta["count_path"],meta["method"])]+=1
                    self.changed.set()
        except Exception:
            self.limitations.add("一个请求结束事件未能安全记录。")
    def response_fields(self,body,mime,meta):
        # Explicit top-level allowlist of exact synthetic values only.
        if not meta or meta.get("path") in ("[path-withheld]","[outside-scope]") or not self.policy.get("response_values"):return {}
        if not isinstance(body,bytes) or len(body)>65536 or "json" not in str(mime).lower():return {}
        try:
            def pairs(values):
                d={}
                for key,value in values:
                    if key in d:raise ValueError
                    d[key]=value
                return d
            data=json.loads(body,object_pairs_hook=pairs,parse_constant=lambda _:(_ for _ in ()).throw(ValueError()))
            if not isinstance(data,dict):return {}
            return {key:data[key] for key,vals in self.policy["response_values"].items()
                    if safe_policy_key(key) and key in data and _allow(data[key],vals)}
        except (ValueError,TypeError,UnicodeError,RecursionError):return {}
    def begin_backend(self,meta,revision,url):
        """Return the platform-owned correlation ID, only before real forwarding."""
        try:
            service=revision.get("service") or {}
            target=urlsplit(url)
            if (not self.backend_enabled or not meta or meta.get("owner") is not self or not meta.get("authorized")
                or not meta.get("start_event_id") or not meta.get("upstream_start_recorded") or meta.get("backend_requested")
                or revision.get("project_id")!=self.run.project_id or revision.get("revision")!=self.run.revision
                or revision.get("mode") not in {"service","combined"}
                or service.get("authorized") is not True or service.get("backend_trace_authorized") is not True
                or target.scheme not in {"http","https"} or target.hostname not in {"127.0.0.1","::1"} or target.port is None
                or not REQUEST_ID_RE.fullmatch(meta.get("request_id",""))):
                return None
            meta["backend_requested"]=True
            self.backend_requests+=1
            return meta["request_id"]
        except Exception:
            self.limitations.add("后端追踪协商未启用；原功能请求继续。")
            return None
    def backend_missing(self,meta,reason):
        if not meta or meta.get("owner") is not self or not meta.get("backend_requested") or meta.get("backend_done"):
            return
        meta["backend_done"]=True
        if reason not in MISSING_REASONS:reason="response_unavailable"
        self.request_event(meta,"backend_trace_missing","MISSING",summary="No trustworthy backend span envelope was observed.",
                           basis="client_observed",reason=reason)
        self.limitations.add("至少一个授权请求没有可核验的服务自报后端span；后台活动未知。")
    def backend_header(self,meta,headers):
        """All-or-nothing envelope ingestion after complete loopback response."""
        if not meta or meta.get("owner") is not self or not meta.get("backend_requested") or meta.get("backend_done"):
            return
        if not meta.get("upstream_response_recorded"):
            self.truncated=True
            self.backend_missing(meta,"trace_budget")
            return
        if not headers:
            self.backend_missing(meta,"header_missing")
            return
        try:
            doc=decode_header(headers,meta["request_id"],self.backend_trace_names)
            spans=doc["spans"]
            identifiers={s["span_id"] for s in spans}
            if identifiers & self.run.backend_span_ids:raise EnvelopeError("span_id_reused")
        except EnvelopeError as exc:
            meta["backend_done"]=True
            self.request_event(meta,"backend_trace_invalid","INVALID",summary="Backend trace envelope rejected; no spans accepted.",
                               basis="client_observed",reason=exc.reason if exc.reason in INVALID_REASONS else "invalid_schema")
            self.limitations.add("至少一个服务自报后端追踪头无效，未展示其span。")
            return
        except Exception:
            meta["backend_done"]=True
            self.request_event(meta,"backend_trace_invalid","INVALID",summary="Backend trace envelope rejected; no spans accepted.",
                               basis="client_observed",reason="invalid_schema")
            self.limitations.add("至少一个服务自报后端追踪头无效，未展示其span。")
            return
        needed=len(spans)+1
        # Reserve a conservative upper bound (each sanitized event is far
        # below 2 KiB); do not persist an incomplete parent/child forest.
        if (self.backend_count+needed>MAX_BACKEND_CASE_EVENTS or self.run.backend_count+needed>MAX_BACKEND_RUN_EVENTS
            or self.backend_bytes+needed*2048>MAX_BACKEND_CASE_BYTES or self.run.backend_bytes+needed*2048>MAX_BACKEND_RUN_BYTES):
            self.truncated=True
            self.backend_missing(meta,"trace_budget")
            return
        snapshot=(len(self.events),self.bytes,self.run.seq,self.run.total_bytes,self.backend_count,self.backend_bytes,self.run.backend_count,self.run.backend_bytes)
        common={"step_id":meta["step_id"],"request_id":meta["request_id"],"method":meta["method"],"path":meta["path"],
                "source":meta["source"],"active_step_id":self.current_step,"basis":"service_reported"}
        marker=self.emit("backend_trace_received",status="RECEIVED",summary="Authorized service-reported span envelope received.",
                         span_count=len(spans),service_truncated=doc["truncated"],protocol_version=1,**common)
        complete=marker is not None
        if complete:
            for span in spans:
                accepted=self.emit("backend_span",status=span["status"],
                    duration_ms=span["end_offset_ms"]-span["start_offset_ms"],
                    summary="Service-reported span; offset and duration reported by service.",
                    span_id=span["span_id"],parent_id=span["parent_id"],name=span["name"],span_kind=span["kind"],
                    start_offset_ms=span["start_offset_ms"],end_offset_ms=span["end_offset_ms"],**common)
                if not accepted:
                    complete=False;break
        if not complete:
            # No await in this batch: rollback uncommitted marker/partial spans.
            length,b,seq,total,bc,bb,rbc,rbb=snapshot
            del self.events[length:];self.bytes=b;self.run.seq=seq;self.run.total_bytes=total
            self.backend_count=bc;self.backend_bytes=bb;self.run.backend_count=rbc;self.run.backend_bytes=rbb
            self.truncated=True
            self.backend_missing(meta,"trace_budget")
            return
        meta["backend_done"]=True
        self.run.backend_span_ids.update(identifiers)
        if doc["truncated"]:
            self.truncated=True
            self.limitations.add("服务声明其自报span已截断；不推断未报告的活动。")
        if not spans:
            self.limitations.add("服务返回合法空span集合；不能证明后端任意函数执行。")
    def console(self,msg):
        try:
            typ=msg.type if msg.type in _CONSOLE_TYPES else "other"
            self.emit("console",summary="Browser console event; arbitrary message text withheld.",level=typ)
        except Exception:
            self.limitations.add("一个控制台事件未记录。")
    def page_error(self,error):
        self.emit("page_error",summary="Browser page error observed; message and stack withheld.")
    async def wait_finished(self,path,count,method,timeout):
        if path not in self.paths:return None
        deadline=asyncio.get_running_loop().time()+timeout/1000
        while True:
            found=sum(n for (p,m),n in self.finished.items() if p==path and (method is None or method==m))
            if found>=count:return found
            remaining=deadline-asyncio.get_running_loop().time()
            if remaining<=0:return None
            self.changed.clear()
            try:await asyncio.wait_for(self.changed.wait(),remaining)
            except TimeoutError:return None
    def seal(self):
        if self.backend_enabled and not self.backend_requests:
            self.limitations.add("已开启后端追踪，但本用例未观察到获准的实际回环转发。")
        self.closed=True
        return {"source":SOURCE,"run_id":self.run.run_id,"project_id":self.run.project_id,
                "revision":self.run.revision,"case_id":self.case_id,"case_version":self.case_version,
                "assertion_id":"trace","events":self.events,"limitations":sorted(self.limitations),"truncated":self.truncated,
                "backend_trace_enabled":self.backend_enabled}

def validate_document(note,record,item):
    """Validate scope, bounded shape and ordered events before rendering."""
    try:
        if not isinstance(note,dict) or note.get("source")!=SOURCE or note.get("assertion_id")!="trace" or item.get("assertion_id")!="trace":return False
        if any(note.get(k)!=record.get(k) for k in ("run_id","project_id","revision")) or note.get("case_id")!=item.get("case_id"):return False
        plans=[p for p in record.get("planned_cases",[]) if p.get("case_id")==note["case_id"]]
        if len(plans)!=1 or note.get("case_version")!=plans[0].get("case_version"):return False
        plan=plans[0]
        backend_expected=(record.get("backend_trace_service_authorized") is True and record.get("mode") in {"service","combined"}
                          and plan.get("backend_trace_requested") is True)
        if type(note.get("backend_trace_enabled",False)) is not bool or note.get("backend_trace_enabled",False)!=backend_expected:return False
        names=plan.get("backend_trace_names",[])
        if not isinstance(names,list) or len(names)>MAX_SPANS or any(not is_safe_span_name(n) for n in names) or len(set(names))!=len(names):return False
        if type(note.get("truncated")) is not bool or not isinstance(note.get("limitations"),list) or len(note["limitations"])>30:return False
        if any(not isinstance(s,str) or len(s)>500 for s in note["limitations"]):return False
        events=note.get("events")
        if not isinstance(events,list) or len(events)>MAX_CASE_EVENTS+MAX_BACKEND_CASE_EVENTS or len(_json(events).encode("utf-8"))>MAX_CASE_BYTES+MAX_BACKEND_CASE_BYTES+2500:return False
        backend_events=[e for e in events if isinstance(e,dict) and e.get("kind") in _BACKEND_KINDS]
        if len(backend_events)>MAX_BACKEND_CASE_EVENTS or len(events)-len(backend_events)>MAX_CASE_EVENTS:return False
        last=0;elapsed=-1;seen=set();requests={};upstream=set();responses={};backend_markers={};reported={};used_span_ids=set()
        allowed_fields={"event_id","seq","elapsed_ms","ts","kind","case_id","step_id","request_id","method","path","status",
                        "duration_ms","summary","source","active_step_id","query","response_fields","resource_type","level",
                        "assertion_id","observation_ids","observation_evidence_ids","assertion_kind","target_type",
                        "value","value_available","action","expected_count","observed_count",
                        "basis","span_count","service_truncated","protocol_version","reason","span_id","parent_id","name",
                        "span_kind","start_offset_ms","end_offset_ms"}
        for e in events:
            if not isinstance(e,dict) or set(e)-allowed_fields or e.get("kind") not in KINDS or e.get("case_id")!=note["case_id"]:return False
            for field in ("query","response_fields"):
                if field in e:
                    fields=e[field]
                    if not isinstance(fields,dict) or len(fields)>8 or any(not safe_policy_key(k) or not safe_policy_value(v) for k,v in fields.items()):return False
            if "value" in e and not safe_policy_value(e["value"]):return False
            if "value_available" in e and type(e["value_available"]) is not bool:return False
            for field in ("observation_ids","observation_evidence_ids"):
                if field in e and (not isinstance(e[field],list) or len(e[field])>20 or any(not isinstance(v,str) or not _ID.fullmatch(v) for v in e[field])):return False
            if e.get("source") not in {None,"browser","api_step"}:return False
            if e.get("duration_ms") is not None and (type(e["duration_ms"]) not in (int,float) or not 0<=e["duration_ms"]<=86400000):return False
            ident=e.get("event_id");seq=e.get("seq");ms=e.get("elapsed_ms")
            if not isinstance(ident,str) or not _ID.fullmatch(ident) or ident in seen or type(seq) is not int or not last<seq<=MAX_RUN_EVENTS+MAX_BACKEND_RUN_EVENTS:return False
            if type(ms) not in (int,float) or not elapsed<=ms<=86400000:return False
            if not isinstance(e.get("ts"),str) or not e["ts"].endswith("Z") or len(e["ts"])>40:return False
            if not isinstance(e.get("summary"),str) or len(e["summary"])>300:return False
            for key in ("step_id","request_id","active_step_id"):
                v=e.get(key)
                if v is not None and (not isinstance(v,str) or not _ID.fullmatch(v)):return False
            if e.get("method") not in _METHOD|{None,"OTHER"}:return False
            p=e.get("path")
            if p is not None and p not in {"[path-withheld]","[outside-scope]"} and not safe_policy_path(p):return False
            rid=e.get("request_id");kind=e["kind"]
            if kind in {"request_start","api_request"}:
                if rid is None or rid in requests:return False
                requests[rid]=e
            elif kind=="upstream_start" and rid in requests:
                upstream.add(rid)
            elif kind=="upstream_response" and rid in upstream:
                responses[rid]=e.get("status")
            backend_fields={"basis","span_count","service_truncated","protocol_version","reason","span_id","parent_id","name","span_kind","start_offset_ms","end_offset_ms"}
            if kind in {"backend_trace_received","backend_trace_invalid","backend_trace_missing","backend_span"}:
                original=requests.get(rid)
                if not backend_expected or original is None or rid not in upstream or not REQUEST_ID_RE.fullmatch(rid):return False
                if any(e.get(k)!=original.get(k) for k in ("case_id","step_id","method","path","source")):return False
                if kind=="backend_span":
                    if e.get("basis")!="service_reported" or rid not in backend_markers or backend_markers[rid]["kind"]!="backend_trace_received":return False
                    if set(e)&backend_fields!={"basis","span_id","parent_id","name","span_kind","start_offset_ms","end_offset_ms"}:return False
                    span={"span_id":e["span_id"],"parent_id":e["parent_id"],"name":e["name"],"kind":e["span_kind"],
                          "start_offset_ms":e["start_offset_ms"],"end_offset_ms":e["end_offset_ms"],"status":e.get("status")}
                    if not isinstance(span["span_id"],str) or span["span_id"] in used_span_ids:return False
                    if (type(e.get("duration_ms")) not in (int,float) or type(span["start_offset_ms"]) not in (int,float)
                        or type(span["end_offset_ms"]) not in (int,float) or
                        abs(e["duration_ms"]-(span["end_offset_ms"]-span["start_offset_ms"]))>0.0011):return False
                    used_span_ids.add(span["span_id"]);reported[rid].append(span)
                else:
                    if rid in backend_markers:return False
                    backend_markers[rid]=e
                    if kind=="backend_trace_received":
                        # A fully received nonredirect loopback response is
                        # necessary before the service report can be accepted.
                        if type(responses.get(rid)) is not int or 300<=responses[rid]<400:return False
                        if (e.get("basis")!="service_reported" or e.get("status")!="RECEIVED" or
                            type(e.get("protocol_version")) is not int or e["protocol_version"]!=1 or
                            type(e.get("span_count")) is not int or not 0<=e["span_count"]<=MAX_SPANS or type(e.get("service_truncated")) is not bool):return False
                        if set(e)&backend_fields!={"basis","span_count","service_truncated","protocol_version"}:return False
                        reported[rid]=[]
                    else:
                        reason=e.get("reason")
                        if e.get("basis")!="client_observed" or set(e)&backend_fields!={"basis","reason"}:return False
                        if kind=="backend_trace_invalid":
                            if e.get("status")!="INVALID" or reason not in INVALID_REASONS or rid not in responses:return False
                        elif e.get("status")!="MISSING" or reason not in MISSING_REASONS:return False
            elif set(e)&backend_fields:
                return False
            seen.add(ident);last=seq;elapsed=ms
        for rid,spans in reported.items():
            if len(spans)!=backend_markers[rid]["span_count"]:return False
            validate_spans(spans,names)
        return True
    except (KeyError,TypeError,ValueError,OverflowError,RecursionError):
        return False
