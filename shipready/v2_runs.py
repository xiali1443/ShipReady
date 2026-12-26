"""Durable v2 browser runs with immutable pinned definitions and evidence."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from .v2_cases import get_case
from .v2_common import connect, data_dir, error, new_id, request_scope, utc_now
from .runtime_trace import SOURCE as TRACE_SOURCE, KINDS as TRACE_KINDS, validate_document as _validate_trace_document

router = APIRouter()
_ACTIVE = {"QUEUED", "RUNNING"}
_TERMINAL = {"PASS", "FAIL", "PARTIAL", "BLOCKED", "UNVERIFIED", "CANCELLED"}
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_TASKS: dict[tuple[Path, str], asyncio.Task] = {}
_CAPACITY: dict[tuple[Path, asyncio.AbstractEventLoop], asyncio.Semaphore] = {}
_MAX_EVIDENCE = 8 * 1024 * 1024

def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

@contextmanager
def _db():
    conn = connect()
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS v2_runs(
            run_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, revision TEXT NOT NULL,
            created_at TEXT NOT NULL, status TEXT NOT NULL, record TEXT NOT NULL)""")
        conn.execute("CREATE INDEX IF NOT EXISTS v2_runs_project_idx ON v2_runs(project_id,created_at)")
        conn.commit()
        yield conn
    finally:
        conn.close()

def _identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID.fullmatch(value))

def _raw(conn: sqlite3.Connection, run_id: str) -> dict:
    if not _identifier(run_id):
        error(404, "RUN_NOT_FOUND", "验收运行不存在。")
    row = conn.execute("SELECT record FROM v2_runs WHERE run_id=?", (run_id,)).fetchone()
    if row is None:
        error(404, "RUN_NOT_FOUND", "验收运行不存在。")
    return json.loads(row["record"])

def _get_raw(run_id: str) -> dict:
    with _db() as conn:
        return _raw(conn, run_id)

def _event(record: dict, kind: str, message: str, **extra) -> None:
    events = record["events"]
    seq = events[-1]["seq"]+1 if events else 1
    events.append({"seq": seq, "type": kind, "message": message, "status": record["status"], "ts": utc_now(), **extra})

def _set_status(record: dict, status: str) -> None:
    record["functional_status"] = record["status"] = status
    if status in _TERMINAL:
        record["finished_at"] = utc_now()

def _mutate(run_id: str, apply) -> bool:
    """Serialize each status update with cancellation; never resurrect terminal runs."""
    with _db() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        record = _raw(conn, run_id)
        if record["status"] not in _ACTIVE:
            return False
        apply(record)
        conn.execute("UPDATE v2_runs SET status=?,record=? WHERE run_id=?",
                     (record["status"], _json(record), run_id))
        return True

def _directory(run_id: str, create: bool = False) -> Path:
    if not _identifier(run_id):
        error(404, "RUN_NOT_FOUND", "验收运行不存在。")
    root = data_dir() / "v2-evidence"
    directory = root/run_id
    if (root.is_symlink() or directory.is_symlink() or root.resolve().parent != data_dir().resolve()
        or directory.resolve().parent != root.resolve()):
        error(409, "EVIDENCE_UNTRUSTED", "运行证据目录无法核验。")
    if create:
        root.mkdir(parents=True, exist_ok=True)
        directory.mkdir(exist_ok=False)
    return directory

def _evidence_path(record: dict, evidence_id: str) -> Path:
    if not _identifier(evidence_id):
        error(404, "EVIDENCE_NOT_FOUND", "运行证据不存在。")
    matches = [e for e in record.get("evidence", []) if e.get("evidence_id") == evidence_id]
    if len(matches) != 1:
        error(404, "EVIDENCE_NOT_FOUND", "运行证据不存在。")
    item = matches[0]
    name = item.get("filename")
    if name not in {evidence_id+".png", evidence_id+".json"}:
        error(409, "EVIDENCE_UNTRUSTED", "运行证据文件名不可信。")
    directory = _directory(record["run_id"])
    path = directory/name
    try:
        if path.is_symlink() or not path.is_file() or path.resolve().parent != directory.resolve():
            raise OSError
        size = path.stat().st_size
        if size != item.get("bytes") or not 0 < size <= _MAX_EVIDENCE:
            raise OSError
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != item.get("sha256"):
            raise OSError
        if item.get("kind") == "screenshot":
            from .orchestrator import _png_available
            if not _png_available(directory, name):
                raise OSError
        else:
            note = json.loads(data)
            if item.get("kind")=="runtime_trace" and not _validate_trace_document(note,record,item):
                raise OSError
            if (note.get("run_id") != record["run_id"] or note.get("revision") != record["revision"]
                or note.get("case_id") != item.get("case_id") or note.get("assertion_id") != item.get("assertion_id")):
                raise OSError
    except (OSError, ValueError, TypeError, UnicodeError, AttributeError):
        error(409, "EVIDENCE_UNTRUSTED", "证据缺失、损坏或与本轮运行不匹配。")
    return path

