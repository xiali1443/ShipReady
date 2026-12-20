"""Pure, auditable comparison of two persisted functional-run snapshots.

The API is responsible for confirming that files still match their stored
manifest before handing a snapshot here. This module never opens a path.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

CATEGORIES = ("REGRESSION", "FIXED", "STILL_FAILING", "UNCHANGED_PASS", "INCOMPARABLE")
_COMPARABLE_RUN_STATUSES = frozenset({"PASS", "FAIL", "PARTIAL"})
_COMPARABLE_CASE_STATUSES = frozenset({"PASS", "FAIL"})
_MODEL_MODES = frozenset({"mock", "live"})
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}\Z", re.ASCII)
_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,126}\Z", re.ASCII)
_DIGEST = re.compile(r"[a-fA-F0-9]{64}\Z", re.ASCII)
_PROJECT = re.compile(r"project:([0-9a-f]{32})\Z", re.ASCII)
_PROJECT_DIGEST = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_STATES = {
    ("PASS", "FAIL"): ("REGRESSION", "同一验收标准下，基线通过，当前失败。"),
    ("FAIL", "PASS"): ("FIXED", "同一验收标准下，基线失败，当前通过。"),
    ("FAIL", "FAIL"): ("STILL_FAILING", "两个版本均不满足同一验收标准。"),
    ("PASS", "PASS"): ("UNCHANGED_PASS", "两个版本均满足同一验收标准。"),
}
_REASONS = {
    "RUN_NOT_COMPARABLE": "其中一轮未完成、已阻塞、已取消或未验证，或运行模式记录无效。",
    "PROJECT_SCOPE_MISMATCH": "两轮运行不属于同一个已登记的离线项目。",
    "PROJECT_REVISION_UNKNOWN": "其中一轮缺少可核实的项目版本记录。",
    "CASE_MISSING": "其中一轮没有这条验收用例。",
    "CASE_DUPLICATE": "其中一轮的用例编号重复，无法确定要对比哪条记录。",
    "VERDICT_UNCONFIRMED": "其中一轮的用例没有确定的通过或失败结论。",
    "REQUIREMENT_AMBIGUOUS": "其中一轮含重复、缺失或无效的需求映射。",
    "REQUIREMENT_CHANGED": "用例绑定了不同的需求编号。",
    "CRITERION_UNKNOWN": "其中一轮没有保留有效的预期验收标准。",
    "CRITERION_CHANGED": "预期验收标准发生变化。",
    "RULE_DEFINITION_UNKNOWN": "其中一轮未记录可核实的用例规则。可用本版本重跑对应的历史项目快照。",
    "RULE_DEFINITION_CHANGED": "用例类型、元素定位、预期值或交互步骤发生变化，不能判定修复或回归。",
    "SCREENSHOT_UNCONFIRMED": "其中一轮缺少被证据清单登记并校验的截图。",
    "PROJECT_PROOF_UNCONFIRMED": "其中一轮缺少本用例已校验的截图、观察记录或验收计划。",
}


def _metadata(run: Mapping[str, Any]) -> Mapping[str, Any]:
    value = run.get("metadata")
    return value if isinstance(value, Mapping) else {}


def _rows(value: object) -> list[dict]:
    if not isinstance(value, list):
        return []
    return [row for row in value if isinstance(row, dict)]


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _cases(run: Mapping[str, Any]) -> tuple[dict[str, dict], set[str]]:
    cases: dict[str, dict] = {}
    duplicate: set[str] = set()
    for row in _rows(run.get("cases")):
        case_id = row.get("id")
        if not _valid_id(case_id):
            continue
        if case_id in cases:
            duplicate.add(case_id)
        else:
            cases[case_id] = row
    return cases, duplicate


def _requirements(run: Mapping[str, Any]) -> tuple[dict[str, str], set[str]]:
    ref_by_case: dict[str, str] = {}
    ambiguous: set[str] = set()
    for row in _rows(_metadata(run).get("requirement_refs")):
        case_id = row.get("case_id")
        if not _valid_id(case_id):
            continue
        requirement = row.get("requirement_id")
        if case_id in ref_by_case or not _valid_id(requirement):
            ambiguous.add(case_id)
            continue
        ref_by_case[case_id] = requirement
    return ref_by_case, ambiguous


def _manifest(run: Mapping[str, Any]) -> set[str]:
    tracked: set[str] = set()
    all_names: set[str] = set()
    duplicate: set[str] = set()
    for row in _rows(_metadata(run).get("evidence_manifest")):
        name = row.get("filename")
        if not isinstance(name, str) or not _FILE.fullmatch(name):
            continue
        if name in all_names:
            duplicate.add(name)
        all_names.add(name)
        size = row.get("bytes")
        digest = row.get("sha256")
        if type(size) is int and size > 0 and isinstance(digest, str) and _DIGEST.fullmatch(digest):
            if not name.lower().endswith(".png") or size >= 67:
                tracked.add(name)
    return tracked - duplicate


def _evidence(case: dict, manifest: set[str]) -> list[str]:
    names = case.get("evidence")
    if not isinstance(names, list):
        return []
    return list(dict.fromkeys(name for name in names if isinstance(name, str) and name in manifest))


def _mode(run: Mapping[str, Any]) -> str | None:
    mode = run.get("model_mode")
    return mode if isinstance(mode, str) and mode in _MODEL_MODES else None


def _ready(run: Mapping[str, Any], mode: str | None) -> bool:
    status = run.get("status")
    reported = _metadata(run).get("reported_model_mode")
    return (
        isinstance(status, str)
        and status in _COMPARABLE_RUN_STATUSES
        and mode is not None
        and (reported is None or reported == mode)
    )


def _criterion(value: object) -> str | None:
    # Do not normalize internal whitespace: it may be part of the assertion.
    return value.replace("\r\n", "\n").replace("\r", "\n").strip() if isinstance(value, str) and value.strip() else None


def _project_version(run: Mapping[str, Any], project_id: str) -> str | None:
    metadata = _metadata(run)
    project = metadata.get("project")
    if not isinstance(project, Mapping) or project.get("id") != project_id:
        return None
    revision = project.get("revision")
    if isinstance(revision, str) and _PROJECT_DIGEST.fullmatch(revision) and revision == metadata.get("fixture_revision"):
        return revision
    return None


def _project_check_digests(run: Mapping[str, Any]) -> dict[str, str]:
    raw = _metadata(run).get("project_check_digests")
    if not isinstance(raw, list) or len(raw) > 12:
        return {}
    chosen: dict[str, str] = {}
    seen: set[str] = set()
    for row in _rows(raw):
        case_id, value = row.get("case_id"), row.get("sha256")
        if not _valid_id(case_id):
            continue
        if case_id in seen:
            chosen.pop(case_id, None)
            continue
        seen.add(case_id)
        if isinstance(value, str) and _PROJECT_DIGEST.fullmatch(value):
            chosen[case_id] = value
    return chosen


def _project_proof(case_id: str, evidence: list[str]) -> bool:
    return {
        f"check-{case_id}.png",
        f"check-{case_id}.observation.json",
        "acceptance-plan.json",
    }.issubset(evidence)


def _valid_verdict(value: object) -> bool:
    return isinstance(value, str) and value in _COMPARABLE_CASE_STATUSES


def _label(value: object) -> str | None:
    return value if isinstance(value, str) and len(value) <= 150 else None


def compare_runs(baseline: dict, current: dict) -> dict[str, Any]:
    """Compare baseline → current. Never infer improvements from absent evidence."""
    previous, previous_duplicates = _cases(baseline)
    latest, latest_duplicates = _cases(current)
    prev_refs, prev_ambiguous = _requirements(baseline)
    cur_refs, cur_ambiguous = _requirements(current)
    prev_manifest, cur_manifest = _manifest(baseline), _manifest(current)
    prev_mode, cur_mode = _mode(baseline), _mode(current)
    run_ready = _ready(baseline, prev_mode) and _ready(current, cur_mode)
    prev_fixture, cur_fixture = _label(baseline.get("fixture")), _label(current.get("fixture"))
    imported = any(fixture is not None and fixture.startswith("project:") for fixture in (prev_fixture, cur_fixture))
    project_scope = _PROJECT.fullmatch(prev_fixture) if imported and prev_fixture and prev_fixture == cur_fixture else None
    prev_revision = _project_version(baseline, project_scope[1]) if project_scope else None
    cur_revision = _project_version(current, project_scope[1]) if project_scope else None
    cross_revision = bool(prev_revision and cur_revision and prev_revision != cur_revision)
    prev_rules = _project_check_digests(baseline) if cross_revision else {}
    cur_rules = _project_check_digests(current) if cross_revision else {}

    counts = dict.fromkeys(CATEGORIES, 0)
    cases = []
    for case_id in dict.fromkeys([*previous, *latest]):
        old = previous.get(case_id, {})
        new = latest.get(case_id, {})
        before, after = _label(old.get("status")), _label(new.get("status"))
        old_expected, new_expected = _criterion(old.get("expected")), _criterion(new.get("expected"))
        old_proof, new_proof = _evidence(old, prev_manifest), _evidence(new, cur_manifest)
        duplicate = case_id in previous_duplicates or case_id in latest_duplicates
        reason_code = None
        if not run_ready:
            reason_code = "RUN_NOT_COMPARABLE"
        elif imported and not project_scope:
            reason_code = "PROJECT_SCOPE_MISMATCH"
        elif imported and not (prev_revision and cur_revision):
            reason_code = "PROJECT_REVISION_UNKNOWN"
        elif duplicate:
            reason_code = "CASE_DUPLICATE"
        elif case_id not in previous or case_id not in latest:
            reason_code = "CASE_MISSING"
        elif not _valid_verdict(before) or not _valid_verdict(after):
            reason_code = "VERDICT_UNCONFIRMED"
        elif (
            case_id in prev_ambiguous or case_id in cur_ambiguous
            or case_id not in prev_refs or case_id not in cur_refs
        ):
            reason_code = "REQUIREMENT_AMBIGUOUS"
        elif prev_refs[case_id] != cur_refs[case_id]:
            reason_code = "REQUIREMENT_CHANGED"
        elif cross_revision and (case_id not in prev_rules or case_id not in cur_rules):
            reason_code = "RULE_DEFINITION_UNKNOWN"
        elif cross_revision and prev_rules[case_id] != cur_rules[case_id]:
            reason_code = "RULE_DEFINITION_CHANGED"
        elif not cross_revision and (not old_expected or not new_expected):
            reason_code = "CRITERION_UNKNOWN"
        elif not cross_revision and old_expected != new_expected:
            reason_code = "CRITERION_CHANGED"
        elif not all(any(name.lower().endswith(".png") for name in side) for side in (old_proof, new_proof)):
            reason_code = "SCREENSHOT_UNCONFIRMED"
        elif cross_revision and not all(_project_proof(case_id, side) for side in (old_proof, new_proof)):
            reason_code = "PROJECT_PROOF_UNCONFIRMED"
        if reason_code:
            category, reason = "INCOMPARABLE", _REASONS[reason_code]
        else:
            category, reason = _STATES[before, after]
        counts[category] += 1
        cases.append({
            "id": case_id,
            "title": _label(new.get("title")) or _label(old.get("title")) or case_id,
            "category": category,
            "baseline_status": before if case_id not in previous_duplicates else None,
            "current_status": after if case_id not in latest_duplicates else None,
            "reason": reason,
            "reason_code": reason_code or "SAME_CRITERION",
            "baseline_evidence": old_proof if case_id not in previous_duplicates else [],
            "current_evidence": new_proof if case_id not in latest_duplicates else [],
            "baseline_requirement_id": prev_refs.get(case_id) if case_id not in prev_ambiguous else None,
            "current_requirement_id": cur_refs.get(case_id) if case_id not in cur_ambiguous else None,
        })

    comparable_count = len(cases) - counts["INCOMPARABLE"]
    return {
        "baseline_id": _label(baseline.get("id")),
        "current_id": _label(current.get("id")),
        "status": "INCOMPARABLE" if comparable_count == 0 else ("PARTIAL" if comparable_count < len(cases) else "COMPARED"),
        "counts": counts,
        "cases": cases,
        "metadata": {
            "baseline_model_mode": prev_mode,
            "current_model_mode": cur_mode,
            "mixed_model_modes": bool(prev_mode and cur_mode and prev_mode != cur_mode),
            "functional_only": True,
            **({
                "baseline_project_revision": prev_revision,
                "current_project_revision": cur_revision,
                "cross_project_revisions": cross_revision,
            } if imported else {}),
        },
    }
