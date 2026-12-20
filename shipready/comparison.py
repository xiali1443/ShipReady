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
_STATES = {
    ("PASS", "FAIL"): ("REGRESSION", "同一验收标准下，基线通过，当前失败。"),
    ("FAIL", "PASS"): ("FIXED", "同一验收标准下，基线失败，当前通过。"),
    ("FAIL", "FAIL"): ("STILL_FAILING", "两个版本均不满足同一验收标准。"),
    ("PASS", "PASS"): ("UNCHANGED_PASS", "两个版本均满足同一验收标准。"),
}
_REASONS = {
    "RUN_NOT_COMPARABLE": "其中一轮未完成、已阻塞、已取消或未验证，或运行模式记录无效。",
    "CASE_MISSING": "其中一轮没有这条验收用例。",
    "CASE_DUPLICATE": "其中一轮的用例编号重复，无法确定要对比哪条记录。",
    "VERDICT_UNCONFIRMED": "其中一轮的用例没有确定的通过或失败结论。",
    "REQUIREMENT_AMBIGUOUS": "其中一轮含重复、缺失或无效的需求映射。",
    "REQUIREMENT_CHANGED": "用例绑定了不同的需求编号。",
    "CRITERION_UNKNOWN": "其中一轮没有保留有效的预期验收标准。",
    "CRITERION_CHANGED": "预期验收标准发生变化。",
    "SCREENSHOT_UNCONFIRMED": "其中一轮缺少被证据清单登记并校验的截图。",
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
        elif not old_expected or not new_expected:
            reason_code = "CRITERION_UNKNOWN"
        elif old_expected != new_expected:
            reason_code = "CRITERION_CHANGED"
        elif not all(any(name.lower().endswith(".png") for name in side) for side in (old_proof, new_proof)):
            reason_code = "SCREENSHOT_UNCONFIRMED"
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
        },
    }
