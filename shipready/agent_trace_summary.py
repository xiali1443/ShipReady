"""Small evidence-backed trace metadata for explicitly opted-in Agent orders.

No URL/path, query, headers, response fields, actual/expected text, target
identifiers, stack, or arbitrary event summary leaves this adapter. Relations
describe observed client-side order only, never backend coverage or causality.
"""
from __future__ import annotations
from hashlib import sha256
import json
from fastapi import HTTPException

from .runtime_trace import validate_document

_KINDS={"out_of_order_response","response_after_step_change","request_response_sequence"}
_START={"request_start","api_request"}
_RESPONSE={"request_response","api_response","upstream_response"}
_METHOD={"GET","HEAD","POST","PUT","PATCH","DELETE","OPTIONS"}


def _scope(row,run):
    return all(row.get(k)==run.get(k) for k in ("run_id","project_id","revision"))


def _http_status(value):
    return value if type(value) is int and 100<=value<=599 else None


def _sequence(event):
    n=event.get("seq")
    return n if type(n) is int and n>0 else None


def _case(run,case_id,related):
    planned={p["case_id"] for p in run.get("planned_cases",[]) if isinstance(p,dict) and p.get("case_id")}
    if case_id:
        return case_id if case_id in planned else None
    # T5: prioritize a failed case actually present in the fixed run.
    failures=[o.get("case_id") for o in run.get("observations",[]) if o.get("status")=="FAIL"]
    return next((c for c in [*failures,*related,*sorted(planned)] if c in planned),None)


def collect(run_id,project_id,revision,case_id,related):
    """Return selected safe rows + exact trace hash proof, or a limitation."""
    from .v2_runs import get_run,get_trace,verified_evidence_path
    from .v2_source import get_trace_links
    empty={"rows":[],"evidence":{},"limitations":["本次没有可发送的已核验运行时摘要。"]}
    try:
        run=get_run(run_id)
        if (run.get("run_id"),run.get("project_id"),run.get("revision"))!=(run_id,project_id,revision):
            return empty
        cid=_case(run,case_id,related)
        if cid is None:return empty
        trace=get_trace(run_id,case_id=cid)
        if not _scope(trace,run):return empty
        items=[r for r in run.get("evidence",[]) if isinstance(r,dict) and r.get("case_id")==cid
               and r.get("kind")=="runtime_trace"]
        if len(items)!=1:return empty
        item=items[0];eid=item["evidence_id"]
        if trace.get("evidence_ids")!=[eid]:return empty
        raw=verified_evidence_path(run_id,eid).read_bytes()
        digest=sha256(raw).hexdigest()
        if digest!=item["sha256"]:return empty
        note=json.loads(raw)
        if not validate_document(note,run,item):return empty
        exact=[{**e,"evidence_id":eid,"case_version":note["case_version"]} for e in note["events"]]
        if exact!=trace.get("events"):return empty
        by_id={e["event_id"]:e for e in exact}
        picked=[]
        # Only use relations derived from the separately verified source-link
        # API, then check event identity, case, seq and request order again.
        try:linked=get_trace_links(run_id)
        except (HTTPException,OSError,ValueError,KeyError,TypeError):linked={}
        relations=[]
        if _scope(linked,run):
            for rel in linked.get("runtime_relations",[]):
                if rel.get("case_id")!=cid or rel.get("case_version")!=note["case_version"] or rel.get("kind") not in _KINDS or eid not in rel.get("evidence_ids",[]):
                    continue
                start=by_id.get(rel.get("request_event_id"),{});end=by_id.get(rel.get("response_event_id"),{})
                if start.get("kind") not in _START or end.get("kind") not in _RESPONSE or not start.get("request_id") or start.get("request_id")!=end.get("request_id"):
                    continue
                a,b=_sequence(start),_sequence(end)
                if a is None or b is None or not a<b or (rel.get("request_seq"),rel.get("response_seq"))!=(a,b):
                    continue
                order=[a,b]
                if rel["kind"]=="out_of_order_response":
                    later=by_id.get(rel.get("later_request_event_id"),{});later_end=by_id.get(rel.get("later_response_event_id"),{})
                    c,d=_sequence(later),_sequence(later_end)
                    if (later.get("kind") not in _START or later_end.get("kind")!=end.get("kind")
                        or not later.get("request_id") or later.get("request_id")!=later_end.get("request_id")
                        or later.get("request_id")==start.get("request_id") or c is None or d is None
                        or not a<c<d<b or (rel.get("later_request_seq"),rel.get("later_response_seq"))!=(c,d)
                        or start.get("path")!=later.get("path") or start.get("method")!=later.get("method")):continue
                    order=[a,c,d,b]
                elif rel["kind"]=="response_after_step_change":
                    if start.get("step_id") is None or end.get("active_step_id") is None or start["step_id"]==end["active_step_id"]:continue
                following=sorted(_sequence(by_id[r]) for r in rel.get("following_failed_assertion_event_ids",[])
                                 if r in by_id and by_id[r].get("kind")=="assertion" and by_id[r].get("status")=="FAIL"
                                 and _sequence(by_id[r]) is not None and _sequence(by_id[r])>b)
                row={"kind":rel["kind"],"seq":order}
                if _http_status(end.get("status")) is not None:row["status"]=_http_status(end["status"])
                if start.get("method") in _METHOD:row["method"]=start["method"]
                if following:row["following_failed_seq"]=following[:1]
                relations.append(row)
        ranks={"out_of_order_response":0,"response_after_step_change":1,"request_response_sequence":2}
        relations.sort(key=lambda r:(ranks[r["kind"]],not bool(r.get("following_failed_seq")),r["seq"][0]))
        if relations:picked.append(relations[0])
        # Failure observation metadata only, no selector/DOM text/value.
        observed=[e for e in exact if e.get("kind") in ("assertion","dom_read") and e.get("status")=="FAIL" and _sequence(e) is not None]
        anchor=picked[0].get("following_failed_seq",[]) if picked else []
        observed.sort(key=lambda e:(e["seq"] not in anchor,e["kind"]!="assertion",e["seq"]))
        if observed:
            e=observed[0];picked.append({"kind":e["kind"],"seq":[e["seq"]],"status":"FAIL"})
        if not picked:return empty
        return {"rows":picked,"evidence":{eid:digest},
                "limitations":["运行时摘要只表示已核验客户端事件顺序；不证明源码执行覆盖、旧值已覆盖或根因。"]
                              +( ["追踪采集达到预算，摘要不是完整时间线。"] if trace.get("truncated") else [])}
    except (HTTPException,OSError,ValueError,TypeError,KeyError,AttributeError,RecursionError):
        return empty
