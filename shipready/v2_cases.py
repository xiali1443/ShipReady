"""Versioned, explicitly approved acceptance criteria for additive v2 runs.

No executable expressions, arbitrary selector engines or model-approved rules.
Every stored revision is immutable except its review state.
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
_ACTIONS = frozenset({"open", "fill", "select", "click", "wait", "reload", "resize", "read_table", "download", "api", "observe", "wait_requests"})
_ASSERTIONS = frozenset({"text", "text_contains", "visible", "row_count", "money_cents", "persisted_text",
                        "repeated_submission", "csv_header", "csv_rows", "no_overflow", "api_status", "api_field"})
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}$")
_ROLES = frozenset({"button", "textbox", "checkbox", "radio", "combobox", "listbox", "option", "link", "heading",
                    "table", "row", "cell", "columnheader", "rowheader", "status", "alert", "dialog", "tab",
                    "switch", "spinbutton", "list", "listitem", "menuitem", "searchbox", "img", "article"})
_STEP_FIELDS = {"step_id", "action", "target", "target_id", "test_id", "value", "path", "method", "timeout_ms"}
_ASSERT_FIELDS = {"assertion_id", "kind", "target", "target_id", "test_id", "expected", "step_id", "field", "timeout_ms"}
_DEFINITION = {"project_id", "title", "requirement_refs", "preconditions", "steps", "assertions", "oracle_source", "cleanup", "trace_policy"}
_MAX_JSON = 256 * 1024
_MAX_CASES = 200

def _canonical(value: Any) -> str:
    try:
        out = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        if len(out.encode("utf-8")) > _MAX_JSON:
            error(413, "CASE_TOO_LARGE", "用例定义超过 256 KiB。")
        return out
    except (TypeError, ValueError, UnicodeError, RecursionError):
        error(422, "BAD_CASE_JSON", "用例必须是有效的有限 JSON。")

def _require(condition: bool, detail: str, field: str | None = None) -> None:
    if not condition:
        error(422, "INVALID_CASE", detail, field)

def _text(val: Any, field: str, limit: int = 1500, nonblank: bool = True) -> str:
    _require(isinstance(val, str) and len(val) <= limit and (not nonblank or bool(val.strip())), "字段必须是长度受限的文本。", field)
    return val

def _ident(val: Any, field: str) -> str:
    _require(isinstance(val, str) and bool(_ID.fullmatch(val)), "标识符无效。", field)
    return val

def _list(val: Any, field: str, limit: int) -> list:
    _require(isinstance(val, list) and len(val) <= limit, "列表超过限制或格式无效。", field)
    return val

def _path(val: Any, field: str) -> str:
    val = _text(val, field, 600)
    # This is only a relative target path negotiated at run time. Refuse URL
    # schemes, network paths, backslashes, query/fragment, or decoded traversal.
    from urllib.parse import unquote
    decoded = unquote(val)
    _require(not any(c in val or c in decoded for c in ("\\", ":", "?", "#", "\x00"))
             and not decoded.startswith("//") and all(p not in {".", ".."} for p in decoded.split("/")),
             "仅接受登记目标内的相对页面/接口路径。", field)
    return val

def _target(row: dict, field: str, required: bool) -> dict | None:
    target = row.get("target")
    alias = row.get("target_id", row.get("test_id"))
    if target is None and alias is not None:
        target = {"test_id": alias}
    _require(not (target is not None and alias is not None and target != {"test_id": alias}), "定位字段冲突。", field)
    if target is None:
        _require(not required, "需要明确的目标定位。", field)
        return None
    if isinstance(target, str):
        target = {"test_id": target}
    _require(isinstance(target, dict), "目标必须指定 test_id 或 role/name。", field)
    if "test_id" in target:
        _require(set(target) <= {"test_id"}, "test_id 不可同时提供其它定位。", field)
        return {"test_id": _text(target["test_id"], field, 120)}
    _require(set(target) == {"role", "name"} and isinstance(target.get("role"), str) and target["role"] in _ROLES,
             "目标必须指定受支持的 role 和精确可访问名称。", field)
    return {"role": target["role"], "name": _text(target["name"], field, 240)}

def _timeout(row: dict, field: str) -> int | None:
    t = row.get("timeout_ms")
    if t is not None:
        _require(type(t) is int and 50 <= t <= 5000, "等待必须为 50–5000 毫秒。", field)
    return t

def _step(row: Any, index: int) -> dict:
    field = f"steps.{index}"
    _require(isinstance(row, dict) and not set(row) - _STEP_FIELDS, "步骤字段无效。", field)
    action = row.get("action")
    _require(isinstance(action, str) and action in _ACTIONS, "不支持的步骤动作。", field)
    ident = _ident(row.get("step_id", f"s{index+1}"), field+".step_id")
    out = {"step_id": ident, "action": action}
    target = _target(row, field+".target", action in {"fill", "select", "click", "wait", "read_table", "download", "observe"})
    _require(target is None or action in {"fill", "select", "click", "wait", "read_table", "download", "observe"}, "该动作不接受定位。", field)
    if target is not None:
        out["target"] = target
    if action in {"fill", "select"}:
        out["value"] = _text(row.get("value"), field+".value", 1500, nonblank=False)
    elif action == "wait" and row.get("value") is not None:
        out["value"] = _text(row["value"], field+".value")
    elif action == "wait_requests":
        from .runtime_trace import safe_policy_path
        value=row.get("value")
        _require(isinstance(value,dict) and set(value)<= {"path","count","method"} and safe_policy_path(value.get("path"))
                 and type(value.get("count")) is int and 1<=value["count"]<=20
                 and (value.get("method") is None or value["method"] in {"GET","HEAD","POST","PUT","PATCH","DELETE","OPTIONS"}),
                 "等待请求需明确安全路径、1–20 次真实完成和可选HTTP方法。",field)
        out["value"]=value
    elif action == "resize":
        value = row.get("value")
        _require(isinstance(value, dict) and set(value) == {"width", "height"} and
                 all(type(v) is int and 200 <= v <= 2048 for v in value.values()), "视口尺寸需 200–2048。", field)
        out["value"] = value
    elif action == "api":
        method = row.get("method", "GET")
        _require(isinstance(method, str) and method in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"}, "接口方法不支持。", field)
        out["method"], out["path"] = method, _path(row.get("path"), field+".path")
        if row.get("value") is not None:
            _require(method not in {"GET", "HEAD"} and len(_canonical(row["value"]).encode()) <= 32768,
                     "接口体无效或超过大小限制。", field)
            out["value"] = row["value"]
    else:
        _require(row.get("value") is None, "此动作不接受值。", field)
    if action == "open" and row.get("path") is not None:
        out["path"] = _path(row["path"], field+".path")
    _require(row.get("path") is None or action in {"open", "api"}, "此动作不接受路径。", field)
    _require(row.get("method") is None or action == "api", "此动作不接受接口方法。", field)
    timeout = _timeout(row, field+".timeout_ms")
    if timeout is not None:
        out["timeout_ms"] = timeout
    return out

def _assertion(row: Any, index: int, steps: list[dict]) -> dict:
    field = f"assertions.{index}"
    _require(isinstance(row, dict) and not set(row) - _ASSERT_FIELDS, "断言字段无效。", field)
    kind = row.get("kind")
    _require(isinstance(kind, str) and kind in _ASSERTIONS, "不支持的断言类型。", field)
    ident = _ident(row.get("assertion_id", f"a{index+1}"), field+".assertion_id")
    out = {"assertion_id": ident, "kind": kind}
    target_kinds = {"text", "text_contains", "visible", "row_count", "money_cents", "persisted_text", "repeated_submission"}
    target = _target(row, field+".target", kind in target_kinds)
    _require(target is None or kind in target_kinds, "断言不接受此目标定位。", field)
    if target is not None:
        out["target"] = target
    exp = row.get("expected")
    if kind in {"visible", "no_overflow"}:
        exp = True if exp is None else exp
        _require(type(exp) is bool, "此断言的预期须为布尔值。", field)
    elif kind in {"row_count", "money_cents", "repeated_submission", "api_status"}:
        _require(type(exp) is int and abs(exp) <= 10**12 and (kind == "money_cents" or exp >= 0),
                 "预期必须为有限整数（金额以分为单位）。", field)
    elif kind in {"text", "text_contains", "persisted_text"}:
        _text(exp, field+".expected", 1500, nonblank=(kind != "text"))
    elif kind == "csv_header":
        _require(isinstance(exp, list) and bool(exp) and len(exp) <= 100 and
                 all(isinstance(x, str) and len(x) <= 500 for x in exp), "CSV 表头预期须为字符串列表。", field)
    elif kind == "csv_rows":
        _require(isinstance(exp, list) and len(exp) <= 500 and
                 all(isinstance(row_, list) and len(row_) <= 100 and
                     all(isinstance(x, str) and len(x) <= 500 for x in row_) for row_ in exp),
                 "CSV 数据预期须为二维字符串列表。", field)
    elif kind == "api_field":
        _require("expected" in row, "接口字段断言必须提供预期。", field)
        _canonical(exp)
        f = row.get("field")
        if isinstance(f, str):
            f = f.split(".")
        _require(isinstance(f, list) and 1 <= len(f) <= 20 and
                 all((isinstance(k, str) and len(k) <= 150) or (type(k) is int and 0 <= k <= 5000) for k in f),
                 "接口字段路径须是点分字段或字符串/整数列表。", field)
        out["field"] = f
    _require(row.get("field") is None or kind == "api_field", "此断言不接受字段路径。", field)
    out["expected"] = exp
    step_id = row.get("step_id")
    if step_id is not None:
        _require(step_id in [s["step_id"] for s in steps], "断言关联不存在的步骤。", field)
        out["step_id"] = step_id
    timeout = _timeout(row, field+".timeout_ms")
    if timeout is not None:
        out["timeout_ms"] = timeout
    return out

def _trace_policy(raw: Any) -> dict:
    from .runtime_trace import safe_policy_key,safe_policy_path,safe_policy_value
    _require(isinstance(raw,dict) and raw.get("synthetic") is True and set(raw)<=
             {"synthetic","paths","query_values","response_values","dom_values","backend_trace","backend_trace_names"},
             "追踪值仅适用于明确批准的合成数据白名单。","trace_policy")
    out={"synthetic":True}
    paths=raw.get("paths",[])
    _require(isinstance(paths,list) and len(paths)<=30 and all(safe_policy_path(p) for p in paths),
             "追踪路径必须是精确、无查询的安全相对URL路径。","trace_policy.paths")
    out["paths"]=list(dict.fromkeys(paths))
    for field in ("query_values","response_values"):
        values=raw.get(field,{})
        _require(isinstance(values,dict) and len(values)<=8,"追踪字段白名单过大。","trace_policy."+field)
        for key,items in values.items():
            _require(safe_policy_key(key) and isinstance(items,list) and 1<=len(items)<=16 and
                     all(safe_policy_value(v) and (field!="query_values" or isinstance(v,str)) for v in items),
                     "追踪仅可允许有限的明确合成字段值，不允许敏感字段。","trace_policy."+field)
        out[field]=values
    dom=raw.get("dom_values",[])
    _require(isinstance(dom,list) and len(dom)<=32 and all(safe_policy_value(v) for v in dom),
             "DOM 追踪值必须是短小的明确合成白名单。","trace_policy.dom_values")
    out["dom_values"]=dom
    if "backend_trace" in raw:
        _require(type(raw["backend_trace"]) is bool,"后端追踪必须明确布尔开关。","trace_policy.backend_trace")
        out["backend_trace"]=raw["backend_trace"]
    if "backend_trace_names" in raw:
        from .backend_trace_ingest import MAX_SPANS,is_safe_span_name
        labels=raw["backend_trace_names"]
        _require(isinstance(labels,list) and len(labels)<=MAX_SPANS and all(is_safe_span_name(n) for n in labels),
                 "只允许有限、明确批准的安全静态后端标签。","trace_policy.backend_trace_names")
        _require(not labels or raw.get("backend_trace") is True,"启用后端追踪后才能批准额外标签。","trace_policy.backend_trace_names")
        _require(len(set(labels))==len(labels),"后端追踪标签不能重复。","trace_policy.backend_trace_names")
        out["backend_trace_names"]=labels
    return out

def validate_draft(payload: Any) -> dict:
    """Normalize a draft; AI may use this validator, never the review transition."""
    _require(isinstance(payload, dict) and not set(payload) - _DEFINITION, "用例包含未知字段。")
    _canonical(payload)
    project_id = _ident(payload.get("project_id"), "project_id")
    title = _text(payload.get("title"), "title", 160)
    refs = _list(payload.get("requirement_refs", []), "requirement_refs", 30)
    for ref in refs:
        if isinstance(ref, str):
            _text(ref, "requirement_refs", 1000)
        else:
            _require(isinstance(ref, dict) and (isinstance(ref.get("id"), str) or isinstance(ref.get("requirement_id"), str)),
                     "需求引用需要出处标识。", "requirement_refs")
            _canonical(ref)
    preconditions = _list(payload.get("preconditions", []), "preconditions", 30)
    for condition in preconditions:
        _text(condition, "preconditions", 1500)
    steps = [_step(row, n) for n, row in enumerate(_list(payload.get("steps", []), "steps", 50))]
    _require(len({s["step_id"] for s in steps}) == len(steps), "步骤标识重复。", "steps")
    assertions = [_assertion(row, n, steps) for n, row in enumerate(_list(payload.get("assertions", []), "assertions", 50))]
    _require(len({a["assertion_id"] for a in assertions}) == len(assertions), "断言标识重复。", "assertions")
    oracle = payload.get("oracle_source")
    if oracle is not None:
        if isinstance(oracle, str):
            _text(oracle, "oracle_source", 3000, nonblank=False)
        else:
            _require(isinstance(oracle, dict), "独立预期来源须是文字或来源对象。", "oracle_source")
            _canonical(oracle)
    cleanup = payload.get("cleanup", "isolated browser context; authorized synthetic service data only")
    _text(cleanup, "cleanup", 1500, nonblank=False)
    definition={"project_id": project_id, "title": title, "requirement_refs": refs, "preconditions": preconditions,
                "steps": steps, "assertions": assertions, "oracle_source": oracle, "cleanup": cleanup}
    if payload.get("trace_policy") is not None:
        definition["trace_policy"]=_trace_policy(payload["trace_policy"])
    return definition

def rule_digest(definition: dict) -> str:
    # Names and timestamps do not define acceptance. Test inputs and oracle
    # provenance do, so a changed standard is not a verified fix.
    semantic = {k: definition[k] for k in _DEFINITION - {"title", "project_id"} if k in definition}
    return hashlib.sha256(_canonical({"schema": "case-rule-v2.1", "rule": semantic}).encode("utf-8")).hexdigest()

def _validate_approval(d: dict) -> None:
    oracle = d.get("oracle_source")
    has_source = (isinstance(oracle, str) and bool(oracle.strip())) or (
        isinstance(oracle, dict) and bool(oracle) and str(oracle.get("kind", "")).lower() not in
        {"actual", "observed", "target", "page", "runtime", "self"} and
        any(isinstance(oracle.get(k), str) and bool(oracle[k].strip()) for k in ("source", "id", "reference", "description", "text")))
    _require(bool(d["requirement_refs"]) and bool(has_source) and bool(d["assertions"]),
             "批准前必须提供需求引用、独立预期来源及断言。不能使用待测实际值充当预期。", "oracle_source")
    from .v2_knowledge import validate_requirement_refs
    validate_requirement_refs(d["project_id"],d["requirement_refs"])
    steps = d["steps"]
    for a in d["assertions"]:
        prefix = steps
        if a.get("step_id") is not None:
            prefix = steps[:next(i for i, s in enumerate(steps) if s["step_id"] == a["step_id"])+1]
        actions = [s["action"] for s in prefix]
        kind = a["kind"]
        _require(kind != "persisted_text" or "reload" in actions, "持久化断言之前必须有刷新步骤。", "assertions")
        _require(kind != "repeated_submission" or actions.count("click") >= 2, "重复提交断言之前至少需要两次点击。", "assertions")
        _require(not kind.startswith("csv_") or "download" in actions, "CSV 断言之前必须有下载步骤。", "assertions")
        _require(not kind.startswith("api_") or "api" in actions, "接口断言之前必须有登记接口步骤。", "assertions")

@contextmanager
def _db():
    conn = connect()
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS v2_cases(
            case_id TEXT NOT NULL, case_version INTEGER NOT NULL, project_id TEXT NOT NULL,
            definition TEXT NOT NULL, review_state TEXT NOT NULL, rule_digest TEXT NOT NULL,
            created_at TEXT NOT NULL, reviewed_at TEXT,
            PRIMARY KEY(case_id,case_version))""")
        conn.execute("CREATE INDEX IF NOT EXISTS v2_cases_project_idx ON v2_cases(project_id,case_id,case_version)")
        conn.commit()
        yield conn
    finally:
        conn.close()