def verified_evidence_path(run_id: str, evidence_id: str) -> Path:
    return _evidence_path(_get_raw(run_id), evidence_id)

def _verify_observation(record: dict, obs: dict, availability: dict[str, bool] | None = None) -> bool:
    if obs["status"] not in {"PASS", "FAIL"}:
        return False
    ids = obs.get("evidence_ids") or []
    linked = [e for e in record["evidence"] if e.get("evidence_id") in ids and
              e.get("case_id") == obs["case_id"] and e.get("assertion_id") == obs["assertion_id"]]
    if len(ids) != len(linked) or not ids:
        return False
    needed = {"api_observation"} if obs["kind"].startswith("api_") else {"screenshot", "observation"}
    if not needed <= {e.get("kind") for e in linked}:
        return False
    try:
        for item in linked:
            if availability is not None and not availability.get(item["evidence_id"], False):
                return False
            path = _evidence_path(record, item["evidence_id"])
            if item["kind"] in {"observation", "api_observation"}:
                note = json.loads(path.read_bytes())
                if any(note.get(k) != obs.get(k) for k in ("case_version","kind","expected","actual","status","step_id")):
                    return False
                if item["kind"] == "api_observation" and not isinstance(note.get("observed", {}).get("status_code"), int):
                    return False
    except Exception:
        return False
    return True

def _verdict(cases: list[dict]) -> str:
    statuses = {c["status"] for c in cases}
    if "FAIL" in statuses:
        return "FAIL"
    if statuses == {"PASS"}:
        return "PASS"
    if "PASS" in statuses or "PARTIAL" in statuses:
        return "PARTIAL"
    if statuses == {"BLOCKED"}:
        return "BLOCKED"
    return "UNVERIFIED"

def _case_verdict(observations: list[dict]) -> str:
    statuses = [o["status"] for o in observations if o["kind"] != "step" or o["status"] != "OBSERVED"]
    if "FAIL" in statuses:
        return "FAIL"
    if "BLOCKED" in statuses:
        return "BLOCKED"
    if not statuses or any(s != "PASS" for s in statuses):
        return "UNVERIFIED"
    return "PASS"

def get_run(run_id: str) -> dict:
    """A view revalidates referenced evidence; history is never overwritten."""
    record = _get_raw(run_id)
    availability = {}
    for e in record["evidence"]:
        try:
            _evidence_path(record, e["evidence_id"])
            valid = True
        except Exception:
            valid = False
        availability[e["evidence_id"]] = valid
        e["available"] = valid
    invalid_cases = set()
    for obs in record["observations"]:
        if obs["status"] in {"PASS", "FAIL"} and not _verify_observation(record, obs, availability):
            obs["recorded_status"] = obs["status"]
            obs["status"] = "UNVERIFIED"
            obs["limitation"] = "实测证据已缺失或无法核验，未修改原历史记录。"
            invalid_cases.add(obs["case_id"])
    for case in record["cases"]:
        trace_ids=case.get("trace_evidence_ids",[])
        if trace_ids and any(not availability.get(eid,False) for eid in trace_ids):
            case["recorded_trace_status"]=case.get("trace_status")
            case["trace_status"]="UNAVAILABLE"
            case["trace_limitation"]="运行时追踪无法核验；不改变功能断言。"
        if case["case_id"] in invalid_cases:
            case["recorded_status"] = case["status"]
            case["status"] = _case_verdict([o for o in record["observations"] if o["case_id"]==case["case_id"]])
            case["limitation"] = "部分或全部运行证据无法核验。"
    if invalid_cases and record["status"] not in _ACTIVE | {"CANCELLED"}:
        record["recorded_status"] = record["status"]
        record["status"] = record["functional_status"] = _verdict(record["cases"])
    return record

