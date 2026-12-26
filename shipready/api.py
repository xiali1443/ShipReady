"""Loopback-first HTTP workbench for a bounded, synthetic verification run."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import importlib.util
import inspect
import json
import logging
import mimetypes
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from html import escape
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlsplit
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .data_lock import hold_data_directory
from .db import ACTIVE, TERMINAL, RunStore
from .v2_common import request_scope
from .projects import (
    AddProjectRevision, CreateProject, MAX_PAYLOAD_BYTES, REVISION,
    ProjectLimitError, ProjectRevisionConflict, ProjectSnapshotError, ProjectStore, ProjectWriteError,
)

LOGGER = logging.getLogger("shipready.api")
REPO = Path(__file__).resolve().parent.parent
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
FIXTURES = ("good", "faulty")
# Each v2 domain owns its router and database tables. Legacy routes and storage
# remain untouched. These imports are resolved at application construction.
V2_MODULES = ("v2_projects", "v2_cases", "v2_runs", "v2_source", "v2_analysis", "v2_knowledge", "v2_api_coverage", "v2_reports")
V2_PREREQUISITES = {
    "v2_cases": ("v2_projects",),
    "v2_runs": ("v2_projects", "v2_cases", "v2_execution"),
    "v2_source": ("v2_projects", "v2_cases", "v2_runs", "source_index", "impact"),
    "v2_analysis": ("local_analysis", "v2_projects", "v2_cases", "v2_runs", "v2_source"),
    "v2_knowledge": ("v2_projects", "v2_cases", "v2_runs"),
    "v2_api_coverage": ("v2_projects", "v2_runs"),
    "v2_reports": ("v2_runs",),
}
MAX_ACTIVE = 8
MAX_EVENTS = 300
MAX_CASES = 64
MAX_ARTIFACT_BYTES = 30 * 1024 * 1024
MAX_MANIFEST_BYTES = 128 * 1024 * 1024
VALID_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
MEDIA_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".json": "application/json", ".txt": "text/plain",
    ".log": "text/plain", ".md": "text/markdown", ".csv": "text/csv",
    ".webm": "video/webm", ".mp4": "video/mp4", ".pdf": "application/pdf",
}
MODEL_SECRET_NAMES = (
    "SHIPREADY_API_KEY", "SHIPREADY_MODEL_API_KEY", "OPENAI_API_KEY",
)
STATUS_ALIASES = {
    "PASSED": "PASS", "FAILED": "FAIL", "ERROR": "BLOCKED",
    "CANCELED": "CANCELLED", "SKIPPED": "UNVERIFIED",
}
Verify = Callable[[str, str, Path, Callable[[dict[str, Any]], None]], Awaitable[dict[str, Any]]]
VerifyProject = Callable[[dict[str, Any], Path, Callable[[dict[str, Any]], None]], Awaitable[dict[str, Any]]]


class NewRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fixture: Literal["good", "faulty"]
    model_mode: Literal["mock", "live"] = "mock"


def _is_v2(path: str) -> bool:
    return path == "/api/v2" or path.startswith("/api/v2/")


def _v2_error(request: Request, status: int, code: str, detail: str, *, field: str | None = None,
              headers: dict[str, str] | None = None) -> JSONResponse:
    payload = {"code": code, "detail": detail, "request_id": getattr(request.state, "request_id", uuid4().hex)}
    if field is not None:
        payload["field"] = field
    response = JSONResponse(payload, status_code=status, headers=headers)
    response.headers.setdefault("Cache-Control", "no-store")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Request-ID", payload["request_id"])
    return response


class _V2BoundedJsonMiddleware:
    """Bound ordinary v2 JSON requests before FastAPI parses their bodies.

    Import/revision uploads use the importer's separately bounded streaming
    reader (96 MiB). Other routes use small finite JSON only; case batch import
    is larger, but still finite. Legacy API behavior is not changed.
    """
    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        path = str(scope.get("path", "")).rstrip("/")
        if (scope.get("type") != "http" or not _is_v2(path)
                or scope.get("method") not in {"POST", "PUT", "PATCH"}
                or path == "/api/v2/projects/import"
                or re.fullmatch(r"/api/v2/projects/[^/]+/revisions", path)):
            await self.app(scope, receive, send)
            return
        limit = 28 * 1024 * 1024 if path == "/api/v2/cases/import" else 2 * 1024 * 1024
        request = Request(scope)
        async def reject(status: int, code: str, detail: str) -> None:
            await _v2_error(request, status, code, detail)(scope, receive, send)

        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                size = int(declared)
                if size < 0:
                    raise ValueError
            except ValueError:
                await reject(400, "INVALID_CONTENT_LENGTH", "请求大小声明无效。")
                return
            if size > limit:
                await reject(413, "BODY_TOO_LARGE", "请求超过此接口允许大小。")
                return
        body = bytearray()
        try:
            async with asyncio.timeout(15):
                while True:
                    chunk = await receive()
                    if chunk["type"] == "http.disconnect":
                        return
                    if chunk["type"] != "http.request":
                        await reject(400, "INVALID_REQUEST", "请求无法读取。")
                        return
                    incoming = chunk.get("body", b"")
                    if len(body) + len(incoming) > limit:
                        await reject(413, "BODY_TOO_LARGE", "请求超过此接口允许大小。")
                        return
                    body.extend(incoming)
                    if not chunk.get("more_body", False):
                        break
        except TimeoutError:
            await reject(408, "BODY_TIMEOUT", "请求体接收超时。")
            return
        if body:
            if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
                await reject(415, "UNSUPPORTED_CONTENT_TYPE", "接口仅接受 JSON。")
                return
            def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                data = {}
                for key, val in pairs:
                    if key in data:
                        raise ValueError
                    data[key] = val
                return data
            def nonfinite(_value: str) -> Any:
                raise ValueError
            try:
                json.loads(body.decode("utf-8"), object_pairs_hook=unique_pairs, parse_constant=nonfinite)
            except (UnicodeError, ValueError, RecursionError):
                await reject(422, "INVALID_JSON", "请求必须是有效 JSON，不能包含重复字段或非有限数字。")
                return
        replayed = False
        async def replay() -> Any:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()
        await self.app(scope, replay, send)


def _v2_components() -> list[Any]:
    components = []
    for name in V2_MODULES:
        module_name = f"{__package__}.{name}"
        # A partially copied installation must not falsely claim full v2
        # readiness or break the established v1 endpoints merely because an
        # additive domain file has not arrived. Coding/import errors in present
        # modules are still surfaced instead of silently ignored.
        required = (name, *V2_PREREQUISITES.get(name, ()))
        missing = [part for part in required if importlib.util.find_spec(f"{__package__}.{part}") is None]
        if missing:
            LOGGER.warning("V2 component %s is not installed (%s)", name, ", ".join(missing))
            continue
        components.append(importlib.import_module(module_name))
    return components


async def _v2_hooks(components: list[Any], names: tuple[str, ...]) -> None:
    for component in components:
        for name in names:
            hook = getattr(component, name, None)
            if hook is not None:
                result = hook()
                if inspect.isawaitable(result):
                    await result


def _live_configured() -> bool:
    try:
        from .model_gateway import GatewayError, GatewaySettings
    except ImportError:
        return False
    try:
        GatewaySettings.from_env()
        return True
    except GatewayError:
        return False


def _scrub(value: Any, max_len: int = 1500) -> str:
    if not isinstance(value, str):
        try:
            value = json.dumps(value, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            value = repr(value)
    for key in MODEL_SECRET_NAMES:
        secret = os.environ.get(key, "").strip()
        if secret:
            value = value.replace(secret, "[redacted]")
    return value[:max_len].encode("utf-8", errors="replace").decode("utf-8")


def _validation_errors(exc: RequestValidationError | ValidationError) -> list[dict[str, Any]]:
    return [
        {"loc": [part if isinstance(part, int) else _scrub(part, 100) for part in item["loc"]],
         "msg": item["msg"], "type": item["type"]}
        for item in exc.errors()
    ]


async def _bounded_json(request: Request, limit: int, *, empty_ok: bool = False) -> Any:
    """Read a UTF-8 JSON body with a cap even when Content-Length is absent."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            size = int(declared)
        except ValueError:
            raise HTTPException(400, "Invalid Content-Length.") from None
        if size < 0:
            raise HTTPException(400, "Invalid Content-Length.")
        if size > limit:
            raise HTTPException(413, "Request body is too large.")
    body = bytearray()
    try:
        async with asyncio.timeout(15):
            async for chunk in request.stream():
                if len(body) + len(chunk) > limit:
                    raise HTTPException(413, "Request body is too large.")
                body.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, "Request body took too long to arrive.") from None
    if not body and empty_ok:
        return {}
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "This endpoint accepts an application/json request body.")

    def unique_pairs(pairs: list[tuple[Any, Any]]) -> dict[str, Any]:
        data: dict[str, Any] = {}
        for key, value in pairs:
            if key in data:
                raise ValueError("Duplicate JSON property")
            data[key] = value
        return data

    try:
        return json.loads(body.decode("utf-8"), object_pairs_hook=unique_pairs)
    except (ValueError, RecursionError):
        raise HTTPException(422, "Request body must contain valid UTF-8 JSON without duplicate fields.") from None


