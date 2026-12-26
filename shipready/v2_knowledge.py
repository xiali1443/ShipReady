"""Local, explicitly reviewed business requirements and evidence-backed coverage.

This module stores only operator-supplied requirements.  The denominator is
the approved inventory of one explicit project revision, not inferred code
coverage.  Runtime evidence remains in the existing v2 run store.
"""
from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from typing import Any

from fastapi import APIRouter, Body

from .v2_common import connect, error, new_id, utc_now

router = APIRouter()
_ID = re.compile(r"req_[0-9a-f]{32}\Z")
_REF = re.compile(r"(req_[0-9a-f]{32})@([1-9][0-9]{0,2})\Z")
_FIELDS = {"revision", "title", "source", "expected", "scope", "conflicts", "unknowns"}
_MAX_REQUIREMENTS = 300
_MAX_VERSIONS = 100
_MAX_JSON_BYTES = 128 * 1024
_MAX_DOCUMENT_CHARS = 100_000


def _check(condition: bool, detail: str, field: str | None = None) -> None:
    if not condition:
        error(422, "INVALID_REQUIREMENT", detail, field)


def _canonical(value: Any) -> str:
    try:
        serialized = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        if len(serialized.encode("utf-8")) > _MAX_JSON_BYTES:
            error(413, "REQUIREMENT_TOO_LARGE", "需求内容超过本地输入上限。")
        return serialized
    except (ValueError, TypeError, UnicodeError, RecursionError):
        error(422, "INVALID_REQUIREMENT", "需求内容必须是有限的有效 JSON 文本。")