def _finish(record: dict, status: str, message: str) -> None:
    _set_status(record, status)
    _event(record, "run.finished", message)

def _plan_view(case: dict) -> dict:
    from .v2_execution import redact
    plan={"case_id":case["case_id"], "case_version":case["case_version"], "rule_digest":case["rule_digest"],
          "requirement_refs":redact(case["requirement_refs"]), "title":redact(case["title"])}
    policy=case.get("trace_policy") or {}
    if case.get("review_state")=="approved" and policy.get("synthetic") is True and policy.get("backend_trace") is True:
        plan["backend_trace_requested"]=True
        plan["backend_trace_names"]=list(policy.get("backend_trace_names",[]))
    return plan

def _uncompleted(record: dict, status: str, reason: str) -> None:
    finished = {c["case_id"] for c in record["cases"]}
    for plan in record["planned_cases"]:
        if plan["case_id"] not in finished:
            record["cases"].append({**plan, "id":plan["case_id"], "status":status, "expected":"已批准的验收标准",
                                    "actual":reason, "evidence":[], "evidence_ids":[]})

async def _execute(run_id: str, revision: dict, cases: list[dict], capacity) -> None:
    try:
        from .v2_execution import execute_cases
        async with capacity:
            def begin(record):
                _set_status(record, "RUNNING")
                _event(record, "run.started", "开始确定性验收，未调用模型。")
            if not _mutate(run_id, begin):
                return
            try:
                directory = _directory(run_id, create=True)
            except Exception:
                def blocked(record):
                    _uncompleted(record, "BLOCKED", "无法创建独立证据目录。")
                    _finish(record, "BLOCKED", "证据目录不可用。")
                _mutate(run_id, blocked)
                return

            def publish(case, observations, evidence):
                def change(record):
                    record["cases"].append(case)
                    record["observations"].extend(observations)
                    record["evidence"].extend(evidence)
                    # Verify immediately before persisting a functional verdict.
                    for obs in observations:
                        if obs["status"] in {"PASS", "FAIL"} and not _verify_observation(record, obs):
                            obs["recorded_status"] = obs["status"]
                            obs["status"] = "UNVERIFIED"
                            obs["limitation"] = "本轮证据完整性核验未通过。"
                    case["status"] = _case_verdict(observations)
                    _event(record, "case.finished", f"用例 {case['case_id']} 完成：{case['status']}", case_id=case["case_id"])
                _mutate(run_id, change)
            def partial_trace(meta):
                # Cancellation marks functional state before task cleanup.
                # This evidence-only append must not touch verdict/events or
                # resurrect a terminal run, and accepts exactly one verified
                # trace for a planned interrupted case.
                with _db() as conn, conn:
                    conn.execute("BEGIN IMMEDIATE")
                    record=_raw(conn,run_id)
                    if record["status"] not in _ACTIVE|{"CANCELLED","BLOCKED"}:return
                    if any(e.get("kind")=="runtime_trace" and e.get("case_id")==meta.get("case_id") for e in record["evidence"]):return
                    record["evidence"].append(meta)
                    _evidence_path(record,meta["evidence_id"])
                    for c in record["cases"]:
                        if c["case_id"]==meta["case_id"]:
                            c["trace_evidence_ids"]=[meta["evidence_id"]];c["trace_status"]="TRUNCATED"
                    conn.execute("UPDATE v2_runs SET record=? WHERE run_id=?",(_json(record),run_id))
            publish.partial_trace=partial_trace
            await execute_cases(revision, cases, run_id, directory, publish)
            def finish(record):
                _uncompleted(record, "BLOCKED", "执行器未产生用例结果。")
                _finish(record, _verdict(record["cases"]), "功能验收完成。")
            _mutate(run_id, finish)
    except asyncio.CancelledError:
        def cancelled(record):
            _uncompleted(record, "BLOCKED", "运行被中断。")
            _finish(record, "BLOCKED", "运行被中断。")
        _mutate(run_id, cancelled)
        raise
    except Exception:
        def failed(record):
            _uncompleted(record, "BLOCKED", "执行环境异常，未取得真实观察。")
            _finish(record, "BLOCKED", "执行环境异常。")
        _mutate(run_id, failed)