def _event(event: Any) -> dict[str, Any]:
    if not isinstance(event, dict):
        return {"type": "run.note", "message": _scrub(event)}
    allowed_text = {
        "type", "message", "agent", "stage", "case_id", "title", "status",
        "actor", "source", "tool", "level",
    }
    output = {k: _scrub(v, 1500 if k == "message" else 150) for k, v in event.items() if k in allowed_text}
    output.setdefault("type", "run.note")
    output.setdefault("message", "")
    for k in ("tokens_in", "tokens_out", "input_tokens", "output_tokens", "tokens", "elapsed_ms", "duration_ms"):
        v = event.get(k)
        if type(v) in (int, float) and 0 <= v <= 10**10:
            output[k] = v
    return output


def _status(value: Any) -> str:
    s = str(value).strip().upper().replace("-", "_")
    return STATUS_ALIASES.get(s, s if s in TERMINAL else "UNVERIFIED")


def _artifact(directory: Path, name: str) -> Path | None:
    if not VALID_NAME.fullmatch(name):
        return None
    entry = directory / name
    try:
        if entry.suffix.lower() not in MEDIA_TYPES or entry.is_symlink():
            return None
        if entry.is_file() and entry.resolve().parent == directory.resolve():
            if 0 < entry.stat().st_size <= MAX_ARTIFACT_BYTES:
                return entry
    except OSError:
        pass
    return None