def _row(row) -> dict:
    if row is None:
        error(404, "CASE_NOT_FOUND", "用例或指定用例版本不存在。")
    return {**json.loads(row["definition"]), "case_id": row["case_id"], "case_version": row["case_version"],
            "project_id": row["project_id"], "review_state": row["review_state"], "rule_digest": row["rule_digest"],
            "created_at": row["created_at"], "reviewed_at": row["reviewed_at"]}

def _load(conn, case_id: str, version: int | None = None):
    if version is None:
        return conn.execute("SELECT * FROM v2_cases WHERE case_id=? ORDER BY case_version DESC LIMIT 1", (case_id,)).fetchone()
    return conn.execute("SELECT * FROM v2_cases WHERE case_id=? AND case_version=?", (case_id, version)).fetchone()

def _check_project(project_id: str) -> None:
    # Provenance: case belongs to a real imported project, not an arbitrary ID.
    from .v2_projects import get_revision
    get_revision(project_id, None)

def _insert(conn, d: dict, case_id: str, version: int) -> dict:
    conn.execute("INSERT INTO v2_cases VALUES (?,?,?,?,?,?,?,NULL)",
                 (case_id, version, d["project_id"], _canonical(d), "draft", rule_digest(d), utc_now()))
    return _row(_load(conn, case_id, version))