def _case_version_map(raw: Any) -> dict:
    if raw is None:
        return {}
    if isinstance(raw, list):
        if any(not isinstance(r, dict) or set(r)!={"case_id","case_version"} or not _identifier(r.get("case_id")) for r in raw):
            error(422, "INVALID_CASE_VERSION", "用例版本列表格式不正确。")
        if len({r["case_id"] for r in raw}) != len(raw):
            error(422, "INVALID_CASE_VERSION", "用例版本列表存在重复。")
        raw = {r["case_id"]:r["case_version"] for r in raw}
    if not isinstance(raw, dict) or any(not _identifier(k) or type(v) is not int or v<1 for k,v in raw.items()):
        error(422, "INVALID_CASE_VERSION", "用例版本需指定正整数。")
    return raw

async def create_run(project_id: str, revision: str, case_ids: list[str], case_versions=None, capacity=None) -> dict:
    from .v2_projects import get_revision
    if not _identifier(project_id) or not isinstance(revision, str) or not revision or len(revision)>128:
        error(422, "INVALID_RUN", "需要明确项目与不可变版本。")
    if not isinstance(case_ids, list) or not 1 <= len(case_ids) <= 30 or any(not _identifier(c) for c in case_ids):
        error(422, "INVALID_CASE_SELECTION", "一轮需要选择 1–30 个明确用例。", "case_ids")
    if len(set(case_ids)) != len(case_ids):
        error(422, "DUPLICATE_CASE", "用例选择存在重复。")
    versions = _case_version_map(case_versions)
    if not set(versions) <= set(case_ids):
        error(422, "INVALID_CASE_VERSION", "版本映射包含未选择用例。")
    project = get_revision(project_id, revision)
    cases = [get_case(cid, versions.get(cid)) for cid in case_ids]
    from .v2_knowledge import validate_requirement_refs
    for c in cases:
        if c["project_id"] != project_id:
            error(409, "CASE_PROJECT_MISMATCH", "用例不属于指定项目。")
        if c["review_state"] != "approved":
            error(409, "CASE_NOT_APPROVED", "仅已人工批准的用例版本可执行。")
        validate_requirement_refs(project_id,c.get("requirement_refs",[]))
    run_id = new_id("run")
    record = {"run_id": run_id, "id": run_id, "project_id": project_id, "revision": revision,
              "functional_status": "QUEUED", "status": "QUEUED", "created_at": utc_now(), "finished_at":None,
              "cases":[], "observations":[], "evidence":[], "events":[],
              "planned_cases":[_plan_view(c) for c in cases], "model_mode":"mock",
              "source_binding":project.get("source_binding","unverified"), "mode":project.get("mode"),
              "backend_trace_service_authorized":bool((project.get("service") or {}).get("authorized") is True and
                                                      (project.get("service") or {}).get("backend_trace_authorized") is True)}
    _event(record, "run.queued", "固定项目版本、已批准用例及规则摘要，等待浏览器执行。")
    directory = data_dir()
    with _db() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        pending = conn.execute("SELECT count(*) FROM v2_runs WHERE status IN ('QUEUED','RUNNING')").fetchone()[0]
        if pending >= 8:
            error(429, "RUN_QUEUE_FULL", "浏览器待处理队列已满。")
        conn.execute("INSERT INTO v2_runs VALUES(?,?,?,?,?,?)",
                     (run_id, project_id, revision, record["created_at"], "QUEUED", _json(record)))
    if capacity is None:
        capacity = _CAPACITY.setdefault((directory,asyncio.get_running_loop()),asyncio.Semaphore(1))
    key = (directory, run_id)
    task = asyncio.create_task(_execute(run_id, project, cases, capacity))
    _TASKS[key] = task
    def done(finished):
        _TASKS.pop(key, None)
        if not finished.cancelled():
            finished.exception()   # consume any unexpected terminal task exception
    task.add_done_callback(done)
    return record

@router.post("/runs", status_code=202)
async def run_create(request: Request, payload: dict = Body(...)) -> dict:
    if set(payload) - {"project_id", "revision", "case_ids", "case_versions"}:
        error(422, "INVALID_RUN", "运行请求包含未知字段。")
    return await create_run(payload.get("project_id"), payload.get("revision"), payload.get("case_ids"),
                            payload.get("case_versions"), getattr(request.app.state,"capacity",None))

