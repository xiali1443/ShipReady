"""v2 source-candidate and impact API. Read-only over pinned snapshot bytes."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from . import v2_projects, v2_cases, v2_runs
from .v2_common import error
from .source_index import build_source_index, digest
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


def get_source_detail(run_id: str, ref_id: str) -> dict:
    run, index, cases, changes, candidates, unknowns, _, parent = _contexts(run_id)
    impact = _impact(run, index, cases, changes, candidates, unknowns, parent)
    allowed = {row["ref_id"]: row for row in impact["changed_refs"] + impact["related_refs"] + candidates}
    if ref_id not in allowed or ref_id not in index.symbols:
        error(404, "SOURCE_REF_NOT_FOUND", "源码引用不属于本次运行的候选或影响范围。")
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