def _text(value: Any, field: str, limit: int, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    _check(isinstance(value, str), "字段必须是文字。", field)
    if len(value) > limit:
        error(413, "REQUIREMENT_TOO_LARGE", "字段超过长度上限。", field)
    _check(bool(value.strip()) and "\x00" not in value, "字段不能空白或含 NUL。", field)
    try:
        value.encode("utf-8")
    except UnicodeError:
        error(422, "INVALID_REQUIREMENT", "字段必须是有效 UTF-8 文本。", field)
    return value


def _version(value: Any, field: str = "requirement_version") -> int:
    _check(type(value) is int and 1 <= value <= _MAX_VERSIONS, "需求版本必须是有效正整数。", field)
    return value


def _project(project_id: str, revision: str) -> dict:
    from .v2_projects import get_revision
    _check(isinstance(revision, str) and bool(revision) and len(revision) <= 128,
           "必须明确所对应的不可变项目版本。", "revision")
    return get_revision(project_id, revision)


def _source(value: Any) -> dict:
    _check(isinstance(value, dict) and not set(value) - {
        "document", "paragraph", "text", "start_line", "end_line", "format"
    }, "需求必须保存明确原文、出处和段落。", "source")
    out = {
        "document": _text(value.get("document"), "source.document", 300),
        "paragraph": _text(value.get("paragraph"), "source.paragraph", 300),
        "text": _text(value.get("text"), "source.text", 16000),
        "format": value.get("format", "text"),
    }
    _check(out["format"] in ("text", "markdown"), "原文格式只能是 text 或 markdown。", "source.format")
    start, end = value.get("start_line"), value.get("end_line")
    if start is not None or end is not None:
        _check(type(start) is int and type(end) is int and 1 <= start <= end <= 100001,
               "原文行区间不正确。", "source.start_line")
        out["start_line"], out["end_line"] = start, end
    return out


def _notes(value: Any, field: str) -> list[str]:
    _check(isinstance(value, list) and len(value) <= 30, "未决事项须为有限文字列表。", field)
    return [_text(item, field, 1000) for item in value]


def _definition(payload: Any) -> dict:
    _check(isinstance(payload, dict) and not set(payload) - _FIELDS, "需求包含未知字段。")
    _canonical(payload)
    return {
        "revision": _text(payload.get("revision"), "revision", 128),
        "title": _text(payload.get("title"), "title", 200),
        "source": _source(payload.get("source")),
        "expected": _text(payload.get("expected"), "expected", 4000, optional=True),
        "scope": _text(payload.get("scope"), "scope", 2000, optional=True),
        "conflicts": _notes(payload.get("conflicts", []), "conflicts"),
        "unknowns": _notes(payload.get("unknowns", []), "unknowns"),
    }


def _digest(definition: dict) -> str:
    return hashlib.sha256(_canonical(definition).encode("utf-8")).hexdigest()


@contextmanager
def _db(init: bool = True):
    conn = connect()
    try:
        if init:
            conn.execute("""CREATE TABLE IF NOT EXISTS v2_knowledge_requirements(
                project_id TEXT NOT NULL, requirement_id TEXT NOT NULL, requirement_version INTEGER NOT NULL,
                revision TEXT NOT NULL, definition TEXT NOT NULL, requirement_digest TEXT NOT NULL,
                review_state TEXT NOT NULL CHECK(review_state IN ('draft','approved','retired')),
                created_at TEXT NOT NULL, reviewed_at TEXT,
                PRIMARY KEY(project_id,requirement_id,requirement_version),
                UNIQUE(requirement_id,requirement_version))""")
            conn.execute("""CREATE INDEX IF NOT EXISTS v2_knowledge_project_revision_idx
                ON v2_knowledge_requirements(project_id,revision,requirement_id,requirement_version)""")
            conn.commit()
        yield conn
    finally:
        conn.close()


def requirement_reference(requirement_id: str, requirement_version: int) -> str:
    return f"{requirement_id}@{requirement_version}"


def parse_requirement_ref(ref: Any) -> tuple[str, int] | None:
    """Only the canonical, explicit references count.  Legacy labels do not."""
    if isinstance(ref, str):
        match = _REF.fullmatch(ref)
        if match:
            return match.group(1), int(match.group(2))
    elif isinstance(ref, dict) and set(ref) == {"requirement_id", "requirement_version"}:
        ident, version = ref["requirement_id"], ref["requirement_version"]
        if isinstance(ident, str) and _ID.fullmatch(ident) and type(version) is int and 1 <= version <= 999:
            return ident, version
    return None


def _explicit_attempt(ref: Any) -> bool:
    # A reserved knowledge ID or version-bearing requirement object cannot
    # bypass review by being malformed.  Existing arbitrary text references
    # (e.g. R-014 or {id, source}) remain unchanged.
    if isinstance(ref, str):
        return bool(re.match(r"req_[0-9a-f]{32}(?:@|$)", ref)) or bool(re.match(r"req_[A-Za-z0-9_-]+@", ref))
    return isinstance(ref, dict) and ("requirement_version" in ref or
        (isinstance(ref.get("requirement_id"), str) and bool(_ID.fullmatch(ref["requirement_id"]))))


def validate_requirement_refs(project_id: str, refs: list) -> None:
    """Validate new explicit references before case approval/execution.

    Use a read-only query on an existing schema; a caller may already hold
    a case write transaction.  Do not take another write lock or silently
    promote arbitrary legacy identifiers into knowledge records.
    """
    explicit = []
    for ref in refs:
        parsed = parse_requirement_ref(ref)
        if parsed is not None:
            explicit.append(parsed)
        elif _explicit_attempt(ref):
            error(422, "INVALID_REQUIREMENT_REFERENCE", "需求引用必须固定真实需求 ID 与版本。", "requirement_refs")
    if not explicit:
        return
    with _db(init=False) as conn:
        table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_knowledge_requirements'").fetchone()
        if table is None:
            error(409, "REQUIREMENT_NOT_APPROVED", "所引用的需求版本不存在或未人工批准。", "requirement_refs")
        for ident, version in explicit:
            row = conn.execute("""SELECT review_state FROM v2_knowledge_requirements
                WHERE project_id=? AND requirement_id=? AND requirement_version=?""",
                (project_id, ident, version)).fetchone()
            if row is None or row["review_state"] != "approved":
                error(409, "REQUIREMENT_NOT_APPROVED", "所引用的需求版本不存在、不属于项目或未人工批准。", "requirement_refs")


def _load(conn, project_id: str, requirement_id: str, version: int | None = None):
    if not isinstance(requirement_id, str) or not _ID.fullmatch(requirement_id):
        error(404, "REQUIREMENT_NOT_FOUND", "需求或指定需求版本不存在。")
    if version is None:
        return conn.execute("""SELECT * FROM v2_knowledge_requirements WHERE project_id=? AND requirement_id=?
            ORDER BY requirement_version DESC LIMIT 1""", (project_id,requirement_id)).fetchone()
    return conn.execute("""SELECT * FROM v2_knowledge_requirements WHERE project_id=? AND requirement_id=?
        AND requirement_version=?""", (project_id,requirement_id,version)).fetchone()


def _view(row) -> dict:
    if row is None:
        error(404, "REQUIREMENT_NOT_FOUND", "需求或指定需求版本不存在。")
    return {**json.loads(row["definition"]), "project_id":row["project_id"], "revision":row["revision"],
            "requirement_id":row["requirement_id"], "requirement_version":row["requirement_version"],
            "reference":requirement_reference(row["requirement_id"],row["requirement_version"]),
            "requirement_digest":row["requirement_digest"], "review_state":row["review_state"],
            "created_at":row["created_at"], "reviewed_at":row["reviewed_at"]}


def _insert(conn, project_id: str, ident: str, version: int, definition: dict) -> dict:
    conn.execute("INSERT INTO v2_knowledge_requirements VALUES (?,?,?,?,?,?, 'draft', ?,NULL)",
                 (project_id,ident,version,definition["revision"],_canonical(definition),_digest(definition),utc_now()))
    return _view(_load(conn,project_id,ident,version))


def create_requirement(project_id: str, payload: dict) -> dict:
    definition = _definition(payload)
    _project(project_id, definition["revision"])
    with _db() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        count = conn.execute("SELECT COUNT(DISTINCT requirement_id) FROM v2_knowledge_requirements WHERE project_id=?",
                             (project_id,)).fetchone()[0]
        if count >= _MAX_REQUIREMENTS:
            error(409, "REQUIREMENT_LIMIT", "该项目达到需求登记数量上限。")
        return _insert(conn,project_id,new_id("req"),1,definition)


def get_requirement(project_id: str, requirement_id: str, requirement_version: int | None = None) -> dict:
    if requirement_version is not None:
        _version(requirement_version)
    with _db() as conn:
        return _view(_load(conn,project_id,requirement_id,requirement_version))


def _project_exists(project_id: str) -> None:
    from .v2_projects import get_revision
    get_revision(project_id,None)


def list_requirements(project_id: str, revision: str | None = None) -> list[dict]:
    if revision is None:
        _project_exists(project_id)
    else:
        _project(project_id,revision)
    with _db() as conn:
        clause = "project_id=?" + (" AND revision=?" if revision is not None else "")
        args = (project_id,revision) if revision is not None else (project_id,)
        rows = conn.execute(f"""SELECT * FROM v2_knowledge_requirements
            WHERE {clause} ORDER BY requirement_id,requirement_version DESC""", args).fetchall()
        current: dict[str,dict] = {}
        reviewed: dict[tuple[str,str],dict] = {}
        for row in rows:
            item = _view(row)
            key = item["requirement_id"]
            current.setdefault(key,item)
            if item["review_state"] != "draft":
                reviewed.setdefault((key,item["revision"]),item)
        output = []
        for item in current.values():
            active = reviewed.get((item["requirement_id"],item["revision"]))
            item["current_approved_version"] = active["requirement_version"] if active and active["review_state"]=="approved" else None
            item["current_approved_reference"] = active["reference"] if active and active["review_state"]=="approved" else None
            output.append(item)
        return sorted(output,key=lambda item:(item["created_at"],item["requirement_id"]),reverse=True)


def revise_requirement(project_id: str, requirement_id: str, payload: dict) -> dict:
    _check(isinstance(payload,dict) and not set(payload) - (_FIELDS|{"base_requirement_version"}),
           "需求修订字段无效。")
    base = _version(payload.get("base_requirement_version"),"base_requirement_version")
    # An exact revision must be specified on every change, even when unchanged.
    revision = payload.get("revision")
    _project(project_id,revision)
    with _db() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        old = _view(_load(conn,project_id,requirement_id))
        if old["requirement_version"] != base:
            error(409,"STALE_REQUIREMENT","需求已有更新版本，请刷新后再修改。","base_requirement_version")
        if base >= _MAX_VERSIONS:
            error(409,"REQUIREMENT_VERSION_LIMIT","需求达到版本上限。")
        definition = _definition({**{k:old[k] for k in _FIELDS}, **{k:v for k,v in payload.items() if k in _FIELDS}})
        return _insert(conn,project_id,requirement_id,base+1,definition)


def review_requirement(project_id: str, requirement_id: str, payload: dict, state: str) -> dict:
    _check(isinstance(payload,dict) and set(payload)=={"requirement_version"},
           "必须明确确认或停用的需求版本。","requirement_version")
    version = _version(payload["requirement_version"])
    with _db() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        item = _view(_load(conn,project_id,requirement_id,version))
        current = item["review_state"]
        if current == state:
            return item
        if state == "approved":
            if current == "retired":
                error(409,"REQUIREMENT_RETIRED","已停用需求不可重新批准，请派生新版本。")
            if not item["expected"] or not item["scope"] or item["unknowns"] or item["conflicts"]:
                error(422,"REQUIREMENT_NOT_READY","人工确认前须提供独立可观察预期、明确范围并解决所有未决冲突/未知。")
            newer = conn.execute("""SELECT 1 FROM v2_knowledge_requirements WHERE project_id=? AND requirement_id=?
                AND revision=? AND requirement_version>? AND review_state IN ('approved','retired')""",
                (project_id,requirement_id,item["revision"],version)).fetchone()
            if newer:
                error(409,"STALE_REQUIREMENT","同一项目版本已有更新的确认记录，请派生新版本。")
        elif state == "retired":
            if current != "approved":
                error(409,"REQUIREMENT_NOT_APPROVED","仅已批准需求可停用；草稿不进入覆盖分母。")
        else:
            raise ValueError("Unsupported review transition")
        conn.execute("""UPDATE v2_knowledge_requirements SET review_state=?,reviewed_at=?
            WHERE project_id=? AND requirement_id=? AND requirement_version=?""",
            (state,utc_now(),project_id,requirement_id,version))
        return _view(_load(conn,project_id,requirement_id,version))


def paragraph_preview(project_id: str, payload: dict) -> dict:
    """Split literal text on blank lines, respecting Markdown fences.

    No execution, summarization, inferred requirement or generated oracle.
    The operator chooses the excerpt and supplies their own expected outcome.
    """
    _check(isinstance(payload,dict) and not set(payload)-{"revision","document","text","format"},
           "段落预览字段无效。")
    _canonical(payload)
    revision = payload.get("revision")
    _project(project_id,revision)
    document = _text(payload.get("document"),"document",300)
    text = _text(payload.get("text"),"text",_MAX_DOCUMENT_CHARS)
    format_ = payload.get("format","text")
    _check(format_ in ("text","markdown"),"原文格式仅为 text 或 markdown。","format")
    rows = text.splitlines(keepends=True)
    results = []
    start = None
    fence = None
    def save(end: int):
        nonlocal start
        if start is None:
            return
        raw = "".join(rows[start:end])
        # Trailing line separator is part of the document, keep it in the
        # returned text.  Each chunk preserves original bytes-as-text.
        results.append({"document":document,"paragraph":f"L{start+1}-L{end}",
                        "text":raw,"start_line":start+1,"end_line":end,"format":format_})
        start = None
    for i,line in enumerate(rows):
        marker = re.match(r"^[ \t]{0,3}(\x60{3,}|~{3,})",line) if format_=="markdown" else None
        if not line.strip() and fence is None:
            save(i)
            continue
        if start is None:
            start = i
        if marker:
            token = marker.group(1)
            if fence is None:
                fence = token
            elif token[0] == fence[0] and len(token)>=len(fence):
                fence = None
    save(len(rows))
    if len(results)>300:
        error(413,"REQUIREMENT_TOO_LARGE","段落数量超过限制，请分批输入。")
    return {"project_id":project_id,"revision":revision,"paragraphs":results,
            "limitations":["仅拆分原文，未推断业务规则、预期或冲突；请人工选择原文并补齐范围、独立预期、冲突与未知。"]}


def _inventory(project_id: str, revision: str) -> list[dict]:
    with _db(init=False) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_knowledge_requirements'").fetchone():
            return []
        rows = conn.execute("""SELECT * FROM v2_knowledge_requirements
            WHERE project_id=? AND revision=? AND review_state IN ('approved','retired')
            ORDER BY requirement_id,requirement_version DESC""",(project_id,revision)).fetchall()
        latest = {}
        for row in rows:
            latest.setdefault(row["requirement_id"],_view(row))
        return [item for item in latest.values() if item["review_state"]=="approved"]


def _refs(refs: Any) -> set[tuple[str,int]]:
    if not isinstance(refs,list):
        return set()
    return {parsed for ref in refs if (parsed:=parse_requirement_ref(ref)) is not None}


def _case_run_status(case: dict, run: dict | None, selection: str) -> dict:
    item = {"case_id":case["case_id"],"case_version":case["case_version"],"rule_digest":case["rule_digest"],
            "title":case["title"],"status":"UNKNOWN","reason":"","observation_refs":[]}
    def finish(status: str, reason: str):
        item.update(status=status,reason=reason)
        return item
    if selection!="EXPLICIT_RUN":
        return finish("UNKNOWN",selection)
    assert run is not None
    if run.get("status") not in {"PASS","FAIL","PARTIAL"}:
        return finish("UNKNOWN","RUN_BLOCKED_OR_UNVERIFIED" if run.get("status") in {"BLOCKED","UNVERIFIED"} else "RUN_NOT_COMPLETED")
    plans=[p for p in run.get("planned_cases",[]) if p.get("case_id")==case["case_id"]]
    if not plans:
        return finish("NOT_TESTED","CASE_NOT_SELECTED")
    if len(plans)!=1 or plans[0].get("case_version")!=case["case_version"] or plans[0].get("rule_digest")!=case["rule_digest"]:
        return finish("UNKNOWN","CASE_VERSION_OR_RULE_CHANGED")
    matches=[c for c in run.get("cases",[]) if c.get("case_id")==case["case_id"]]
    if len(matches)!=1:
        return finish("UNKNOWN","MISSING_CASE_RESULT")
    result=matches[0]
    if result.get("case_version")!=case["case_version"] or result.get("rule_digest")!=case["rule_digest"]:
        return finish("UNKNOWN","CASE_VERSION_OR_RULE_CHANGED")
    if _refs(plans[0].get("requirement_refs"))!=_refs(case["requirement_refs"]) or _refs(result.get("requirement_refs"))!=_refs(case["requirement_refs"]):
        return finish("UNKNOWN","RULE_REFERENCE_MISMATCH")
    obs=[o for o in run.get("observations",[]) if o.get("case_id")==case["case_id"]]
    by_id={}
    for o in obs:
        ident=o.get("assertion_id")
        if ident in by_id:
            return finish("UNKNOWN","DUPLICATE_OBSERVATION")
        by_id[ident]=o
    available={e["evidence_id"]:e for e in run.get("evidence",[]) if e.get("available") is True and isinstance(e.get("evidence_id"),str)}
    assertions=case.get("assertions",[])
    statuses=[]
    for assertion in assertions:
        o=by_id.get(assertion["assertion_id"])
        if not o or o.get("case_version")!=case["case_version"] or o.get("run_id")!=run["run_id"] or o.get("revision")!=run["revision"] or o.get("kind")!=assertion["kind"]:
            statuses.append("UNKNOWN")
            continue
        ids=o.get("evidence_ids",[])
        status=o.get("status")
        # get_run has independently revalidated file digests, correct case,
        # assertion identity, and note/screenshot semantics. Missing evidence
        # in that view must not be upgraded into a verdict here.
        verified = status in {"PASS","FAIL"} and isinstance(ids,list) and bool(ids) and all(isinstance(ident,str) for ident in ids) and len(set(ids))==len(ids) and all(
            ident in available and available[ident].get("case_id")==case["case_id"] and
            available[ident].get("assertion_id")==assertion["assertion_id"] for ident in ids)
        if verified:
            statuses.append(status)
            item["observation_refs"].append({"case_id":case["case_id"],"case_version":case["case_version"],
                "assertion_id":assertion["assertion_id"],"step_id":o.get("step_id"),"status":status,"evidence_ids":ids})
        else:
            statuses.append("UNKNOWN")
    if "FAIL" in statuses and result.get("status")=="FAIL":
        return finish("FAIL","VERIFIED_ASSERTION_FAILURE")
    if statuses and all(status=="PASS" for status in statuses) and result.get("status")=="PASS":
        return finish("PASS","ALL_MAPPED_ASSERTIONS_VERIFIED")
    return finish("UNKNOWN","EVIDENCE_OR_RESULT_UNVERIFIED")


def coverage(project_id: str, revision: str, run_id: str | None = None) -> dict:
    """Current business-rule inventory and actual evidence for an exact run."""
    from .v2_cases import list_cases
    from .v2_runs import get_run
    _project(project_id,revision)
    selection="NO_RUN_SELECTED"
    run=None
    if run_id is not None:
        _check(isinstance(run_id,str) and bool(run_id) and len(run_id)<=128,"运行标识无效。","run_id")
        run=get_run(run_id)
        if run["project_id"]!=project_id:
            error(409,"RUN_PROJECT_MISMATCH","不能查看其他项目的覆盖证据。","run_id")
        selection="EXPLICIT_RUN" if run["revision"]==revision else "RUN_REVISION_MISMATCH"
    requirements=_inventory(project_id,revision)
    all_cases=list_cases(project_id)
    approved=[case for case in all_cases if case["review_state"]=="approved"]
    rows=[]
    for requirement in requirements:
        ident,version=requirement["requirement_id"],requirement["requirement_version"]
        relevant=[case for case in approved if (ident,version) in _refs(case["requirement_refs"])]
        mapped=[_case_run_status(case,run,selection) for case in relevant]
        states=[item["status"] for item in mapped]
        stale=any(other_id==ident and other_version!=version
                  for case in approved for other_id,other_version in _refs(case["requirement_refs"]))
        if run is not None and selection=="EXPLICIT_RUN":
            stale=stale or any(other_id==ident and other_version!=version for plan in run.get("planned_cases",[])
                              for other_id,other_version in _refs(plan.get("requirement_refs")))
        if selection=="RUN_REVISION_MISMATCH":
            status,reason="UNKNOWN",selection
        elif not mapped:
            prior_run_mapping = run is not None and selection=="EXPLICIT_RUN" and any(
                (ident,version) in _refs(plan.get("requirement_refs")) for plan in run.get("planned_cases",[]))
            if stale:
                status,reason="UNKNOWN","STALE_REQUIREMENT_VERSION"
            elif prior_run_mapping:
                status,reason="UNKNOWN","CURRENT_CASE_NOT_APPROVED_OR_CHANGED"
            else:
                status,reason="NOT_TESTED","NO_APPROVED_CASE_MAPPING"
        elif "FAIL" in states:
            status,reason="FAIL","VERIFIED_MAPPED_CASE_FAILURE"
        elif all(state=="PASS" for state in states):
            status,reason="PASS","ALL_MAPPED_CASES_VERIFIED"
        elif all(state=="NOT_TESTED" for state in states):
            status,reason="NOT_TESTED","MAPPED_CASES_NOT_SELECTED"
        else:
            status,reason="UNKNOWN",selection if selection!="EXPLICIT_RUN" else "MAPPED_CASES_NOT_FULLY_VERIFIED"
        rows.append({"requirement_id":ident,"requirement_version":version,
            "reference":requirement["reference"],"title":requirement["title"],"scope":requirement["scope"],
            "expected":requirement["expected"],"status":status,"reason":reason,"mapped_cases":mapped})
    counts={"approved_total":len(rows),"mapped_total":sum(bool(row["mapped_cases"]) for row in rows)}
    counts.update({status:sum(row["status"]==status for row in rows) for status in ("PASS","FAIL","NOT_TESTED","UNKNOWN")})
    return {"project_id":project_id,"revision":revision,"run_id":run_id,"run_selection":selection,
            "run_revision":run["revision"] if run is not None else None,"run_status":run["status"] if run is not None else None,
            "counts":counts,"rows":rows,"limitations":[
                "分母仅为所选项目版本已人工批准的显式业务规则，未登记需求不在分母。",
                "只接受固定需求版本的最新版已批准用例映射；历史自由文本引用不自动纳入覆盖。",
                "通过仅代表已登记用例的断言及其当前可复核证据，不保证要求全部语义、所有页面、API 或分支均覆盖。",
                "没有选择明确运行时不沿用历史结果；页面/API/代码分支的全项目覆盖率未知。"]}


get_coverage = coverage


@router.get("/knowledge/projects/{project_id}/requirements")
def requirement_list_route(project_id: str, revision: str | None = None) -> list[dict]:
    return list_requirements(project_id,revision)


@router.post("/knowledge/projects/{project_id}/requirements",status_code=201)
def requirement_create_route(project_id: str,payload: dict=Body(...)) -> dict:
    return create_requirement(project_id,payload)


@router.get("/knowledge/projects/{project_id}/requirements/{requirement_id}")
def requirement_detail_route(project_id: str,requirement_id: str,requirement_version: int|None=None) -> dict:
    return get_requirement(project_id,requirement_id,requirement_version)


@router.get("/knowledge/projects/{project_id}/requirements/{requirement_id}/versions")
def requirement_history_route(project_id:str,requirement_id:str) -> list[dict]:
    with _db() as conn:
        _view(_load(conn,project_id,requirement_id))
        return [_view(row) for row in conn.execute("""SELECT * FROM v2_knowledge_requirements
            WHERE project_id=? AND requirement_id=? ORDER BY requirement_version DESC""",
            (project_id,requirement_id)).fetchall()]


@router.post("/knowledge/projects/{project_id}/requirements/{requirement_id}/revisions",status_code=201)
def requirement_revision_route(project_id:str,requirement_id:str,payload:dict=Body(...)) -> dict:
    return revise_requirement(project_id,requirement_id,payload)


@router.post("/knowledge/projects/{project_id}/requirements/{requirement_id}/approve")
def requirement_approve_route(project_id:str,requirement_id:str,payload:dict=Body(...)) -> dict:
    return review_requirement(project_id,requirement_id,payload,"approved")


@router.post("/knowledge/projects/{project_id}/requirements/{requirement_id}/retire")
def requirement_retire_route(project_id:str,requirement_id:str,payload:dict=Body(...)) -> dict:
    return review_requirement(project_id,requirement_id,payload,"retired")


@router.post("/knowledge/projects/{project_id}/paragraphs")
def paragraph_route(project_id:str,payload:dict=Body(...)) -> dict:
    return paragraph_preview(project_id,payload)


@router.get("/knowledge/projects/{project_id}/coverage")
def coverage_route(project_id:str,revision:str,run_id:str|None=None) -> dict:
    return coverage(project_id,revision,run_id)