def create_case(payload: dict) -> dict:
    d = validate_draft(payload)
    _check_project(d["project_id"])
    with _db() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        count = conn.execute("SELECT count(DISTINCT case_id) FROM v2_cases WHERE project_id=?", (d["project_id"],)).fetchone()[0]
        if count >= _MAX_CASES:
            error(409, "CASE_LIMIT", "该项目达到用例数量上限。")
        return _insert(conn, d, new_id("case"), 1)

def get_case(case_id: str, case_version: int | None = None) -> dict:
    with _db() as conn:
        return _row(_load(conn, case_id, case_version))

def list_cases(project_id: str) -> list[dict]:
    with _db() as conn:
        rows = conn.execute("""SELECT t.* FROM v2_cases t INNER JOIN
            (SELECT case_id,MAX(case_version) AS ver FROM v2_cases WHERE project_id=? GROUP BY case_id) latest
            ON t.case_id=latest.case_id AND t.case_version=latest.ver
            ORDER BY t.created_at DESC,t.case_id""", (project_id,)).fetchall()
        return [_row(r) for r in rows]

@router.post("/cases", status_code=201)
def case_create(payload: dict = Body(...)) -> dict:
    return create_case(payload)

@router.get("/cases")
def cases_list(project_id: str) -> list[dict]:
    return list_cases(project_id)