def _matches_manifest(path: Path, size: int, expected: str) -> bool:
    try:
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            if before.st_size != size:
                return False
            digest = hashlib.sha256()
            remaining = size
            if path.suffix.lower() == ".png":
                if size < 67:
                    return False
                header = stream.read(24)
                if (len(header) != 24 or header[:8] != b"\x89PNG\r\n\x1a\n"
                    or header[12:16] != b"IHDR"
                    or not 0 < int.from_bytes(header[16:20], "big") <= 16384
                    or not 0 < int.from_bytes(header[20:24], "big") <= 16384):
                    return False
                digest.update(header)
                remaining -= len(header)
            while remaining:
                data = stream.read(min(remaining, 64 * 1024))
                if not data:
                    return False
                remaining -= len(data)
                digest.update(data)
            if stream.read(1):
                return False
            after = os.fstat(stream.fileno())
            return (
                after.st_size == size and before.st_mtime_ns == after.st_mtime_ns
                and digest.hexdigest() == expected
            )
    except OSError:
        return False


def _comparison_snapshot(run: dict[str, Any], artifacts_root: Path) -> dict[str, Any]:
    """Build a disposable run transcript containing only intact, linked evidence."""
    checked = deepcopy(run)
    metadata = checked["metadata"]
    candidates: dict[str, dict[str, Any] | None] = {}
    for entry in metadata.get("evidence_manifest", []):
        if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str):
            continue
        name = entry["filename"]
        # Multiple entries for one filename are not an unambiguous bind.
        candidates[name] = entry if name not in candidates else None
    directory = artifacts_root / checked["id"]
    checked_entries: dict[str, dict[str, Any]] = {}
    names = list(dict.fromkeys(name for case in checked["cases"] for name in case["evidence"]))
    budget = MAX_MANIFEST_BYTES
    if not directory.is_symlink():
        for name in names:
            entry = candidates.get(name)
            if not entry:
                continue
            size, digest = entry.get("bytes"), entry.get("sha256")
            if (type(size) is not int or not 0 < size <= min(budget, MAX_ARTIFACT_BYTES)
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                continue
            path = _artifact(directory, name)
            if path is None:
                continue
            budget -= size
            if _matches_manifest(path, size, digest):
                checked_entries[name] = entry
    metadata["evidence_manifest"] = list(checked_entries.values())
    metadata["comparison_evidence"] = {
        "verified_files": len(checked_entries), "excluded_files": len(names) - len(checked_entries),
    }
    for case in checked["cases"]:
        case["evidence"] = [name for name in case["evidence"] if name in checked_entries]
    return checked


def _save_fixture_revision(metadata: dict[str, Any], path: Path, packaged: str | None) -> None:
    revisions: set[str] = set()
    for entry in metadata.get("evidence_manifest", []):
        name = entry["filename"]
        if not name.endswith(".observation.json") or entry["bytes"] > 65536:
            continue
        observation = _artifact(path, name)
        if observation is None:
            continue
        try:
            with observation.open("rb") as stream:
                body = stream.read(65537)
            if len(body) != entry["bytes"] or hashlib.sha256(body).hexdigest() != entry["sha256"]:
                continue
            record = json.loads(body)
        except (OSError, ValueError, RecursionError):
            continue
        revision = record.get("fixture_revision") if isinstance(record, dict) else None
        if isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{64}", revision):
            revisions.add(revision)
    if len(revisions) == 1:
        actual = revisions.pop()
        metadata["fixture_revision"] = actual
        if packaged is not None and actual != packaged:
            metadata["fixture_revision_note"] = "Packaged fixture changed before browser load; the browser revision is recorded."
    elif len(revisions) > 1:
        metadata["fixture_revision_note"] = "Run has differing browser fixture revision records; no single revision is assigned."
    elif packaged is not None:
        metadata["fixture_revision"] = packaged


def _normalize(
    raw: Any, evidence_dir: Path, mode: str, *, registered_project: bool = False
) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    if not isinstance(raw, dict) or not isinstance(raw.get("cases"), list):
        return "UNVERIFIED", [], {}
    cases: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw["cases"][:MAX_CASES]:
        if not isinstance(item, dict):
            continue
        ident = _scrub(item.get("id", ""), 100)
        if not ident or ident in seen:
            continue
        seen.add(ident)
        status = _status(item.get("status"))
        candidates = item.get("evidence", [])
        evidence: list[str] = list(dict.fromkeys(
            name for name in (candidates[:16] if isinstance(candidates, list) else [])
            if isinstance(name, str) and _artifact(evidence_dir, name)
        ))
        actual = _scrub(item.get("actual", ""))
        if status in {"PASS", "FAIL"} and not evidence:
            status = "UNVERIFIED"
            actual = f"{actual} Evidence file missing; verdict withheld.".strip()
        cases.append({
            "id": ident,
            "title": _scrub(item.get("title") or ident, 240),
            "expected": _scrub(item.get("expected", "")),
            "actual": actual,
            "status": status,
            "evidence": evidence,
        })
    statuses = {c["status"] for c in cases}
    reported = _status(raw.get("status"))
    if reported == "CANCELLED":
        overall = "CANCELLED"
    elif reported == "BLOCKED":
        overall = "BLOCKED"
    elif "FAIL" in statuses:
        overall = "FAIL"
    elif cases and statuses == {"PASS"}:
        # A report labeled mock only has real browser evidence, not a live LLM result.
        if mode == "live" and raw.get("model_mode") != "live":
            overall = "UNVERIFIED"
        else:
            complete = len(cases) == len(raw["cases"])
            overall = "PASS" if reported == "PASS" and complete else "PARTIAL"
    elif "PASS" in statuses or "PARTIAL" in statuses:
        overall = "PARTIAL"
    elif "BLOCKED" in statuses:
        overall = "BLOCKED"
    else:
        overall = "UNVERIFIED"
    metadata: dict[str, Any] = {}
    manifest: list[dict[str, Any]] = []
    remaining_bytes = MAX_MANIFEST_BYTES
    for name in dict.fromkeys(name for case in cases for name in case["evidence"]):
        file = _artifact(evidence_dir, name)
        if file is None:
            continue
        try:
            with file.open("rb") as stream:
                size = os.fstat(stream.fileno()).st_size
                if not 0 < size <= min(MAX_ARTIFACT_BYTES, remaining_bytes):
                    continue
                remaining_bytes -= size
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError:
            continue
        manifest.append({"filename": name, "bytes": size, "sha256": digest})
    if manifest:
        metadata["evidence_manifest"] = manifest
    for key in ("model_name", "model_provider", "model_status", "summary", "workflow"):
        if key in raw:
            metadata[key] = _scrub(raw[key], 400)
    if raw.get("model_mode") in {"mock", "live"}:
        metadata["reported_model_mode"] = raw["model_mode"]
    refs = raw.get("requirement_refs")
    if isinstance(refs, list):
        metadata["requirement_refs"] = [
            {
                "case_id": entry["case_id"],
                "requirement_id": _scrub(entry.get("requirement_id", ""), 64),
                "source": _scrub(entry.get("source", ""), 240),
                "start_line": entry["start_line"],
                "end_line": entry["end_line"],
            }
            for entry in refs[:MAX_CASES]
            if isinstance(entry, dict) and isinstance(entry.get("case_id"), str)
            and entry["case_id"] in seen
            and type(entry.get("start_line")) is int and type(entry.get("end_line")) is int
            and 0 < entry["start_line"] <= entry["end_line"] <= 10**6
        ]
    # Persist only typed check fingerprints, not the manifest's definition
    # values. A duplicate or malformed fingerprint never establishes identity.
    digests = raw.get("project_check_digests")
    if registered_project and isinstance(digests, list) and len(digests) <= MAX_CASES:
        by_case: dict[str, Any] = {}
        duplicates: set[str] = set()
        for entry in digests:
            if not isinstance(entry, dict) or not isinstance(entry.get("case_id"), str):
                continue
            case_id = entry["case_id"]
            if case_id not in seen or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", case_id):
                continue
            if case_id in by_case:
                duplicates.add(case_id)
            by_case[case_id] = entry.get("sha256")
        metadata["project_check_digests"] = [
            {"case_id": case_id, "sha256": digest}
            for case_id, digest in by_case.items()
            if case_id not in duplicates and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
        ]
    triage = raw.get("model_triage")
    if mode == "live" and isinstance(triage, dict):
        metadata["model_triage"] = {
            "status": _scrub(triage.get("status", "UNVERIFIED"), 50),
            "functional_status": _status(triage.get("functional_status")),
        }
        for key in ("calls", "input_tokens", "output_tokens"):
            value = triage.get(key)
            if type(value) is int and 0 <= value <= 10**10:
                metadata["model_triage"][key] = value
        issues = triage.get("issues")
        if isinstance(issues, list):
            from .model_gateway import CATEGORIES, PRIORITIES
            metadata["model_triage"]["issues"] = [
                {
                    "case_id": issue["case_id"],
                    "priority": issue["priority"],
                    "category": issue["category"],
                }
                for issue in issues[:MAX_CASES]
                if isinstance(issue, dict)
                and all(isinstance(issue.get(key), str) for key in ("case_id", "priority", "category"))
                and issue["case_id"] in seen and issue["priority"] in PRIORITIES
                and issue["category"] in CATEGORIES
            ]
    return overall, cases, metadata


async def _default_verify(fixture: str, model_mode: str, evidence_dir: Path, emit: Callable) -> dict:
    from .orchestrator import run_verification
    return await run_verification(fixture, model_mode, evidence_dir, emit)


async def _default_project_verify(project: dict[str, Any], evidence_dir: Path, emit: Callable) -> dict:
    from .project_flow import run_project_verification
    return await run_project_verification(project, evidence_dir, emit)


def _run_report(run: dict[str, Any]) -> str:
    e = lambda s: escape(str(s), quote=True)
    rows = []
    refs = {entry["case_id"]: entry for entry in run.get("metadata", {}).get("requirement_refs", [])}
    for case in run["cases"]:
        ref = refs.get(case["id"])
        source = (f"<br><small>{e(ref['requirement_id'])} · {e(ref['source'])}:"
                  f"{e(ref['start_line'])}–{e(ref['end_line'])}</small>" if ref else "")
        links = " ".join(
            f'<a href="artifacts/{quote(name, safe="")}">{e(name)}</a>' for name in case["evidence"]
        ) or "No saved evidence"
        rows.append(
            f"<tr><th scope='row'>{e(case['id'])}<br>{e(case['title'])}{source}</th>"
            f"<td><strong>{e(case['status'])}</strong></td><td>{e(case['expected'])}</td>"
            f"<td>{e(case['actual'])}</td><td>{links}</td></tr>"
        )
    timeline = "".join(
        f"<li><time>{e(ev['ts'])}</time> {e(ev.get('message', ''))}</li>" for ev in run["events"]
    )
    body = "".join(rows) or '<tr><td colspan="5">No verified cases recorded yet.</td></tr>'
    notice = (
        "Model planning is simulated in Mock mode. Any verdict below still requires a real evidence file."
        if run["model_mode"] == "mock" else "Live mode is an input setting, not evidence by itself."
    )
    return f"""<!doctype html>
<html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ShipReady · {e(run['fixture'])} · {e(run['status'])}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ max-width: 1060px; margin: 2.5rem auto; padding: 0 1rem; font: 1rem/1.5 system-ui }}
  a {{ color: #328bc7; overflow-wrap: anywhere }} .box {{ overflow: auto }}
  table {{ border-collapse: collapse; width: 100% }} th,td {{ text-align:left; vertical-align:top; padding:.75rem;border:1px solid #84909a }}
  td {{ overflow-wrap:anywhere;min-width:7rem }} time {{ font-variant-numeric:tabular-nums }}
</style>
<h1>ShipReady verification report</h1>
<p><strong>{e(run['status'])}</strong> · Fixture: {e(run['fixture'])} · Model requested: {e(run['model_mode'])}</p>
<p>Run: {e(run['id'])}<br>Created: {e(run['created_at'])}</p>
<p>{e(notice)}</p>
<nav><a href="report.json">Structured JSON</a> · <a href="report.pdf">Report PDF</a> · <a href="FIX_TASKS.md">Fix tasks</a></nav>
<h2>Cases and evidence</h2>
<div class="box"><table><thead><tr><th>Case</th><th>Status</th><th>Expected</th><th>Observed</th><th>Evidence</th></tr></thead><tbody>{body}</tbody></table></div>
<details><summary>Run activity</summary><ol>{timeline}</ol></details></html>"""


def create_app(
    *,
    data_dir: Path | None = None,
    verifier: Verify | None = None,
    project_verifier: VerifyProject | None = None,
) -> FastAPI:
    verify = verifier or _default_verify
    verify_project = project_verifier or _default_project_verify
    v2_components = _v2_components()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        directory = (data_dir or Path(os.environ.get("SHIPREADY_DATA_DIR", REPO / "var" / "shipready"))).resolve()
        with hold_data_directory(directory):
            artifacts = directory / "evidence"
            artifacts.mkdir(parents=True, exist_ok=True)
            store = RunStore(directory / "runs.sqlite3")
            store.initialize()
            store.recover()
            projects = ProjectStore(directory / "projects")
            projects.initialize()
            app.state.store = store
            app.state.projects = projects
            app.state.artifacts = artifacts
            app.state.tasks = {}
            app.state.capacity = asyncio.Semaphore(1)
            app.state.v2_data_dir = directory
            with request_scope(directory):
                await _v2_hooks(v2_components, ("recover_interrupted_runs", "recover_interrupted_analysis"))
            try:
                yield
            finally:
                try:
                    with request_scope(directory):
                        await _v2_hooks(v2_components, ("shutdown_runs", "shutdown_analysis"))
                finally:
                    tasks = list(app.state.tasks.values())
                    for task in tasks:
                        task.cancel()
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(title="ShipReady", version=__version__, lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"])
    app.add_middleware(_V2BoundedJsonMiddleware)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Pydantic includes the supplied value by default. Never reflect it.
        if _is_v2(request.url.path):
            first = exc.errors()[0] if exc.errors() else {}
            # Extra field names are user-controlled and may themselves be
            # sensitive. Only expose the safe schema location for other errors.
            location = first.get("loc", ())
            field = None
            if first.get("type") != "extra_forbidden" and all(
                    isinstance(part, int) or isinstance(part, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", part)
                    for part in location):
                field = _scrub(".".join(str(part) for part in location), 160) or None
            return _v2_error(request, 422, "VALIDATION_ERROR", "请求字段缺失或格式不正确。", field=field)
        return JSONResponse({"detail": _validation_errors(exc)}, status_code=422)

    @app.exception_handler(StarletteHTTPException)
    async def local_http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if not _is_v2(request.url.path):
            return await http_exception_handler(request, exc)
        detail = exc.detail
        if isinstance(detail, dict) and isinstance(detail.get("code"), str) and isinstance(detail.get("detail"), str):
            code = _scrub(detail["code"], 120)
            message = _scrub(detail["detail"], 500)
            field = _scrub(detail["field"], 160) if isinstance(detail.get("field"), str) else None
        else:
            code = f"HTTP_{exc.status_code}"
            message = _scrub(detail, 500) if isinstance(detail, str) else "请求无法完成。"
            field = None
        return _v2_error(request, exc.status_code, code, message, field=field, headers=exc.headers)

    @app.middleware("http")
    async def local_api(request: Request, call_next: Callable):
        v2 = _is_v2(request.url.path)
        if v2:
            request.state.request_id = uuid4().hex
        if request.url.path.startswith("/api/") and request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if origin is not None:
                try:
                    parsed = urlsplit(origin)
                    trusted = parsed.scheme in {"http", "https"} and parsed.hostname in LOCAL_HOSTS and not parsed.username
                except ValueError:
                    trusted = False
                if not trusted:
                    if v2:
                        return _v2_error(request, 403, "ORIGIN_NOT_ALLOWED", "仅允许本机工作台操作。")
                    return JSONResponse({"detail": "This workbench accepts local browser actions only."}, status_code=403)
        if v2:
            directory = getattr(request.app.state, "v2_data_dir", data_dir or Path(os.environ.get("SHIPREADY_DATA_DIR", REPO / "var" / "shipready")))
            with request_scope(directory, request.state.request_id):
                response = await call_next(request)
            response.headers.setdefault("X-Request-ID", request.state.request_id)
        else:
            response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    def require_run(request: Request, run_id: str) -> dict[str, Any]:
        found = request.app.state.store.get(run_id)
        if found is None:
            raise HTTPException(404, "Run not found.")
        return found

    def project_provenance(project: dict[str, Any]) -> dict[str, Any]:
        project_id, revision = project["id"], project["revision"]
        return {
            "fixture_revision": revision,
            "project": {"id": project_id, "name": _scrub(project["name"], 100), "revision": revision},
        }

    async def execute(
        run_id: str, fixture: str, model_mode: str, project: dict[str, Any] | None = None,
    ) -> None:
        store: RunStore = app.state.store
        count = 0
        loop = asyncio.get_running_loop()

        def record(event: Any) -> None:
            nonlocal count
            if count < MAX_EVENTS:
                count += 1
                store.append(run_id, _event(event))

        def emit(event: dict[str, Any]) -> None:
            # Runner adapters may issue events from a worker thread.
            try:
                same_loop = asyncio.get_running_loop() is loop
            except RuntimeError:
                same_loop = False
            if same_loop:
                record(event)
            elif not loop.is_closed():
                loop.call_soon_threadsafe(record, event)

        try:
            async with app.state.capacity:
                if not store.start(run_id):
                    return
                path = app.state.artifacts / run_id
                path.mkdir(exist_ok=False)
                revision = None
                if project is None:
                    from .runner import fixture_revision
                    try:
                        revision = fixture_revision(fixture)
                    except OSError:
                        pass
                    pending = verify(fixture, model_mode, path, emit)
                else:
                    pending = verify_project(project, path, emit)
                result = await asyncio.wait_for(pending, timeout=180)
                status, cases, metadata = _normalize(result, path, model_mode, registered_project=project is not None)
                if project is None:
                    _save_fixture_revision(metadata, path, revision)
                else:
                    metadata.update(project_provenance(project))
                store.finish(run_id, status, cases, f"Run finished: {status}.", metadata)
        except asyncio.CancelledError:
            store.finish(run_id, "CANCELLED", [], "Run cancelled before completion.")
            raise
        except TimeoutError:
            store.finish(run_id, "BLOCKED", [], "Run reached the execution timeout.")
        except Exception as exc:
            # Do not dump model requests, responses, browser payloads or credentials to logs.
            LOGGER.warning("Run %s stopped: %s", run_id, type(exc).__name__)
            store.finish(run_id, "BLOCKED", [], "Execution could not complete. Check the local runtime and try a new run.")
        finally:
            app.state.tasks.pop(run_id, None)

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok", "version": __version__, "fixture_ids": FIXTURES,
            "live_configured": _live_configured(),
        }

    def queue_run(
        request: Request, fixture: str, model_mode: str, project: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if len(request.app.state.tasks) >= MAX_ACTIVE:
            raise HTTPException(429, "Too many queued runs. Wait for one to finish.")
        run_id = uuid4().hex
        store: RunStore = request.app.state.store
        store.create(run_id, fixture, model_mode, metadata=project_provenance(project) if project is not None else None)
        request.app.state.tasks[run_id] = asyncio.create_task(execute(run_id, fixture, model_mode, project))
        return require_run(request, run_id)

    @app.post("/api/runs", status_code=202)
    async def create_run(body: NewRun, request: Request) -> dict[str, Any]:
        return queue_run(request, body.fixture, body.model_mode)

    @app.get("/api/projects")
    def list_projects(
        request: Request, limit: int = Query(100, ge=1, le=100), offset: int = Query(0, ge=0),
    ) -> list[dict[str, Any]]:
        return request.app.state.projects.list(limit, offset)

    @app.post(
        "/api/projects", status_code=201,
        summary="Register an immutable local single-file HTML project",
        description="Accepts only the bounded declarative HTML and functional check payload described in docs/API.md.",
    )
    async def register_project(request: Request) -> dict[str, Any]:
        if request.query_params:
            raise HTTPException(422, "This endpoint takes no query options.")
        incoming = await _bounded_json(request, MAX_PAYLOAD_BYTES)
        try:
            definition = CreateProject.model_validate(incoming)
        except ValidationError as exc:
            raise HTTPException(422, _validation_errors(exc)) from None
        try:
            return request.app.state.projects.create(definition)
        except ProjectLimitError:
            raise HTTPException(409, "The local project registry is full.") from None
        except (ProjectSnapshotError, OSError):
            raise HTTPException(500, "Could not save the local project snapshot.") from None

    @app.get("/api/projects/{project_id}")
    def project_detail(project_id: str, request: Request) -> dict[str, Any]:
        try:
            metadata = request.app.state.projects.metadata(project_id)
        except ProjectSnapshotError:
            raise HTTPException(409, "The local project metadata cannot be verified.") from None
        if metadata is None:
            raise HTTPException(404, "Project not found.")
        return metadata

    @app.get("/api/projects/{project_id}/revisions")
    def project_revisions(project_id: str, request: Request) -> list[dict[str, Any]]:
        if request.query_params:
            raise HTTPException(422, "This endpoint takes no query options.")
        try:
            revisions = request.app.state.projects.history(project_id)
        except ProjectSnapshotError:
            raise HTTPException(409, "The local project revision history cannot be verified.") from None
        if revisions is None:
            raise HTTPException(404, "Project not found.")
        return revisions

    @app.post(
        "/api/projects/{project_id}/revisions", status_code=201,
        summary="Append an immutable revision to an existing local project",
    )
    async def register_revision(project_id: str, request: Request) -> dict[str, Any]:
        if request.query_params:
            raise HTTPException(422, "This endpoint takes no query options.")
        incoming = await _bounded_json(request, MAX_PAYLOAD_BYTES)
        try:
            definition = AddProjectRevision.model_validate(incoming)
        except ValidationError as exc:
            raise HTTPException(422, _validation_errors(exc)) from None
        try:
            revision = request.app.state.projects.add_revision(project_id, definition)
        except ProjectRevisionConflict as exc:
            raise HTTPException(409, str(exc)) from None
        except (ProjectWriteError, OSError):
            raise HTTPException(500, "Could not save the local project revision.") from None
        except ProjectSnapshotError:
            raise HTTPException(409, "The local project snapshot cannot be verified.") from None
        if revision is None:
            raise HTTPException(404, "Project not found.")
        return revision

    @app.post("/api/projects/{project_id}/runs", status_code=202)
    async def run_project(project_id: str, request: Request) -> dict[str, Any]:
        if request.query_params:
            raise HTTPException(422, "This endpoint takes no query options.")
        incoming = await _bounded_json(request, 1024, empty_ok=True)
        revision = None
        if incoming != {}:
            if (
                not isinstance(incoming, dict) or set(incoming) != {"revision"}
                or not isinstance(incoming["revision"], str) or not REVISION.fullmatch(incoming["revision"])
            ):
                raise HTTPException(422, "Send an empty body, {}, or an exact project revision.")
            revision = incoming["revision"]
        try:
            project = request.app.state.projects.snapshot(project_id, revision)
        except ProjectSnapshotError:
            raise HTTPException(409, "The local project snapshot cannot be verified.") from None
        if project is None:
            raise HTTPException(404, "Project or revision not found." if revision is not None else "Project not found.")
        return queue_run(request, f"project:{project_id}", "mock", project)

    @app.get("/api/runs")
    async def list_runs(
        request: Request, limit: int = Query(100, ge=1, le=100), offset: int = Query(0, ge=0)
    ) -> list[dict[str, Any]]:
        return request.app.state.store.list(limit, offset)

    @app.get("/api/runs/{run_id}")
    async def read_run(run_id: str, request: Request) -> dict[str, Any]:
        return require_run(request, run_id)

    @app.delete("/api/runs/{run_id}")
    async def cancel_run(run_id: str, request: Request) -> dict[str, Any]:
        run = require_run(request, run_id)
        if run["status"] == "CANCELLED":
            return run
        if run["status"] not in ACTIVE:
            raise HTTPException(409, "This run has already finished.")
        store: RunStore = request.app.state.store
        store.finish(run_id, "CANCELLED", [], "Cancellation requested.")
        task = request.app.state.tasks.get(run_id)
        if task is not None:
            task.cancel()
            # Tasks cancelled while queued may never enter execute().
            task.add_done_callback(lambda _t: request.app.state.tasks.pop(run_id, None))
        return require_run(request, run_id)

    def compare_saved(current_id: str, baseline_id: str, request: Request) -> dict[str, Any]:
        current = require_run(request, current_id)
        baseline = require_run(request, baseline_id)
        if current_id == baseline_id:
            raise HTTPException(422, "Choose two distinct runs to compare.")
        if baseline["status"] not in TERMINAL or current["status"] not in TERMINAL:
            raise HTTPException(409, "Both runs must finish before comparison.")
        if (
            (baseline["fixture"].startswith("project:") or current["fixture"].startswith("project:"))
            and baseline["fixture"] != current["fixture"]
        ):
            raise HTTPException(422, "Imported runs can only compare within the same registered project.")
        from .comparison import compare_runs
        artifacts_root = request.app.state.artifacts
        return compare_runs(
            _comparison_snapshot(baseline, artifacts_root),
            _comparison_snapshot(current, artifacts_root),
        )

    @app.get("/api/runs/{current_id}/compare")
    def compare_runs_json(
        current_id: str, request: Request, baseline: str = Query(..., min_length=1, max_length=128),
    ) -> dict[str, Any]:
        return compare_saved(current_id, baseline, request)

    @app.get("/api/runs/{current_id}/compare.md")
    def compare_runs_markdown(
        current_id: str, request: Request, baseline: str = Query(..., min_length=1, max_length=128),
    ) -> Response:
        comparison = compare_saved(current_id, baseline, request)
        from .comparison_notes import comparison_markdown
        return Response(
            comparison_markdown(comparison), media_type="text/markdown",
            headers={"Content-Disposition": 'attachment; filename="ShipReady-comparison.md"'},
        )

    @app.get("/api/runs/{run_id}/events")
    async def events(
        run_id: str, request: Request, after: int = Query(0, ge=0, le=2**63 - 1)
    ) -> StreamingResponse:
        require_run(request, run_id)
        try:
            after = max(after, min(int(request.headers.get("last-event-id", "0")), 2**63 - 1))
        except ValueError:
            pass
        store: RunStore = request.app.state.store

        async def stream() -> AsyncIterator[str]:
            nonlocal after
            silence = 0
            while not await request.is_disconnected():
                state = store.stream_state(run_id, after)
                if state is None:
                    return
                status, items = state
                for event in items:
                    after = event["seq"]
                    yield f"id: {after}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                if status in TERMINAL:
                    return
                silence = 0 if items else silence + 1
                if silence >= 40:
                    yield ": keep-alive\n\n"
                    silence = 0
                await asyncio.sleep(0.25)
        return StreamingResponse(stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    @app.get("/api/runs/{run_id}/report.json")
    async def report_json(run_id: str, request: Request) -> dict[str, Any]:
        return require_run(request, run_id)

    @app.get("/api/runs/{run_id}/report.html", response_class=HTMLResponse)
    async def report_html(run_id: str, request: Request) -> HTMLResponse:
        return HTMLResponse(_run_report(require_run(request, run_id)), headers={
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
        })

    @app.get("/api/runs/{run_id}/FIX_TASKS.md")
    def fix_tasks(run_id: str, request: Request) -> Response:
        from .report_exports import fix_tasks_markdown
        run = require_run(request, run_id)
        return Response(
            fix_tasks_markdown(run), media_type="text/markdown",
            headers={"Content-Disposition": 'attachment; filename="FIX_TASKS.md"'},
        )

    @app.get("/api/runs/{run_id}/report.pdf")
    def pdf(run_id: str, request: Request) -> Response:
        from .report_exports import report_pdf
        run = require_run(request, run_id)
        try:
            contents = report_pdf(run)
        except ModuleNotFoundError as exc:
            if (exc.name or "").split(".", 1)[0] != "reportlab":
                raise
            raise HTTPException(503, "PDF export requires the ReportLab dependency.") from exc
        return Response(
            contents, media_type="application/pdf",
            headers={"Content-Disposition": 'attachment; filename="ShipReady-report.pdf"'},
        )

    @app.get("/api/runs/{run_id}/artifacts/{filename}")
    async def read_artifact(run_id: str, filename: str, request: Request) -> FileResponse:
        run = require_run(request, run_id)
        if not any(filename in case["evidence"] for case in run["cases"]):
            raise HTTPException(404, "Evidence file not found.")
        path = _artifact(request.app.state.artifacts / run_id, filename)
        if path is None:
            raise HTTPException(404, "Evidence file not found.")
        suffix = path.suffix.lower()
        media_type = MEDIA_TYPES[suffix]
        return FileResponse(path, media_type=media_type, filename=filename, content_disposition_type=(
            "inline" if media_type.startswith(("image/", "video/")) else "attachment"
        ))

    @app.get("/api/v2/health")
    async def v2_health() -> dict[str, Any]:
        names = [component.__name__.rsplit(".", 1)[-1] for component in v2_components]
        missing = [name for name in V2_MODULES if name not in names]
        return {"status": "partial" if missing else "ok", "components": names,
                "missing": missing, "analysis_is_opt_in": True}

    for component in v2_components:
        app.include_router(component.router, prefix="/api/v2")

    @app.get("/{resource:path}", include_in_schema=False)
    async def workbench(resource: str):
        if resource in {"api"} or resource.startswith("api/"):
            raise HTTPException(404, "API endpoint not found.")
        dist = (REPO / "frontend" / "dist").resolve()
        index = dist / "index.html"
        if not index.is_file():
            if resource:
                raise HTTPException(404, "Workbench build not found.")
            return JSONResponse({"service": "ShipReady", "docs": "/docs", "health": "/api/health"})
        if resource:
            actual = (dist / resource).resolve()
            if actual.is_relative_to(dist) and actual.is_file():
                return FileResponse(actual, media_type=mimetypes.guess_type(actual.name)[0])
            if "." in Path(resource).name:
                raise HTTPException(404, "Asset not found.")
        return FileResponse(index, media_type="text/html")

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=7860)
