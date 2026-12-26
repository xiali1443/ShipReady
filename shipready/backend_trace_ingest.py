"""Fail-closed collector for the optional service-reported span protocol.

The collector consumes only the response header of an actually forwarded,
explicitly authorized loopback request. A valid envelope is service testimony,
not proof of a backend function, database query, source line or honest clock.
No raw header or parser exception is persisted.
"""
from __future__ import annotations

import base64
import binascii
import json
import math
import re

REQUEST_HEADER = "X-ShipReady-Trace-Request"
RESPONSE_HEADER = "X-ShipReady-Trace"
REQUEST_ID_RE = re.compile(r"rq_[0-9a-f]{32}\Z",re.ASCII)
SPAN_ID_RE = re.compile(r"sp_[0-9a-f]{32}\Z",re.ASCII)
SPAN_KINDS = frozenset({"handler","service","db","cache","task"})
SPAN_STATUSES = frozenset({"ok","error","cancelled"})
DEFAULT_GENERIC_SPANS = {"http.handler":"handler","service.operation":"service","db.query":"db",
                         "cache.operation":"cache","task.operation":"task"}
MAX_SPANS = 32
MAX_OFFSET_MS = 60000
MAX_HEADER_BYTES = 12*1024
MAX_JSON_BYTES = 8*1024
_LABEL = re.compile(r"[a-z][a-z0-9_]{0,23}(?:\.[a-z][a-z0-9_]{0,23}){1,3}\Z",re.ASCII)
_PRIVATE_SUBSTRING = re.compile(r"(?i)password|passphrase|secret|token|cookie|authorization|credential|email|phone|address|private.?key|api.?key|username|userid")
_PRIVATE_SEGMENTS = {"id","ids","uid","uuid","guid","vin","auth","key","keys","sql","pii","ssn","userid","user_id","account","session","identity","personal","user","secret","token"}
_ENCODED = re.compile(r"[A-Za-z0-9_-]+\Z",re.ASCII)
_SPAN_FIELDS = {"span_id","parent_id","name","kind","start_offset_ms","end_offset_ms","status"}
_TOP_FIELDS = {"version","request_id","spans","truncated"}
INVALID_REASONS = frozenset({"header_multiple","header_size","header_encoding","invalid_json","invalid_schema",
                             "request_id_mismatch","span_limit","span_identity","span_label","span_timing",
                             "span_parent","span_id_reused"})
MISSING_REASONS = frozenset({"header_missing","redirect_blocked","request_interrupted","response_unavailable","trace_budget"})

class EnvelopeError(ValueError):
    """Stable, non-reflecting reason code only."""
    def __init__(self,reason):
        super().__init__(reason)
        self.reason=reason

def is_safe_span_name(value):
    return (isinstance(value,str) and 1<=len(value)<=48 and bool(_LABEL.fullmatch(value))
            and not _PRIVATE_SUBSTRING.search(value) and not re.search(r"[0-9]{3,}",value)
            and not any(part in _PRIVATE_SEGMENTS for part in re.split(r"[._]",value)))

def _id(regex,value):
    return isinstance(value,str) and regex.fullmatch(value) is not None

def _finite_offset(value):
    return (type(value) in (int,float) and 0<=value<=MAX_OFFSET_MS and
            (type(value) is int or math.isfinite(value)))

def _object_pairs(items):
    out={}
    for k,v in items:
        if k in out:raise EnvelopeError("invalid_json")
        out[k]=v
    return out

def validate_spans(spans,allowed_names=()):
    """Validate the whole forest before any span is accepted."""
    if not isinstance(spans,list):raise EnvelopeError("invalid_schema")
    if len(spans)>MAX_SPANS:raise EnvelopeError("span_limit")
    if not isinstance(allowed_names,(list,tuple,set,frozenset)) or len(allowed_names)>MAX_SPANS or any(not is_safe_span_name(n) for n in allowed_names):
        raise EnvelopeError("span_label")
    allowed=set(allowed_names)
    index={}
    result=[]
    for span in spans:
        if not isinstance(span,dict) or set(span)!=_SPAN_FIELDS:raise EnvelopeError("invalid_schema")
        ident,parent,name,kind,status=(span[k] for k in ("span_id","parent_id","name","kind","status"))
        if not _id(SPAN_ID_RE,ident) or ident in index or (parent is not None and not _id(SPAN_ID_RE,parent)):
            raise EnvelopeError("span_identity")
        if not isinstance(kind,str) or kind not in SPAN_KINDS or not isinstance(status,str) or status not in SPAN_STATUSES:
            raise EnvelopeError("invalid_schema")
        if not is_safe_span_name(name) or (name not in DEFAULT_GENERIC_SPANS and name not in allowed):
            raise EnvelopeError("span_label")
        if name in DEFAULT_GENERIC_SPANS and DEFAULT_GENERIC_SPANS[name]!=kind:
            raise EnvelopeError("span_label")
        start,end=span["start_offset_ms"],span["end_offset_ms"]
        if not _finite_offset(start) or not _finite_offset(end) or end<start:
            raise EnvelopeError("span_timing")
        index[ident]=span
        result.append(dict(span))
    # No orphan, self-reference, cycle, or child outside the parent range.
    for span in result:
        seen={span["span_id"]}
        node=span
        while node["parent_id"] is not None:
            ident=node["parent_id"]
            if ident in seen or ident not in index:
                raise EnvelopeError("span_parent")
            seen.add(ident)
            parent=index[ident]
            if not (parent["start_offset_ms"]<=node["start_offset_ms"]<=node["end_offset_ms"]<=parent["end_offset_ms"]):
                raise EnvelopeError("span_timing")
            node=parent
    return result

def decode_header(values,expected_request_id,allowed_names=()):
    """Decode one canonical unpadded base64url JSON envelope, or reject all."""
    if not _id(REQUEST_ID_RE,expected_request_id):
        raise EnvelopeError("request_id_mismatch")
    if not isinstance(values,(list,tuple)) or len(values)!=1:
        raise EnvelopeError("header_multiple")
    encoded=values[0]
    if not isinstance(encoded,str) or len(encoded)>MAX_HEADER_BYTES:
        raise EnvelopeError("header_size")
    if not encoded or not _ENCODED.fullmatch(encoded) or len(encoded)%4==1:
        raise EnvelopeError("header_encoding")
    try:
        raw=base64.b64decode(encoded+"="*((-len(encoded))%4),altchars=b"-_",validate=True)
    except (ValueError,binascii.Error):
        raise EnvelopeError("header_encoding") from None
    if len(raw)>MAX_JSON_BYTES:raise EnvelopeError("header_size")
    if base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")!=encoded:
        raise EnvelopeError("header_encoding")
    try:
        envelope=json.loads(raw.decode("utf-8",errors="strict"),object_pairs_hook=_object_pairs,
                            parse_constant=lambda _:(_ for _ in ()).throw(EnvelopeError("invalid_json")))
    except EnvelopeError:
        raise
    except (ValueError,UnicodeError,RecursionError):
        raise EnvelopeError("invalid_json") from None
    if not isinstance(envelope,dict) or set(envelope)!=_TOP_FIELDS or type(envelope["version"]) is not int or envelope["version"]!=1 or type(envelope["truncated"]) is not bool:
        raise EnvelopeError("invalid_schema")
    if not _id(REQUEST_ID_RE,envelope["request_id"]) or envelope["request_id"]!=expected_request_id:
        raise EnvelopeError("request_id_mismatch")
    return {"version":1,"request_id":expected_request_id,
            "spans":validate_spans(envelope["spans"],allowed_names),"truncated":envelope["truncated"]}
