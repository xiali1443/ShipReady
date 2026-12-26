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


def _diagnostics(run: dict[str, Any]) -> dict[str, Any]:
    """Read diagnostics independently from the verdict; never invoke Qwen."""
    result: dict[str, Any] = {
        "source": None, "impact": None, "analysis": [], "limitations": [],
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
            if job.get("run_id") != run_id or (job.get("case_id") and job.get("case_id") not in case_ids):
                continue
            result["analysis"].append(_selected(job, ("job_id", "run_id", "case_id", "status", "facts",
                "hypotheses", "suggestions", "source_ref_ids", "evidence_ids", "limitations",
                "analysis_status", "created_at", "finished_at")))
        if not result["analysis"]:
            result["limitations"].append("未记录此运行的本地 AI 建议（可能尚未请求或未启用）。")
    except Exception:
        result["limitations"].append("独立 AI 结果暂不可用；报告未请求新的模型调用。")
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
                    "源码、影响及本地 AI 建议单独标记。")},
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
    appendix = "".join(f"<h2>{e(title)}</h2><pre>{e(_json(report['diagnostics'][key]))}</pre>"
        for key, title in (("source", "源码定位候选（推断，不是已证明根因）"),
            ("impact", "变更影响与推荐复测（待执行）"), ("analysis", "独立 AI 建议（不作为功能裁判）"),
            ("limitations", "局限与待确认事项")))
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