@router.get("/runs")
def run_list(project_id: str | None = None, limit: int = 100, offset: int = 0) -> list[dict]:
    if not 1 <= limit <= 200 or offset<0:
        error(422, "INVALID_PAGINATION", "分页超出限制。")
    with _db() as conn:
        if project_id is None:
            rows = conn.execute("SELECT run_id FROM v2_runs ORDER BY created_at DESC,run_id DESC LIMIT ? OFFSET ?", (limit,offset)).fetchall()
        else:
            rows = conn.execute("SELECT run_id FROM v2_runs WHERE project_id=? ORDER BY created_at DESC,run_id DESC LIMIT ? OFFSET ?",
                                (project_id,limit,offset)).fetchall()
    return [get_run(r["run_id"]) for r in rows]

@router.get("/runs/{run_id}")
def run_detail(run_id: str) -> dict:
    return get_run(run_id)

async def cancel_run(run_id: str) -> dict:
    def cancel(record):
        _uncompleted(record, "CANCELLED", "用户取消；未执行剩余用例。")
        _finish(record, "CANCELLED", "已取消运行；保留此前实测记录。")
    changed = _mutate(run_id, cancel)
    if not changed:
        record = _get_raw(run_id)
        if record["status"] != "CANCELLED":
            error(409, "RUN_TERMINAL", "已完成运行不可取消。")
    task = _TASKS.get((data_dir(),run_id))
    if task:
        task.cancel()
    return get_run(run_id)

@router.post("/runs/{run_id}/cancel")
async def run_cancel(run_id: str) -> dict:
    return await cancel_run(run_id)

@router.delete("/runs/{run_id}")
async def run_cancel_legacy_alias(run_id: str) -> dict:
    return await cancel_run(run_id)

@router.get("/runs/{run_id}/evidence/{evidence_id}")
def run_evidence(run_id: str, evidence_id: str):
    record=_get_raw(run_id)
    path = _evidence_path(record,evidence_id)
    mime = "image/png" if path.suffix == ".png" else "application/json"
    item=next(e for e in record["evidence"] if e["evidence_id"]==evidence_id)
    if item.get("kind")=="runtime_trace":
        # Serve the same verified byte buffer, not a second unverified file
        # read performed later by FileResponse.
        raw=path.read_bytes()
        if hashlib.sha256(raw).hexdigest()!=item["sha256"]:
            error(409,"EVIDENCE_UNTRUSTED","追踪证据已变更。")
        return Response(raw,media_type=mime,headers={"Content-Disposition":f'attachment; filename="{path.name}"',
                          "X-Content-Type-Options":"nosniff","Cache-Control":"no-store"})
    return FileResponse(path, media_type=mime, headers={
        "Content-Disposition": ("inline" if mime=="image/png" else "attachment") + f'; filename="{path.name}"',
        "X-Content-Type-Options":"nosniff", "Cache-Control":"no-store",
    })

