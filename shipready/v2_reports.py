"""V2 exports: saved functional truth and optional, separately labeled advice.

Exporting never starts a model task. A source/index/model service failure cannot
prevent export of the saved functional report. Evidence is checked again at read
time without modifying the historical run record.
"""
from __future__ import annotations

import json
from copy import deepcopy
from html import escape
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, Response
from starlette.exceptions import HTTPException

from .report_exports import _literal, _markdown, report_pdf
from .v2_common import error

router = APIRouter()
_TERMINAL_COMPARABLE = {"PASS", "FAIL", "PARTIAL"}
_STATUS = {"QUEUED", "RUNNING", "PASS", "FAIL", "PARTIAL", "BLOCKED", "UNVERIFIED", "CANCELLED"}
_RUNTIME_SECTIONS = (
    ("coverage", "已批准需求与实测覆盖（独立证据，不是自动通过率）"),
    ("runtime_trace", "运行态 Trace（客户端实际观察、仅元数据）"),
    ("backend_trace", "服务自报 Span（非独立执行证明，默认关闭）"),
    ("api_coverage", "已批准 API 实际请求覆盖（HTTP 观察，不是业务 PASS）"),
    ("trace_links", "运行 Trace 与源码候选（不证明代码执行或根因）"),
    ("agent_analysis", "独立 SOL Agent 建议（模型标识仅声明，不改变功能判定）"),
)


def _run_services():
    # Deferred import: 02 retains exclusive ownership of its routes and store.
    from . import v2_runs
    return v2_runs


def _dict_rows(value: Any, cap: int) -> list[dict[str, Any]]:
    return [row for row in value[:cap] if isinstance(row, dict)] if isinstance(value, list) else []


def _selected(value: object, keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: value[key] for key in keys if key in value} if isinstance(value, dict) else {}


def _json(value: Any, limit: int = 18000) -> str:
    text = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)
    return text if len(text) <= limit else text[:limit] + "\n[报告展示内容过长，已截断；请打开对应详情。]"


def _case_id(case: dict[str, Any]) -> str:
    return str(case.get("case_id") or case.get("id") or "")


def _diagnostic_scope(payload: dict[str, Any], run: dict[str, Any]) -> None:
    """Reject a diagnostic that is not tied to this exact saved run/revision."""
    if not isinstance(payload, dict) or any(payload.get(k) != run.get(k)
            for k in ("run_id", "project_id", "revision")):
        raise ValueError("diagnostic scope mismatch")


