"""v2 source-candidate and impact API. Read-only over pinned snapshot bytes."""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict

from fastapi import APIRouter, HTTPException
from . import v2_projects, v2_cases, v2_runs
from .v2_common import error
from .source_index import build_source_index, digest, source_ref
from .runtime_links import build_trace_links
from .impact import actual_changes, rank_candidates, build_impact

router = APIRouter()


def _case_id(case):
    return case.get("case_id") or case.get("id")


def _contexts(run_id: str):
    run = v2_runs.get_run(run_id)
    if run.get("run_id", run.get("id")) != run_id:
        error(404, "RUN_NOT_FOUND", "找不到该次运行。")
    pid, revision = run["project_id"], run["revision"]
    manifest = v2_projects.get_revision(pid, revision)
    root = v2_projects.snapshot_root(pid, revision)
    index = build_source_index(root, manifest)
    cases = []
    case_unknowns = []
    known: set[str] = set()
    # Retest suggestions stay attached to the approved immutable versions planned
    # in this run. Never substitute a later draft/new rule or a different project.
    for row in run.get("planned_cases", []) + run.get("cases", []):
        if not isinstance(row, dict):
            continue
        ident, version = _case_id(row), row.get("case_version")
        if not isinstance(ident, str) or not ident or ident in known:
            continue
        known.add(ident)
        if type(version) is not int or version < 1:
            case_unknowns.append("运行未固定用例版本，需明确选择并审批后复测：" + ident)
            continue
        try:
            case = v2_cases.get_case(ident, version)
            if case.get("project_id") == pid and case.get("case_version") == version:
                cases.append(case)
            else:
                case_unknowns.append("用例版本与运行项目不符，未自动推荐：" + ident)
        except HTTPException:
            case_unknowns.append("运行固定用例版本已不可读取，需人工复核：" + ident)
    try:
        if any(_case_id(c) not in known for c in v2_cases.list_cases(pid)):
            case_unknowns.append("项目中还有本轮未固定版本的用例；如需全量回归，请人工选择并核验批准版本。")
    except HTTPException:
        case_unknowns.append("其他项目用例不可读取，需人工复核回归范围。")
    valid_evidence = set()
    for observation in run.get("observations", []):
        if observation.get("status") != "FAIL":
            continue
        for eid in observation.get("evidence_ids", []):
            if isinstance(eid, str):
                try:
                    v2_runs.verified_evidence_path(run_id, eid)
                    valid_evidence.add(eid)
                except (HTTPException, OSError, ValueError):
                    continue
    parent = manifest.get("parent_revision")
    old_index = difference = None
    unknowns = list(case_unknowns)
    if parent:
        try:
            old = v2_projects.get_revision(pid, parent)
            old_index = build_source_index(v2_projects.snapshot_root(pid, parent), old)
            difference = v2_projects.diff_revisions(pid, parent, revision)
            unknowns.extend(old_index.limitations)
        except (HTTPException, OSError, ValueError):
            unknowns.append("父版本不可用，无法核实实际符号差异。")
    changes, change_unknowns = actual_changes(index, old_index, difference)
    unknowns.extend(change_unknowns)
    candidates = rank_candidates(index, run, cases, changes, valid_evidence)
    limitations = list(index.limitations)
    if index.source_binding != "verified":
        limitations.append("源码与运行版本未核实一致；仅提供静态候选，不做确定归因。")
    if not valid_evidence:
        limitations.append("没有完整可核验的失败断言证据，无法排序源码候选。")
    limitations.append("静态分析仅建议排查位置，不能证明某一行就是缺陷根因。")
    return run, index, cases, changes, candidates, unknowns, limitations, bool(parent)


def analyze_run(run_id: str) -> dict:
    run, index, _cases, _changes, candidates, _unknowns, limitations, _parent = _contexts(run_id)
    return {"run_id": run_id, "project_id": index.project_id, "revision": index.revision,
            "source_binding": index.source_binding, "source_refs": candidates, "candidates": candidates,
            "limitations": list(dict.fromkeys(limitations)), "candidate_only": True,
            "indexed_symbols": len(index.symbols), "coverage_complete": index.coverage_complete}