def get_trace(run_id: str, case_id: str | None=None, kind: str | None=None) -> dict:
    """Only return digest-verified independent case traces; no reconstruction."""
    record=_get_raw(run_id)
    plans={p["case_id"]:p for p in record.get("planned_cases",[])}
    if case_id is not None and case_id not in plans:
        error(404,"TRACE_CASE_NOT_FOUND","所选用例不属于此运行。")
    if kind is not None and kind not in TRACE_KINDS:
        error(422,"INVALID_TRACE_KIND","未知运行时事件类型。")
    target={case_id} if case_id is not None else set(plans)
    limitations=set()
    events=[];ids=[];available=set();truncated=False;seen_seq=set();seen_event=set();conflict=False
    seen_spans=set();seen_requests=set();backend_enabled=set();backend_received=set();backend_invalid=set();backend_missing=set()
    for cid in sorted(target):
        meta=[e for e in record.get("evidence",[]) if e.get("kind")=="runtime_trace" and e.get("case_id")==cid]
        if len(meta)!=1:
            limitations.add("部分用例没有完整运行时追踪证据（旧运行、取消、未执行或采集异常）。")
            continue
        item=meta[0]
        try:
            path=_evidence_path(record,item["evidence_id"])
            raw=path.read_bytes();note=json.loads(raw)
            # Recheck digest on the exact bytes being interpreted, not just an
            # earlier path read. A replaced file must not yield fake events.
            if hashlib.sha256(raw).hexdigest()!=item["sha256"] or not _validate_trace_document(note,record,item):
                raise OSError
            seqs={e["seq"] for e in note["events"]};eids={e["event_id"] for e in note["events"]}
            spans={e["span_id"] for e in note["events"] if e["kind"]=="backend_span"}
            requests={e["request_id"] for e in note["events"] if e["kind"] in {"request_start","api_request"}}
            if seqs&seen_seq or eids&seen_event or spans&seen_spans or requests&seen_requests:
                conflict=True
                raise OSError
        except Exception:
            limitations.add("至少一份用例追踪证据缺失、损坏或作用域不符；未展示该证据内容。")
            continue
        seen_seq.update(seqs);seen_event.update(eids);seen_spans.update(spans);seen_requests.update(requests)
        available.add(cid);ids.append(item["evidence_id"])
        if note.get("backend_trace_enabled") is True:backend_enabled.add(cid)
        event_kinds={e["kind"] for e in note["events"]}
        if "backend_trace_received" in event_kinds:backend_received.add(cid)
        if "backend_trace_invalid" in event_kinds:backend_invalid.add(cid)
        if "backend_trace_missing" in event_kinds:backend_missing.add(cid)
        limitations.update(note["limitations"]);truncated=truncated or note["truncated"]
        for e in note["events"]:
            events.append({**e,"evidence_id":item["evidence_id"],"case_version":note["case_version"]})
    events.sort(key=lambda e:e["seq"])
    if conflict or any(events[i]["elapsed_ms"]>events[i+1]["elapsed_ms"] for i in range(len(events)-1)):
        # Scope/sequence conflict is unsafe to display as a real timeline.
        events=[];ids=[];available=set();backend_enabled=set();backend_received=set();backend_invalid=set();backend_missing=set()
        limitations.add("追踪事件的全轮单调时钟/标识不一致；未展示该时间线。")
    if kind is not None:events=[e for e in events if e["kind"]==kind]
    return {"source":TRACE_SOURCE,"run_id":run_id,"project_id":record["project_id"],"revision":record["revision"],
            "events":events,"evidence_ids":ids,"limitations":sorted(limitations),"truncated":truncated,
            "available_case_ids":sorted(available),"missing_case_ids":sorted(target-available),
            "backend_trace_enabled_case_ids":sorted(backend_enabled),"backend_trace_received_case_ids":sorted(backend_received),
            "backend_trace_invalid_case_ids":sorted(backend_invalid),"backend_trace_missing_case_ids":sorted(backend_missing)}

@router.get("/runs/{run_id}/trace")
def run_trace(run_id: str, case_id: str | None=None, kind: str | None=None) -> dict:
    return get_trace(run_id,case_id,kind)

@router.get("/runs/{run_id}/events")
async def run_events(run_id: str, request: Request, after: int = 0):
    _get_raw(run_id)
    last = request.headers.get("last-event-id")
    if last is not None:
        try:
            after = max(after,int(last))
        except ValueError:
            error(422, "INVALID_EVENT_CURSOR", "事件游标必须为整数。")
    if after < 0:
        error(422, "INVALID_EVENT_CURSOR", "事件游标必须非负。")
    directory = data_dir()
    async def stream():
        cursor = after
        with request_scope(directory):
            while True:
                record = _get_raw(run_id)
                for event in record["events"]:
                    if event["seq"] > cursor:
                        cursor = event["seq"]
                        yield "id: "+str(cursor)+"\ndata: "+_json(event)+"\n\n"
                if record["status"] in _TERMINAL or await request.is_disconnected():
                    return
                await asyncio.sleep(.3)
    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no"})

def _comparable(record: dict, case: dict) -> tuple[bool,str]:
    if case["status"] not in {"PASS","FAIL"} or case.get("recorded_status"):
        return False, "EVIDENCE_OR_RESULT_UNVERIFIED"
    observations = [o for o in record["observations"] if o["case_id"]==case["case_id"] and o["kind"]!="step"]
    if not observations or any(o["status"] not in {"PASS","FAIL"} or not _verify_observation(record,o) for o in observations):
        return False, "EVIDENCE_OR_RESULT_UNVERIFIED"
    return True, ""