@router.get("/cases/export")
def cases_export(project_id: str) -> dict:
    _check_project(project_id)
    return {"schema": "shipready.v2.cases", "cases": [{k: c[k] for k in _DEFINITION if k in c} for c in list_cases(project_id)]}

@router.post("/cases/import", status_code=201)
def cases_import(payload: dict = Body(...)) -> dict:
    _require(set(payload) <= {"project_id", "cases", "schema"} and "cases" in payload,
             "批量导入字段无效。")
    project_id = _ident(payload.get("project_id"), "project_id")
    _check_project(project_id)
    rows = _list(payload["cases"], "cases", 100)
    _require(bool(rows), "批量用例不能为空。", "cases")
    definitions = []
    for row in rows:
        _require(isinstance(row, dict), "批量用例必须为对象。", "cases")
        definitions.append(validate_draft({**row, "project_id": project_id}))
    with _db() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        count = conn.execute("SELECT count(DISTINCT case_id) FROM v2_cases WHERE project_id=?", (project_id,)).fetchone()[0]
        if count + len(definitions) > _MAX_CASES:
            error(409, "CASE_LIMIT", "批量导入会超过用例数量上限。")
        return {"cases": [_insert(conn, d, new_id("case"), 1) for d in definitions]}

@router.post("/cases/openapi-draft")
def openapi_draft(payload: dict = Body(...)) -> dict:
    """Parse operator-supplied JSON. No URL fetching, $ref traversal, or requests."""
    _require(set(payload) <= {"project_id","openapi"},"OpenAPI 草拟字段无效。")
    project_id = _ident(payload.get("project_id"),"project_id")
    _check_project(project_id)
    document = payload.get("openapi")
    _require(isinstance(document,dict) and isinstance(document.get("paths"),dict),"需要本地 OpenAPI JSON 的 paths 对象。")
    _canonical(document)
    drafts,questions = [],[]
    for path,operations in document["paths"].items():
        if not isinstance(path,str) or not path.startswith("/") or not isinstance(operations,dict):
            continue
        for method,op in operations.items():
            if method.upper() not in {"GET","HEAD","POST","PUT","PATCH","DELETE"} or not isinstance(op,dict):
                continue
            if len(drafts)>=30:
                questions.append("最多草拟前 30 个接口操作，其余需单独选择。")
                return {"drafts":drafts,"questions":questions}
            response_map = op.get("responses")
            codes = [int(k) for k in response_map if isinstance(k,str) and len(k)==3 and k.isdecimal() and 200<=int(k)<300] if isinstance(response_map,dict) else []
            title = op.get("summary") if isinstance(op.get("summary"),str) else method.upper()+" "+path
            refs=[{"id":method.upper()+" "+path,"source":"operator-supplied OpenAPI JSON","pointer":"/paths/"+path.replace("~","~0").replace("/","~1")+"/"+method}]
            steps,assertions=[],[]
            source=None
            if "{" in path or "}" in path or len(codes)!=1 or method.upper() not in {"GET","HEAD"}:
                questions.append(method.upper()+" "+path+": 请人工补齐参数、请求体或准确独立预期后再审核。")
            else:
                try:
                    safe_path=_path(path,"openapi.paths")
                    steps=[{"action":"api","path":safe_path,"method":method.upper()}]
                    assertions=[{"kind":"api_status","expected":min(codes)}]
                    source="OpenAPI JSON documented response code "+str(min(codes))
                except Exception:
                    questions.append("接口路径不符合登记限制。")
            drafts.append(validate_draft({"project_id":project_id,"title":title.strip()[:160] or "OpenAPI draft",
                          "requirement_refs":refs,"preconditions":[],"steps":steps,"assertions":assertions,
                          "oracle_source":source}))
    return {"drafts":drafts,"questions":questions}