def _impact(run, index, cases, changes, candidates, unknowns, parent):
    seeds = changes if parent else [index.symbols[c["ref_id"]] for c in candidates if c["ref_id"] in index.symbols][:3]
    return build_impact(index, run, cases, seeds, unknowns,
                        kind="actual_revision_diff" if parent else "predicted_candidate", candidates=candidates)


def get_impact(run_id: str) -> dict:
    run, index, cases, changes, candidates, unknowns, _, parent = _contexts(run_id)
    return _impact(run, index, cases, changes, candidates, unknowns, parent)




def _trace_links_for_context(run, index, cases):
    """Re-read exact trace bytes and bound observation evidence before linking.

    Existing source and regression APIs never depend on this new trace feature.
    Older runs and missing/tampered trace files yield limitations, not invented
    events or failing source reports.
    """
    run_id=run["run_id"]
    missing=[p.get("case_id") for p in run.get("planned_cases",[]) if isinstance(p,dict) and p.get("case_id")]
    empty={"run_id":run_id,"project_id":run["project_id"],"revision":run["revision"],
           "events":[],"evidence_ids":[],"missing_case_ids":missing,"truncated":False}
    try:
        trace=v2_runs.get_trace(run_id)
    except (HTTPException,AttributeError,OSError,ValueError):
        trace=empty
    evidence_rows=defaultdict(list)
    for row in run.get("evidence",[]):
        if isinstance(row,dict) and isinstance(row.get("evidence_id"),str):
            evidence_rows[row["evidence_id"]].append(row)
    def verified_bytes(eid):
        matches=evidence_rows.get(eid,[])
        if len(matches)!=1:return None,None
        item=matches[0]
        try:
            p=v2_runs.verified_evidence_path(run_id,eid)
            raw=p.read_bytes()
            if len(raw)!=item.get("bytes") or hashlib.sha256(raw).hexdigest()!=item.get("sha256"):
                return None,None
            return item,raw
        except (HTTPException,OSError,ValueError,TypeError):
            return None,None
    kept=[];trace_ids=set();good_cases=set();backend_cases=set();valid=set()
    from .runtime_trace import validate_document
    by_evidence=defaultdict(list)
    for event in trace.get("events",[]):
        if isinstance(event,dict) and isinstance(event.get("evidence_id"),str):
            by_evidence[event["evidence_id"]].append(event)
    for eid in trace.get("evidence_ids",[]):
        if not isinstance(eid,str):continue
        item,raw=verified_bytes(eid)
        if item is None or item.get("kind")!="runtime_trace":continue
        try:
            note=json.loads(raw)
            if not validate_document(note,run,item):continue
            exact=[{**e,"evidence_id":eid,"case_version":note["case_version"]} for e in note["events"]]
            if exact!=by_evidence.get(eid,[]):continue
        except (ValueError,TypeError,KeyError,UnicodeError,RecursionError):
            continue
        kept.extend(exact);trace_ids.add(eid);valid.add(eid);good_cases.add(note["case_id"])
        if note.get("backend_trace_enabled") is True:backend_cases.add(note["case_id"])
    kept.sort(key=lambda e:e["seq"])
    wanted={(e["case_id"],e.get("assertion_id")) for e in kept if e.get("assertion_id")}
    # For observed DOM/assertions, verify the original note and all evidence
    # linked by that observation. The runtime trace alone is not a verdict.
    for obs in run.get("observations",[]):
        if (obs.get("case_id"),obs.get("assertion_id")) not in wanted or obs.get("status") not in {"PASS","FAIL","OBSERVED"}:
            continue
        ids=obs.get("evidence_ids",[])
        if not isinstance(ids,list) or not ids or len(ids)!=len(set(ids)):continue
        matched=set()
        for eid in ids:
            item,raw=verified_bytes(eid)
            if item is None or item.get("case_id")!=obs.get("case_id") or item.get("assertion_id")!=obs.get("assertion_id"):continue
            if item.get("kind")=="screenshot":
                matched.add(eid);continue
            if item.get("kind") not in {"observation","api_observation"}:continue
            try:
                note=json.loads(raw)
                if any(note.get(k)!=obs.get(k) for k in ("run_id","revision","case_id","case_version",
                                  "assertion_id","kind","expected","actual","status","step_id","target")):continue
            except (ValueError,TypeError,UnicodeError,AttributeError):
                continue
            matched.add(eid)
        if matched==set(ids):valid.update(matched)
    safe={**trace,"events":kept,"evidence_ids":sorted(trace_ids),
          "missing_case_ids":sorted(set(missing)-good_cases),
          "backend_trace_enabled_case_ids":sorted(backend_cases)}
    # Re-read the immutable registered service authorization as an independent
    # guard for this optional view; a self-reported label can never authorize it.
    backend_authorized=False
    try:
        frozen=v2_projects.get_revision(run["project_id"],run["revision"])
        service=frozen.get("service") or {}
        backend_authorized=(frozen.get("mode")==run.get("mode") and run.get("mode") in {"service","combined"}
            and run.get("backend_trace_service_authorized") is True and service.get("authorized") is True
            and service.get("backend_trace_authorized") is True)
    except (HTTPException,OSError,ValueError,TypeError):
        pass
    return build_trace_links(index,run,cases,safe,verified_evidence_ids=valid,backend_trace_authorized=backend_authorized)