def _coverage_summary(payload: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
    _diagnostic_scope(payload, run)
    result = _selected(payload, ("run_id", "project_id", "revision", "run_selection", "limitations"))
    result["counts"] = _selected(payload.get("counts"),
        ("approved_total", "mapped_total", "PASS", "FAIL", "NOT_TESTED", "UNKNOWN"))
    result["rows"] = []
    truncated = len(payload.get("rows", [])) > 128
    case_budget, observation_budget = 128, 512
    for row in _dict_rows(payload.get("rows"), 128):
        entry = _selected(row, ("requirement_id", "requirement_version", "reference", "title", "status", "reason"))
        entry["mapped_cases"] = []
        truncated = truncated or len(row.get("mapped_cases", [])) > case_budget
        for case in _dict_rows(row.get("mapped_cases"), case_budget):
            item = _selected(case, ("case_id", "case_version", "rule_digest", "status", "reason"))
            truncated = truncated or len(case.get("observation_refs", [])) > observation_budget
            item["observation_refs"] = [_selected(obs, ("case_id", "case_version", "assertion_id", "step_id",
                "status", "evidence_ids")) for obs in _dict_rows(case.get("observation_refs"), observation_budget)]
            entry["mapped_cases"].append(item)
            case_budget -= 1
            observation_budget -= len(item["observation_refs"])
        result["rows"].append(entry)
    result["report_truncated"] = bool(truncated)
    return result


def _trace_summary(payload: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
    _diagnostic_scope(payload, run)
    result = _selected(payload, ("run_id", "project_id", "revision", "source", "evidence_ids", "limitations", "truncated",
        "available_case_ids", "missing_case_ids"))
    # Export only actual event identifiers, timing, scope and safe metadata.
    # Even opt-in synthetic query/response values stay in the trace endpoint.
    events = [row for row in payload.get("events", []) if isinstance(row, dict) and not _backend_event(row)]
    result["events"] = [_selected(row, ("event_id", "seq", "elapsed_ms", "ts", "kind", "case_id", "case_version",
        "step_id", "active_step_id", "request_id", "method", "path", "status", "duration_ms", "summary", "source",
        "observation_ids", "observation_evidence_ids", "value_available", "level", "evidence_id"))
        for row in events[:256]]
    result["report_truncated"] = len(events) > 256
    result["metadata_only"] = True
    return result


def _backend_event(row: dict[str, Any]) -> bool:
    kind = row.get("kind")
    # Even an invalid backend marker cannot become independent client proof.
    return row.get("basis") == "service_reported" or (isinstance(kind, str) and kind.startswith("backend_"))


def _backend_trace_summary(payload: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
    _diagnostic_scope(payload, run)
    result = _selected(payload, ("run_id", "project_id", "revision", "limitations", "truncated",
        "backend_trace_enabled_case_ids", "backend_trace_received_case_ids", "backend_trace_invalid_case_ids",
        "backend_trace_missing_case_ids"))
    result.update(basis="service_reported_spans_and_client_observed_markers", independently_verified_execution=False,
        backend_execution="unknown", coverage_confirmed=False, metadata_only=True)
    backend = [row for row in payload.get("events", []) if isinstance(row, dict) and _backend_event(row)]
    events = []
    for row in backend:
        # Only the collector's explicitly classified metadata is reportable.
        if not isinstance(row.get("kind"), str):
            continue
        if row["kind"] not in {"backend_trace_received", "backend_trace_invalid", "backend_trace_missing", "backend_span"}:
            continue
        basis = "client_observed" if row["kind"] in {"backend_trace_invalid", "backend_trace_missing"} else "service_reported"
        if row.get("basis") != basis:
            continue
        entry = _selected(row, ("event_id", "seq", "elapsed_ms", "ts", "kind", "case_id", "case_version", "step_id",
            "active_step_id", "request_id", "evidence_id", "status", "span_count", "service_truncated", "reason",
            "protocol_version", "span_id", "parent_id", "name", "span_kind", "start_offset_ms", "end_offset_ms", "duration_ms"))
        entry.update(basis=basis, independently_verified_execution=False, coverage_confirmed=False,
            backend_execution="unknown")
        events.append(entry)
    result["events"] = events[:256]
    result["report_truncated"] = len(events) > 256
    result["withheld_event_count"] = len(backend) - len(events)
    result["availability"] = ("service_report_received" if any(row["kind"] == "backend_trace_received" for row in events)
        else "observed_missing_or_invalid" if events else "not_recorded_or_not_enabled")
    return result


def _api_coverage_summary(payload: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
    _diagnostic_scope(payload, run)
    statuses = {"OBSERVED_HTTP_SUCCESS", "OBSERVED_HTTP_ERROR", "NOT_TESTED", "INCOMPLETE", "UNKNOWN"}
    result = _selected(payload, ("run_id", "project_id", "revision", "run_selection", "run_revision", "run_status",
        "trace_available", "trace_truncated", "limitations"))
    result["counts"] = _selected(payload.get("counts"), ("approved_total", "OBSERVED_HTTP_SUCCESS", "OBSERVED_HTTP_ERROR",
        "NOT_TESTED", "INCOMPLETE", "UNKNOWN"))
    result["business_verdict_inferred"] = False
    result["rows"] = []
    truncated = len(payload.get("rows", [])) > 128
    request_budget, ref_budget = 256, 1024
    for row in _dict_rows(payload.get("rows"), 128):
        entry = _selected(row, ("inventory_id", "version", "endpoint_id", "reference", "method", "path_template", "status", "reason"))
        if entry.get("status") not in statuses:
            entry.update(status="UNKNOWN", reason="UNRECOGNIZED_OBSERVATION_STATUS")
        entry["requests"] = []
        truncated = truncated or len(row.get("requests", [])) > request_budget
        for request in _dict_rows(row.get("requests"), request_budget):
            item = _selected(request, ("request_id", "case_id", "case_version", "method", "path", "http_status", "forwarded",
                "completed", "ambiguous"))
            path = item.get("path")
            if isinstance(path, str) and ("?" in path or "#" in path or "://" in path):
                item["path"] = "[path-withheld]"
            truncated = truncated or len(request.get("trace_refs", [])) > ref_budget
            item["trace_refs"] = [_selected(ref, ("event_id", "evidence_id", "kind", "seq"))
                for ref in _dict_rows(request.get("trace_refs"), ref_budget)]
            entry["requests"].append(item)
            request_budget -= 1
            ref_budget -= len(item["trace_refs"])
        result["rows"].append(entry)
    result["report_truncated"] = bool(truncated)
    return result


def _trace_link_summary(payload: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
    _diagnostic_scope(payload, run)
    result = _selected(payload, ("run_id", "project_id", "revision", "source_binding", "unknowns", "limitations",
        "trace_truncated", "missing_case_ids"))
    candidate_boundary = {"candidate_only": True, "coverage_confirmed": False, "backend_execution": "unknown"}
    result.update(candidate_boundary)
    result["links"] = [{**_selected(row, ("link_id", "event_id", "event_kind", "source_ref_id", "path", "symbol",
        "start_line", "end_line", "line", "line_kind", "snippet_hash", "kind", "basis", "confidence", "limitations",
        "evidence_ids", "case_id", "case_version", "step_id", "assertion_id", "seq", "request_id", "source_binding",
        "related_case_ids", "runtime_observation_verified")), **candidate_boundary}
        for row in _dict_rows(payload.get("links"), 128)]
    # Actual request/response order is not proof of an incorrect repaint or
    # backend function execution. Preserve the linked event IDs and caveat.
    result["runtime_relations"] = []
    for row in _dict_rows(payload.get("runtime_relations"), 128):
        if row.get("kind") == "service_reported_span":
            if row.get("basis") != "service_reported":
                continue
            item = _selected(row, ("relation_id", "kind", "basis", "case_id", "case_version", "request_id", "event_id",
                "envelope_event_id", "request_event_id", "response_event_id", "request_seq", "response_seq", "span_event_seq",
                "origin_step_id", "step_id", "response_active_step_id", "response_kind", "response_status", "span_id",
                "parent_id", "name", "span_kind", "start_offset_ms", "end_offset_ms", "duration_ms", "status",
                "service_truncated", "evidence_ids", "limitations"))
            item.update(candidate_boundary, backend_execution="service_reported_not_independently_verified", source_ref_id=None)
        else:
            item = {**_selected(row, ("relation_id", "kind", "basis", "case_id", "case_version", "request_id",
                "later_request_id", "request_event_id", "response_event_id", "later_request_event_id", "later_response_event_id",
                "request_seq", "response_seq", "later_request_seq", "later_response_seq", "origin_step_id", "response_active_step_id",
                "response_kind", "status", "method", "blocked_or_redirected", "following_failed_assertion_event_ids",
                "evidence_ids", "limitations")), **candidate_boundary}
        result["runtime_relations"].append(item)
    if isinstance(payload.get("backend_observation"), dict):
        backend = _selected(payload["backend_observation"], ("authorized", "enabled_case_ids", "received_request_count",
            "reported_span_count", "linked_span_count", "missing_request_count", "invalid_request_count", "truncated"))
        backend.update(basis="service_reported_only", coverage_confirmed=False, backend_execution="unknown")
        result["backend_observation"] = backend
    result["report_truncated"] = len(payload.get("links", [])) > 128 or len(payload.get("runtime_relations", [])) > 128
    return result


def _diagnostics(run: dict[str, Any]) -> dict[str, Any]:
    """Read diagnostics independently from the verdict; never invoke a model."""
    result: dict[str, Any] = {
        "source": None, "impact": None, "analysis": [], "coverage": None,
        "runtime_trace": None, "backend_trace": None, "api_coverage": None, "trace_links": None,
        "agent_analysis": [], "limitations": [],
    }
    run_id = str(run["run_id"])
    if run.get("functional_status") not in _TERMINAL_COMPARABLE:
        result["limitations"].append("功能验收尚未获得完整结论，源码定位与影响分析暂不作为确定结论。")
    else:
        try:
            from .v2_source import analyze_run
            source = analyze_run(run_id)
            summary = _selected(source, ("run_id", "project_id", "revision", "source_binding", "limitations"))
            summary["candidate_only"] = True
            refs = source.get("source_refs", source.get("candidates", [])) if isinstance(source, dict) else []
            summary["source_refs"] = [
                _selected(row, ("ref_id", "revision", "path", "symbol", "start_line", "end_line",
                                "snippet_hash", "reason", "evidence_ids", "case_ids"))
                for row in _dict_rows(refs, 30)
            ]
            result["source"] = summary
        except Exception:
            result["limitations"].append("本地源码候选暂不可用。功能结果与报告导出不受影响。")
        try:
            from .v2_source import get_impact
            impact = get_impact(run_id)
            result["impact"] = _selected(impact, ("run_id", "revision", "source_binding", "kind",
                "changed_refs", "edges", "affected_features", "recommended_case_ids", "unknowns",
                "expand_regression", "limitations"))
        except Exception:
            result["limitations"].append("变更影响分析暂不可用；不能据此认定其他功能无风险。")
    try:
        from .v2_analysis import list_analysis
        jobs = list_analysis(run_id)
        case_ids = {_case_id(case) for case in _dict_rows(run.get("cases"), 128)}
        for job in _dict_rows(jobs, 40):
            if (job.get("run_id") != run_id or (job.get("case_id") and job.get("case_id") not in case_ids)
                    or any(job.get(k) not in (None, run.get(k)) for k in ("project_id", "revision"))):
                continue
            result["analysis"].append(_selected(job, ("job_id", "run_id", "case_id", "status", "facts",
                "hypotheses", "suggestions", "source_ref_ids", "evidence_ids", "limitations",
                "analysis_status", "created_at", "finished_at", "provider", "model", "task", "impacts", "expand_regression")))
        if not result["analysis"]:
            result["limitations"].append("未记录此运行的AI 建议（可能尚未请求或未启用）。")
    except Exception:
        result["limitations"].append("独立 AI 结果暂不可用；报告未请求新的模型调用。")
    try:
        from .v2_knowledge import get_coverage
        result["coverage"] = _coverage_summary(get_coverage(run["project_id"], run["revision"], run_id), run)
    except Exception:
        result["limitations"].append("需求覆盖暂不可用；不能据此宣称已验收全部需求。")
    try:
        from .v2_runs import get_trace
        trace = get_trace(run_id)
        result["runtime_trace"] = _trace_summary(trace, run)
        try:
            result["backend_trace"] = _backend_trace_summary(trace, run)
        except Exception:
            result["limitations"].append("服务自报 Span 暂不可用；不宣称后台执行或代码覆盖。")
    except Exception:
        result["limitations"].append("此运行的真实 Trace 暂不可用；不会伪造历史运行事件。")
    try:
        from .v2_api_coverage import get_api_coverage
        result["api_coverage"] = _api_coverage_summary(get_api_coverage(run["project_id"], run["revision"], run_id), run)
    except Exception:
        result["limitations"].append("批准 API 观察覆盖暂不可用；不能据此宣称业务通过或接口已覆盖。")
    try:
        from .v2_source import get_trace_links
        result["trace_links"] = _trace_link_summary(get_trace_links(run_id), run)
    except Exception:
        result["limitations"].append("Trace 与源码候选连接暂不可用；不推断实际执行了某行代码。")
    try:
        from .v2_agent_analysis import list_agent_analysis_readonly
        case_ids = {_case_id(case) for case in _dict_rows(run.get("cases"), 128)}
        for job in _dict_rows(list_agent_analysis_readonly(run_id), 40):
            try:
                _diagnostic_scope(job, run)
            except ValueError:
                continue
            if job.get("case_id") and job.get("case_id") not in case_ids:
                continue
            item = _selected(job, ("job_id", "run_id", "project_id", "revision", "case_id",
                "provider", "model", "task", "status", "facts", "hypotheses", "suggestions", "impacts", "source_ref_ids",
                "evidence_ids", "limitations", "created_at", "finished_at", "expand_regression", "worker_model", "model_verified",
                "worker_model_is_declaration", "agent_execution_confirmed", "worker_submission_received", "platform_model_calls",
                "trace_status", "trace_evidence_ids"))
            # Advice is historical. Advertise current trace verification
            # separately instead of pretending an old citation is still valid.
            refs = {eid for eid in item.get("trace_evidence_ids", []) if isinstance(eid, str)}
            verified = set((result["runtime_trace"] or {}).get("evidence_ids", [])) & refs
            item["verified_trace_evidence_ids"] = sorted(verified)
            item["trace_evidence_status"] = ("not_referenced" if not refs else "verified" if refs == verified else "unverified")
            result["agent_analysis"].append(item)
    except Exception:
        result["limitations"].append("独立 SOL Agent 建议暂不可用；报告不会领取或发送工单。")
    return result


def report_snapshot(run_id: str) -> dict[str, Any]:
    services = _run_services()
    original = services.get_run(run_id)
    if not isinstance(original, dict):
        error(404, "RUN_NOT_FOUND", "验收运行不存在。")
    run = deepcopy(original)
    if (run.get("run_id") or run.get("id")) != run_id:
        error(409, "RUN_SCOPE_MISMATCH", "运行记录无法核对。")
    run["run_id"] = run_id
    run["functional_status"] = run.get("functional_status", run.get("status", "UNVERIFIED"))
    if run["functional_status"] not in _STATUS:
        run["functional_status"] = "UNVERIFIED"
    saved_functional_status = run.get("recorded_status", run["functional_status"])
    if saved_functional_status not in _STATUS:
        saved_functional_status = "UNVERIFIED"
    # Evidence manifest belongs to the saved run. Never expose filesystem paths.
    records = {}
    duplicates = set()
    for row in _dict_rows(run.get("evidence"), 1024):
        ident = row.get("evidence_id")
        if not isinstance(ident, str) or not ident:
            continue
        if ident in records:
            duplicates.add(ident)
        else:
            records[ident] = row
    integrity: dict[str, Any] = {}
    for ident, row in records.items():
        item = _selected(row, ("evidence_id", "filename", "kind", "sha256", "bytes", "case_id", "assertion_id"))
        try:
            if ident in duplicates:
                raise ValueError("duplicate manifest identity")
            services.verified_evidence_path(run_id, ident)
            item["verified"] = True
        except Exception:
            # An unavailable evidence verifier fails closed without suppressing the report.
            item["verified"] = False
            item["reason"] = "证据缺失、不可核对或已改变。"
        integrity[ident] = item
    qualifications = []
    statuses: list[str] = []
    for case in _dict_rows(run.get("cases"), 128):
        ident, current = _case_id(case), str(case.get("status", "UNVERIFIED"))
        saved = str(case.get("recorded_status", current))
        linked = case.get("evidence_ids", [])
        ids = list(dict.fromkeys(x for x in linked if isinstance(x, str))) if isinstance(linked, list) else []
        valid_ids = {eid for eid in ids if integrity.get(eid, {}).get("verified")
                     and integrity[eid].get("case_id") == ident}
        # get_run has already revalidated each actual observation. Preserve a
        # still-confirmed failure even when unrelated evidence was erased. If
        # the evidence changed again between that read and this export, fail closed.
        observations = [row for row in _dict_rows(run.get("observations"), 4096)
                        if row.get("case_id") == ident and row.get("status") in {"PASS", "FAIL"}]
        if observations:
            verified_observations = [row for row in observations if isinstance(row.get("evidence_ids"), list)
                and row["evidence_ids"] and all(eid in valid_ids for eid in row["evidence_ids"])]
            confirmed = (any(row.get("status") == "FAIL" for row in verified_observations)
                         if current == "FAIL" else bool(verified_observations) and len(verified_observations) == len(observations))
        else:
            confirmed = bool(ids) and set(ids) == valid_ids
        if current in {"PASS", "FAIL", "PARTIAL"} and not confirmed:
            current = "UNVERIFIED"
        if current not in _STATUS:
            current = "UNVERIFIED"
        statuses.append(current)
        qualifications.append({"case_id": ident, "saved_status": saved, "report_status": current,
            "evidence_confirmed": bool(confirmed),
            "verified_evidence_ids": [eid for eid in ids if integrity.get(eid, {}).get("verified")
                                      and integrity[eid].get("case_id") == ident]})
    report_status = run["functional_status"]
    if report_status in _TERMINAL_COMPARABLE:
        if not statuses:
            report_status = "UNVERIFIED"
        elif "FAIL" in statuses:
            report_status = "FAIL"
        elif statuses and set(statuses) == {"PASS"} and report_status == "PASS":
            report_status = "PASS"
        elif "PASS" in statuses or "PARTIAL" in statuses:
            report_status = "PARTIAL"
        else:
            report_status = "UNVERIFIED"
    return {**run, "report_version": 2,  "saved_functional_status": saved_functional_status,
            "report_functional_status": report_status, "case_qualifications": qualifications,
            "evidence_integrity": list(integrity.values()), "diagnostics": _diagnostics(run)}


def _qualified_cases(report: dict[str, Any]) -> list[dict[str, Any]]:
    qualification = {row["case_id"]: row for row in report["case_qualifications"]}
    evidence = {row["evidence_id"]: row for row in report["evidence_integrity"]}
    result = []
    for case in _dict_rows(report.get("cases"), 128):
        ident = _case_id(case)
        checked = qualification.get(ident, {})
        ids = checked.get("verified_evidence_ids", [])
        result.append({**case, "id": ident, "status": checked.get("report_status", "UNVERIFIED"),
            "saved_status": checked.get("saved_status", case.get("status")), "evidence_ids": ids,
            "evidence": [evidence[eid]["filename"] for eid in ids if isinstance(evidence[eid].get("filename"), str)]})
    return result


def _appendices(report: dict[str, Any]) -> list[dict[str, str]]:
    diagnostic = report["diagnostics"]
    return [
        {"title": "源码定位候选（推断，不是已证明根因）", "text": _json(diagnostic["source"], 1700)},
        {"title": "预测/真实变更影响及建议复测（不代表已经执行）", "text": _json(diagnostic["impact"], 1700)},
        {"title": "独立 AI 建议（不改变功能判定）", "text": _json(diagnostic["analysis"], 1700)},
        *[{"title": title, "text": _json(diagnostic[key], 1700)} for key, title in _RUNTIME_SECTIONS
            if diagnostic.get(key) is not None],
        {"title": "局限和证据说明", "text": _json(diagnostic["limitations"], 1700)},
    ]


def _compat_run(report: dict[str, Any]) -> dict[str, Any]:
    return {**report, "id": report["run_id"], "status": report["report_functional_status"],
            "fixture": "project:" + str(report.get("project_id", "")),
            "model_mode": "mock", "cases": _qualified_cases(report),
            "events": report.get("events", []), "v2_appendix": [
                {"title": "历史及当前证据结论", "text": (
                    f"历史保存结论：{report['saved_functional_status']}。"
                    f"本次报告（重新校核证据）：{report['report_functional_status']}。"
                    "源码、影响及AI 建议单独标记。")},
                *_appendices(report)]}


def _render_html(report: dict[str, Any]) -> str:
    e = lambda value: escape(str(value if value is not None else ""), quote=True)
    rows = []
    evidence = {row["evidence_id"]: row for row in report["evidence_integrity"]}
    for case in _qualified_cases(report):
        links = " ".join(f'<a href="evidence/{quote(eid, safe="")}">{e(evidence[eid].get("filename", eid))}</a>'
                         for eid in case["evidence_ids"]) or "无已核验证据"
        rows.append(f"<tr><th>{e(case.get('title') or case['id'])}<small>{e(case['id'])}</small></th>"
                    f"<td>{e(case['status'])}<small>历史：{e(case['saved_status'])}</small></td>"
                    f"<td><pre>{e(_json(case.get('expected')))}</pre></td>"
                    f"<td><pre>{e(_json(case.get('actual')))}</pre></td><td>{links}</td></tr>")
    appendix = "".join(f"<h2>{e(title)}</h2><pre>{e(_json(report['diagnostics'].get(key)))}</pre>"
        for key, title in (("source", "源码定位候选（推断，不是已证明根因）"),
            ("impact", "变更影响与推荐复测（待执行）"), ("analysis", "独立 AI 建议（不作为功能裁判）"),
            *_RUNTIME_SECTIONS, ("limitations", "局限与待确认事项"))
        if key not in dict(_RUNTIME_SECTIONS) or report["diagnostics"].get(key) is not None)
    return f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ShipReady v2 · 验收报告</title>
<style>
:root{{color-scheme:light dark}} body{{font:16px/1.6 system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem}}
h1,h2{{line-height:1.2}}a{{color:#328bc7;overflow-wrap:anywhere}} table{{border-collapse:collapse;width:100%}}
th,td{{text-align:left;vertical-align:top;border:1px solid #84909a;padding:.75rem}}small{{display:block}}
pre{{white-space:pre-wrap;overflow-wrap:anywhere;max-width:50rem;font:inherit}}.table{{overflow:auto}}
</style>
<h1>ShipReady v2 功能验收报告</h1>
<p><strong>本次报告：{e(report['report_functional_status'])}</strong>　历史保存：{e(report['saved_functional_status'])}</p>
<p>运行 ID：{e(report['run_id'])}<br>项目：{e(report.get('project_id'))}<br>版本：{e(report.get('revision'))}</p>
<p>功能结论来自独立规则与实际证据；本报告重新核对证据文件。源码候选、影响和 AI 建议均不是实测裁决。</p>
<nav><a href="report.json">JSON</a> · <a href="report.pdf">PDF</a> · <a href="FIX_TASKS.md">修复清单</a></nav>
<h2>用例和证据</h2><div class="table"><table><thead><tr><th>用例</th><th>结果</th><th>预期</th><th>实际</th><th>证据</th></tr></thead>
<tbody>{"".join(rows) or '<tr><td colspan="5">暂无记录</td></tr>'}</tbody></table></div>
{appendix}</html>"""


def _render_fix_tasks(report: dict[str, Any]) -> str:
    rows = ["# ShipReady v2 · FIX_TASKS", "",
            f"- 运行：{_markdown(report['run_id'])}",
            f"- 历史功能状态：{_markdown(report['saved_functional_status'])}",
            f"- 报告证据校验后状态：{_markdown(report['report_functional_status'])}", "",
            "只有重新核对过证据的功能失败会列为实测修复项。源码候选和 AI 建议尚待人工核对。", ""]
    evidence = {row["evidence_id"]: row for row in report["evidence_integrity"]}
    failures = [case for case in _qualified_cases(report) if case["status"] == "FAIL" and case["evidence_ids"]]
    if not failures:
        rows.extend(["没有已核验证据关联的 FAIL 用例；这不代表验收通过。", ""])
    for case in failures:
        links = ", ".join(f"[{_markdown(evidence[eid].get('filename', eid))}](evidence/{quote(eid, safe='')})"
                          for eid in case["evidence_ids"])
        rows += [f"## {_markdown(case.get('title') or case['id'])}", f"- 用例：{_markdown(case['id'])}",
                 f"- 已核验证据：{links}", "", "**独立预期**", *_literal(_json(case.get("expected"), 1800)),
                 "", "**实际结果**", *_literal(_json(case.get("actual"), 1800)), "",
                 "修改后使用相同已批准用例的相同规则摘要，生成新运行复测。", ""]
    for section in _appendices(report):
        rows.extend([f"## {_markdown(section['title'])}", "", *_literal(section["text"]), ""])
    return "\n".join(rows)


@router.get("/runs/{run_id}/report.json")
def v2_report_json(run_id: str) -> dict[str, Any]:
    return report_snapshot(run_id)


@router.get("/runs/{run_id}/report.html", response_class=HTMLResponse)
def v2_report_html(run_id: str) -> HTMLResponse:
    return HTMLResponse(_render_html(report_snapshot(run_id)), headers={
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
    })


@router.get("/runs/{run_id}/report.pdf")
def v2_report_pdf(run_id: str) -> Response:
    snapshot = _compat_run(report_snapshot(run_id))
    try:
        contents = report_pdf(snapshot)
    except ModuleNotFoundError as exc:
        if (exc.name or "").split(".", 1)[0] != "reportlab":
            raise
        error(503, "PDF_DEPENDENCY_MISSING", "本机尚未安装 ReportLab，JSON/HTML 仍然可用。")
    return Response(contents, media_type="application/pdf",
                    headers={"Content-Disposition": 'attachment; filename="ShipReady-v2-report.pdf"'})


@router.get("/runs/{run_id}/FIX_TASKS.md")
def v2_report_fix_tasks(run_id: str) -> Response:
    return Response(_render_fix_tasks(report_snapshot(run_id)), media_type="text/markdown",
                    headers={"Content-Disposition": 'attachment; filename="ShipReady-v2-FIX_TASKS.md"'})


@router.get("/runs/{run_id}/compare.md")
def v2_compare_markdown(run_id: str, baseline_run_id: str | None = None, baseline: str | None = None) -> Response:
    """Export the same independently verified v2 comparison as JSON."""
    baseline_id = baseline_run_id or baseline
    if not baseline_id:
        error(422, "BASELINE_REQUIRED", "请选择基准运行。")
    services = _run_services()
    comparison = services.compare_runs(run_id, baseline_id)
    rows = ["# ShipReady v2 · 版本对比", "",
            f"- 基准运行：{_markdown(comparison.get('baseline_run_id', baseline_id))}",
            f"- 当前运行：{_markdown(comparison.get('current_run_id', run_id))}",
            f"- 对比状态：{_markdown(comparison.get('status', 'UNVERIFIED'))}", "",
            "只对比同项目且规则摘要一致、证据完整的实际功能结果；缺失证据和规则变化不可判定修复。", ""]
    for row in _dict_rows(comparison.get("cases"), 128):
        rows += [f"## {_markdown(row.get('title') or row.get('case_id'))}",
                 f"- 比对结果：{_markdown(row.get('classification'))} · {_markdown(row.get('reason'))}",
                 f"- 基准结果：{_markdown(row.get('baseline_status'))} / 当前结果：{_markdown(row.get('current_status'))}"]
        for key, ident, label in (("baseline", baseline_id, "基准"), ("current", run_id, "当前")):
            case = row.get(key)
            if not isinstance(case, dict):
                continue
            ids = case.get("evidence_ids")
            links = []
            for eid in ids[:64] if isinstance(ids, list) else []:
                if not isinstance(eid, str):
                    continue
                try:
                    services.verified_evidence_path(ident, eid)
                except Exception:
                    continue
                links.append(f"[{_markdown(eid)}](../{quote(ident, safe='')}/evidence/{quote(eid,safe='')})")
            if links:
                rows.append(f"- {label}已核验证据：" + ", ".join(links))
        rows.append("")
    return Response("\n".join(rows), media_type="text/markdown",
                    headers={"Content-Disposition": 'attachment; filename="ShipReady-v2-comparison.md"'})