@router.get("/cases/{case_id}")
def case_detail(case_id: str, case_version: int | None = None) -> dict:
    return get_case(case_id, case_version)

@router.get("/cases/{case_id}/versions")
def case_history(case_id: str) -> list[dict]:
    with _db() as conn:
        rows = conn.execute("SELECT * FROM v2_cases WHERE case_id=? ORDER BY case_version DESC", (case_id,)).fetchall()
        if not rows:
            error(404, "CASE_NOT_FOUND", "用例不存在。")
        return [_row(r) for r in rows]

@router.put("/cases/{case_id}", status_code=201)
def case_edit(case_id: str, payload: dict = Body(...)) -> dict:
    with _db() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        old = _row(_load(conn, case_id))
        info = dict(payload)
        base = info.pop("base_case_version", None)
        alias = info.pop("case_version", None)
        if base is not None and alias is not None and base != alias:
            error(422, "INVALID_CASE_VERSION", "版本字段冲突。")
        base = base if base is not None else alias
        if base is not None and (type(base) is not int or base != old["case_version"]):
            error(409, "STALE_CASE", "用例已更新，请重新读取后再编辑。")
        _require("project_id" not in info or info["project_id"] == old["project_id"], "不可迁移用例到其它项目。")
        definition = validate_draft({**{k: old[k] for k in _DEFINITION if k in old}, **info})
        if old["case_version"] >= 200:
            error(409, "CASE_VERSION_LIMIT", "该用例达到版本数上限。")
        return _insert(conn, definition, case_id, old["case_version"]+1)

