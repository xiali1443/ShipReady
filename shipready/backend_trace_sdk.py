"""Opt-in, data-minimal ASGI service-side trace contribution.

Install only in an explicitly authorized private test service. The platform
correlation header is an identifier, not an authentication secret. Authors
must register code-defined names; do not derive labels from any user value.
The SDK reports what this service chose to instrument, not independently
verified backend execution, database activity, or source coverage.

    app.add_middleware(BackendTraceMiddleware,
                       allowed_spans=DEFAULT_GENERIC_SPANS)
    @app.get("/example")
    async def example():
        with span("http.handler", kind="handler"):
            with span("service.operation"):
                return {"ok": True}

No request/response body, parameters, arbitrary headers, cookies, exception
messages, SQL, stack traces, or application values are collected. Only the
correlation ID and explicitly registered static labels/parent IDs/timing/status
are returned in one bounded response header. Streaming/background work that
has not ended before the response starts is intentionally not included.
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from types import MappingProxyType
from threading import RLock
from typing import Any, Iterator
import asyncio
import base64
import json
import re
import time
import uuid


REQUEST_HEADER = b"x-shipready-trace-request"
RESPONSE_HEADER = b"x-shipready-trace"
REQUEST_ID_RE = re.compile(r"rq_[0-9a-f]{32}\Z", re.ASCII)
SPAN_ID_RE = re.compile(r"sp_[0-9a-f]{32}\Z", re.ASCII)
SPAN_KINDS = frozenset({"handler", "service", "db", "cache", "task"})
SPAN_STATUSES = frozenset({"ok", "error", "cancelled"})
MAX_SPANS = 32
MAX_OFFSET_MS = 60_000
MAX_HEADER_BYTES = 12 * 1024
MAX_JSON_BYTES = 8 * 1024
MAX_REGISTERED_LABELS = 128
DEFAULT_GENERIC_SPANS = MappingProxyType({
    "http.handler": "handler", "service.operation": "service", "db.query": "db",
    "cache.operation": "cache", "task.operation": "task",
})

_NAME = re.compile(r"[a-z][a-z0-9_]{0,23}(?:\.[a-z][a-z0-9_]{0,23}){1,3}\Z", re.ASCII)
_SENSITIVE = re.compile(
    r"password|passphrase|secret|token|cookie|credential|authorization|private[._]?key|api[._]?key|username|userid|"
    r"credit_card|social_security|bearer|email|phone|address|ssn", re.ASCII
)
_SENSITIVE_SEGMENTS = frozenset({"auth", "vin", "id", "userid", "user_id", "account", "session",
                                  "identity", "personal", "key", "user", "secret", "token", "uuid", "guid", "ids", "uid", "keys", "sql", "pii"})


def is_safe_span_name(name: Any) -> bool:
    """Only bounded, code-like ASCII labels; names are never inferred from input."""
    return (type(name) is str and 0 < len(name) <= 48 and _NAME.fullmatch(name) is not None
            and not _SENSITIVE.search(name) and re.search(r"[0-9]{3,}", name, re.ASCII) is None
            and not (_SENSITIVE_SEGMENTS & set(re.split(r"[._]", name))))


def _allowed_labels(value: Mapping[str, str] | None) -> Mapping[str, str]:
    if value is None:
        return MappingProxyType({})
    if not isinstance(value, Mapping) or len(value) > MAX_REGISTERED_LABELS:
        raise ValueError("backend trace label registry must be a bounded mapping")
    result = {}
    for name, kind in value.items():
        if not is_safe_span_name(name) or type(kind) is not str or kind not in SPAN_KINDS:
            # Never interpolate a potentially sensitive rejected label.
            raise ValueError("invalid backend trace static label or span kind")
        if name in DEFAULT_GENERIC_SPANS and DEFAULT_GENERIC_SPANS[name] != kind:
            raise ValueError("generic backend trace label has a fixed span kind")
        result[name] = kind
    return MappingProxyType(result)


def _request_id(scope: dict) -> str | None:
    """Only inspect the one reserved header, rejecting duplicate/invalid IDs."""
    value = None
    try:
        for key, raw in scope.get("headers", ()):
            if not isinstance(key, bytes) or key.lower() != REQUEST_HEADER:
                continue
            if value is not None or not isinstance(raw, bytes) or len(raw) != 35:
                return None
            value = raw.decode("ascii", errors="strict")
        return value if isinstance(value, str) and REQUEST_ID_RE.fullmatch(value) else None
    except (UnicodeError, TypeError, ValueError):
        return None


def _encoded(document: dict) -> tuple[bytes, bytes]:
    raw = json.dumps(document, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return raw, base64.urlsafe_b64encode(raw).rstrip(b"=")


@dataclass
class _Span:
    span_id: str
    parent_id: str | None
    name: str
    kind: str
    start_offset_ms: float
    end_offset_ms: float | None = None
    status: str | None = None


class _Request:
    """Shared state confined to one ASGI invocation; lock covers worker threads."""
    def __init__(self, request_id: str, labels: Mapping[str, str]):
        self.request_id = request_id
        self.labels = labels
        self.started_ns = time.monotonic_ns()
        self.lock = RLock()
        self.rows: list[_Span] = []
        self.by_id: dict[str, _Span] = {}
        self.truncated = False
        self.closed = False

    def offset(self) -> float:
        # Keep measured times monotonic and bounded; do not clamp beyond the
        # supported window or pretend a span ended at an arbitrary cutoff.
        return round((time.monotonic_ns() - self.started_ns) / 1_000_000, 3)

    def begin(self, name: Any, kind: Any, parent: Any) -> str | None:
        with self.lock:
            if self.closed:
                return None
            if not is_safe_span_name(name) or type(kind) is not str or kind not in SPAN_KINDS or self.labels.get(name) != kind:
                self.truncated = True
                return None
            if len(self.rows) >= MAX_SPANS:
                self.truncated = True
                return None
            if parent is not None:
                if not isinstance(parent, str) or parent not in self.by_id or self.by_id[parent].end_offset_ms is not None:
                    self.truncated = True
                    return None
            start = self.offset()
            if not 0 <= start <= MAX_OFFSET_MS:
                self.truncated = True
                return None
            ident = "sp_" + uuid.uuid4().hex
            # UUID collisions are exceptionally unlikely; don't silently
            # overwrite an existing parent if a test/machine misbehaves.
            if ident in self.by_id:
                self.truncated = True
                return None
            row = _Span(ident, parent, name, kind, start)
            self.rows.append(row)
            self.by_id[ident] = row
            return ident

    def finish(self, ident: str, status: str) -> None:
        with self.lock:
            if self.closed:
                return
            row = self.by_id.get(ident)
            if row is None or row.end_offset_ms is not None or status not in SPAN_STATUSES:
                self.truncated = True
                return
            end = self.offset()
            if not row.start_offset_ms <= end <= MAX_OFFSET_MS:
                self.truncated = True
                return
            row.end_offset_ms, row.status = end, status

    def abandon(self) -> None:
        """For an unhandled exception/cancellation with no response header."""
        with self.lock:
            self.closed = True
            self.rows.clear()
            self.by_id.clear()

    def seal(self) -> bytes | None:
        """Convert completed, causally contained spans at response-start.

        Parents are allocated before children. Drop unfinished spans and
        orphaned/outliving descendants; never repair a parent relationship by
        inventing a new parent or ending time. Drop only a suffix to fit budget.
        """
        with self.lock:
            if self.closed:
                return None
            self.closed = True
            out: list[dict] = []
            kept: dict[str, dict] = {}
            for row in self.rows:
                if row.end_offset_ms is None or row.status not in SPAN_STATUSES:
                    self.truncated = True
                    continue
                if row.parent_id is not None:
                    parent = kept.get(row.parent_id)
                    if parent is None or not (parent["start_offset_ms"] <= row.start_offset_ms <= row.end_offset_ms <= parent["end_offset_ms"]):
                        self.truncated = True
                        continue
                data = {"span_id":row.span_id,"parent_id":row.parent_id,"name":row.name,"kind":row.kind,
                        "start_offset_ms":row.start_offset_ms,"end_offset_ms":row.end_offset_ms,"status":row.status}
                out.append(data);kept[row.span_id]=data
            doc={"version":1,"request_id":self.request_id,"spans":out,"truncated":self.truncated}
            try:
                raw, coded = _encoded(doc)
                while len(raw)>MAX_JSON_BYTES or len(coded)>MAX_HEADER_BYTES:
                    if not out:
                        return None
                    out.pop()
                    doc["truncated"]=True
                    raw,coded=_encoded(doc)
                return coded
            finally:
                # Inherited contexts (e.g. detached tasks) may still hold a
                # reference, but no span data remains writable or retained.
                self.rows.clear()
                self.by_id.clear()


_REQUEST: ContextVar[_Request | None] = ContextVar("shipready_backend_request", default=None)
_PARENT: ContextVar[str | object | None] = ContextVar("shipready_backend_parent", default=None)
_OMITTED = object()


@contextmanager
def span(name: str, kind: str = "service") -> Iterator[None]:
    """Optional synchronous context manager, usable inside sync/async functions.

    Invalid/unregistered labels and exhausted/closed traces are silent no-ops.
    Suppress descendants of omitted parents rather than inventing a parent
    relationship. Exceptions are re-raised unchanged; only their status is
    reported, never the exception message, class, or traceback.
    """
    state = _REQUEST.get()
    if state is None:
        yield
        return
    parent = _PARENT.get()
    try:
        ident = state.begin(name, kind, parent)
    except Exception:
        # An optional telemetry fault must not prevent business code running.
        with state.lock:
            state.truncated = True
        ident = None
    token = _PARENT.set(ident if ident is not None else _OMITTED)
    status = "ok"
    try:
        yield
    except BaseException as exc:
        status = "cancelled" if isinstance(exc, asyncio.CancelledError) else "error"
        raise
    finally:
        try:
            if ident is not None:
                try:
                    state.finish(ident,status)
                except Exception:
                    with state.lock:
                        state.truncated = True
        finally:
            _PARENT.reset(token)


class BackendTraceMiddleware:
    """Pure ASGI middleware (no BaseHTTPMiddleware context/task ambiguity).

    The reserved response header is owned by this middleware: an app-supplied
    header is discarded, even if no trace is active, to prevent spoofing.
    Valid correlation is not authentication; only install on authorized,
    private testing services. This middleware never starts or imports projects.
    """
    def __init__(self, app, *, allowed_spans: Mapping[str,str] | None = None):
        self.app=app
        self.labels=_allowed_labels(allowed_spans)

    async def __call__(self, scope, receive, send):
        is_http=scope.get("type")=="http"
        ident=_request_id(scope) if is_http and self.labels else None
        try:
            state=_Request(ident,self.labels) if ident is not None else None
        except Exception:
            state=None
        state_token=_REQUEST.set(state)
        parent_token=_PARENT.set(None)
        started=False
        async def safe_send(message):
            nonlocal started
            if is_http and message.get("type")=="http.response.start":
                # Copy only the response header list, discarding the reserved
                # header. No user/header values are inspected or persisted.
                headers=[(key,value) for key,value in message.get("headers",())
                         if not (isinstance(key,bytes) and key.lower()==RESPONSE_HEADER)]
                if not started and state is not None:
                    try:
                        packet=state.seal()
                    except Exception:
                        state.abandon()
                        packet=None
                    if packet is not None:
                        headers.append((RESPONSE_HEADER,packet))
                started=True
                message={**message,"headers":headers}
            await send(message)
        try:
            await self.app(scope,receive,safe_send if is_http else send)
        finally:
            if state is not None:state.abandon()
            _PARENT.reset(parent_token)
            _REQUEST.reset(state_token)