def compare_runs(current_id: str, baseline_id: str) -> dict:
    if current_id == baseline_id:
        error(422, "SAME_RUN", "不可将同一运行与自身比较。")
    current, baseline = get_run(current_id), get_run(baseline_id)
    if current["status"] in _ACTIVE or baseline["status"] in _ACTIVE:
        error(409, "RUN_ACTIVE", "需要两轮已结束的运行。")
    if current["project_id"] != baseline["project_id"]:
        error(409, "RUN_PROJECT_MISMATCH", "只能比较同一个项目的不同运行。")
    a = {c["case_id"]:c for c in baseline["cases"]}
    b = {c["case_id"]:c for c in current["cases"]}
    rules = {("PASS","FAIL"):"REGRESSION", ("FAIL","PASS"):"FIXED", ("FAIL","FAIL"):"STILL_FAILING", ("PASS","PASS"):"UNCHANGED_PASS"}
    rows = []
    for ident in sorted(set(a)|set(b)):
        left,right = a.get(ident),b.get(ident)
        classification,reason = "INCOMPARABLE","CASE_MISSING"
        if left is not None and right is not None:
            if left.get("rule_digest") != right.get("rule_digest") or left.get("requirement_refs") != right.get("requirement_refs"):
                reason = "RULE_DEFINITION_CHANGED"
            else:
                lvalid,lreason = _comparable(baseline,left)
                rvalid,rreason = _comparable(current,right)
                if lvalid and rvalid and current["status"] != "CANCELLED" and baseline["status"] != "CANCELLED":
                    classification = rules[(left["status"],right["status"])]
                    reason = "SAME_RULE_WITH_VERIFIED_EVIDENCE"
                else:
                    reason = lreason or rreason or "RUN_CANCELLED"
        rows.append({"case_id":ident, "title": (right or left)["title"], "classification":classification,
                     "status":classification, "reason":reason, "baseline_status":left and left["status"],
                     "current_status":right and right["status"], "baseline":left, "current":right,
                     "baseline_observations":[o for o in baseline["observations"] if o["case_id"]==ident and o["kind"]!="step"],
                     "current_observations":[o for o in current["observations"] if o["case_id"]==ident and o["kind"]!="step"]})
    labels = ["REGRESSION","FIXED","STILL_FAILING","UNCHANGED_PASS","INCOMPARABLE"]
    counts = {key:sum(r["classification"]==key for r in rows) for key in labels}
    state = "INCOMPARABLE" if counts["INCOMPARABLE"]==len(rows) else "PARTIAL" if counts["INCOMPARABLE"] else "COMPLETE"
    return {"baseline_run_id":baseline_id,"current_run_id":current_id,"baseline_revision":baseline["revision"],
            "current_revision":current["revision"],"project_id":current["project_id"],"status":state,
            "cases":rows,"items":rows,"counts":counts}

@router.get("/runs/{run_id}/compare")
def compare_route(run_id: str, baseline_run_id: str | None = None, baseline: str | None = None) -> dict:
    ident = baseline_run_id or baseline
    if not ident:
        error(422, "BASELINE_REQUIRED", "请选择基准运行。")
    return compare_runs(run_id, ident)

def recover_interrupted_runs() -> None:
    with _db() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        for row in conn.execute("SELECT record FROM v2_runs WHERE status IN ('QUEUED','RUNNING')").fetchall():
            record = json.loads(row["record"])
            _uncompleted(record,"BLOCKED","上次进程异常退出；未执行，不自动复活。")
            _finish(record,"BLOCKED","重启后终止上次未完成的运行。")
            conn.execute("UPDATE v2_runs SET status=?,record=? WHERE run_id=?",
                         ("BLOCKED",_json(record),record["run_id"]))

async def shutdown_runs() -> None:
    directory = data_dir()
    tasks = [(run_id,t) for (d,run_id),t in list(_TASKS.items()) if d==directory]
    for run_id,task in tasks:
        def stop(record):
            _uncompleted(record,"BLOCKED","服务停止，未完成运行。")
            _finish(record,"BLOCKED","运行随服务停止。")
        _mutate(run_id,stop)
        task.cancel()
    if tasks:
        await asyncio.gather(*(t for _,t in tasks),return_exceptions=True)
    _CAPACITY.pop((directory,asyncio.get_running_loop()),None)