@router.post("/cases/{case_id}/copy", status_code=201)
def case_copy(case_id: str, payload: dict = Body(default={})) -> dict:
    _require(set(payload) <= {"case_version", "title"}, "复制字段无效。")
    ver = payload.get("case_version")
    _require(ver is None or (type(ver) is int and ver > 0), "复制用例版本格式无效。")
    old = get_case(case_id, ver)
    definition = {k: old[k] for k in _DEFINITION if k in old}
    if "title" in payload:
        definition["title"] = payload["title"]
    return create_case(definition)

def _review(case_id: str, payload: dict, state: str) -> dict:
    _require(set(payload) <= {"case_version"}, "审核请求字段无效。")
    version = payload.get("case_version")
    _require(version is None or (type(version) is int and version > 0), "用例版本格式无效。", "case_version")
    with _db() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _row(_load(conn, case_id, version))
        if state == "approved":
            if row["review_state"] == "retired":
                error(409, "CASE_RETIRED", "已停用版本不可再次批准，请派生草稿。")
            _validate_approval(row)
        if row["review_state"] != state:
            conn.execute("UPDATE v2_cases SET review_state=?, reviewed_at=? WHERE case_id=? AND case_version=?",
                         (state, utc_now(), case_id, row["case_version"]))
        return _row(_load(conn, case_id, row["case_version"]))

@router.post("/cases/{case_id}/approve")
def case_approve(case_id: str, payload: dict = Body(default={})) -> dict:
    return _review(case_id, payload, "approved")

@router.post("/cases/{case_id}/retire")
def case_retire(case_id: str, payload: dict = Body(default={})) -> dict:
    return _review(case_id, payload, "retired")