def get_trace_links(run_id: str) -> dict:
    run,index,cases,*_rest=_contexts(run_id)
    return _trace_links_for_context(run,index,cases)


@router.get("/runs/{run_id}/trace-links")
def trace_links_endpoint(run_id: str):
    return get_trace_links(run_id)


def get_source_detail(run_id: str, ref_id: str) -> dict:
    run, index, cases, changes, candidates, unknowns, _, parent = _contexts(run_id)
    impact = _impact(run, index, cases, changes, candidates, unknowns, parent)
    allowed = {row["ref_id"]: row for row in impact["changed_refs"] + impact["related_refs"] + candidates}
    if ref_id not in allowed and ref_id in index.symbols:
        # A new runtime-anchored static candidate can be inspected, but only
        # while its exact run trace and snapshot evidence still validate.
        trace=_trace_links_for_context(run,index,cases)
        matching=[link for link in trace["links"] if link["source_ref_id"]==ref_id]
        if matching:
            allowed[ref_id]=source_ref(index,index.symbols[ref_id],
                reason="存在已核验运行事件对应的静态源码候选；不证明执行覆盖或缺陷根因。",
                evidence_ids=sorted({e for l in matching for e in l["evidence_ids"]}),
                case_ids=sorted({l["case_id"] for l in matching}),basis="static",kind="trace_candidate")
            allowed[ref_id]["trace_link_ids"]=[l["link_id"] for l in matching]
            allowed[ref_id]["trace_event_ids"]=[l["event_id"] for l in matching]
    if ref_id not in allowed or ref_id not in index.symbols:
        error(404, "SOURCE_REF_NOT_FOUND", "源码引用不属于本次运行的候选、影响或已核验追踪关联范围。")
    ref = index.symbols[ref_id]
    snippet = index.snippet(ref)
    if digest(snippet) != ref.snippet_hash or ref.snippet_hash != allowed[ref_id]["snippet_hash"]:
        error(409, "SOURCE_DIGEST_MISMATCH", "源码引用与固定快照摘要不一致。")
    return {**allowed[ref_id], "snippet": snippet,
            "lines": [{"line": ref.start_line+i, "text": line} for i, line in enumerate(snippet.split("\n"))]}


@router.get("/runs/{run_id}/source")
def source_endpoint(run_id: str):
    return analyze_run(run_id)


@router.get("/runs/{run_id}/source/{ref_id}")
def source_detail_endpoint(run_id: str, ref_id: str):
    return get_source_detail(run_id, ref_id)


@router.get("/runs/{run_id}/impact")
def impact_endpoint(run_id: str):
    return get_impact(run_id)
