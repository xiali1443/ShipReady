"""Evidence-led functional acceptance for an explicitly registered offline HTML app.

This orchestration path never invokes a model, arbitrary target, or host command.
The local runner owns fixed browser interactions with the registered HTML.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any

from .orchestrator import VALID_CASE_STATUS, _evidence_files, _limit_text, verdict_for

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z", re.ASCII)
_WINDOWS_RESERVED_IDS = frozenset({"CON", "PRN", "AUX", "NUL", *[f"COM{i}" for i in range(1, 10)], *[f"LPT{i}" for i in range(1, 10)]})
_REVISION = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_FIELDS = frozenset({"id", "title", "type", "test_id", "expected", "action_test_id", "input_test_id", "value"})
_TYPES = frozenset({"visible", "text_contains", "click_then_text", "fill_click_reload_text", "no_overflow"})
_PLAN_NAME = "acceptance-plan.json"
_MAX_HTML_BYTES = 256 * 1024
_MAX_CHECKS = 12
_MAX_OBSERVATION_BYTES = 65_536
_EXECUTION_TIMEOUT_S = 75


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _snapshot(project: dict) -> dict:
    """Take an independent copy and ensure it still matches the registered revision."""
    if not isinstance(project, dict):
        raise ValueError("Invalid project snapshot")
    project_id, html, checks, revision = (
        project.get("id"), project.get("html"), project.get("checks"), project.get("revision")
    )
    if (
        not isinstance(project_id, str)
        or not _ID.fullmatch(project_id)
        or not isinstance(html, str)
        or not html.strip()
        or len(html.encode("utf-8")) > _MAX_HTML_BYTES
        or not isinstance(checks, list)
        or not 1 <= len(checks) <= _MAX_CHECKS
        or not isinstance(revision, str)
        or not _REVISION.fullmatch(revision)
    ):
        raise ValueError("Invalid project snapshot")
    checks = deepcopy(checks)
    seen: set[str] = set()
    for check in checks:
        if not isinstance(check, dict) or set(check) - _FIELDS:
            raise ValueError("Invalid project check")
        case_id, kind, title = check.get("id"), check.get("type"), check.get("title")
        if (
            not isinstance(case_id, str)
            or not _ID.fullmatch(case_id)
            or case_id.casefold() in seen
            or case_id.upper() in _WINDOWS_RESERVED_IDS
            or not isinstance(kind, str)
            or kind not in _TYPES
            or not isinstance(title, str)
            or not 1 <= len(title.strip()) <= 160
            or any(value is not None and not isinstance(value, str) for value in check.values())
        ):
            raise ValueError("Invalid project check")
        seen.add(case_id.casefold())
    if revision != _digest({"html": html, "checks": checks}):
        raise ValueError("Project content does not match its registered revision")
    name = _limit_text(project.get("name"), project_id)[:150]
    return {"id": project_id, "name": name, "html": html, "checks": checks, "revision": revision}


def _requirement_id(project_id: str, case_id: str) -> str:
    # Stable within the same registered project; unrelated projects cannot match
    # merely because their operators reused a short data-testid/check ID.
    return f"LOCAL-{_digest([project_id, case_id])[:32]}"


def _rule_digest(check: dict) -> str:
    # This schema identifies executable check semantics, not display metadata.
    # Bump it if a check type's meaning changes even with the same field values.
    definition = {
        key: value
        for key, value in check.items()
        if key not in {"id", "title"} and value is not None
    }
    return _digest({"schema": 1, "rule": definition})


def _save_plan(
    project: dict, evidence_dir: Path, describe: Callable[[dict], str]
) -> tuple[list[dict], list[dict]]:
    lines = [
        "{",
        '  "schema": "shipready.registered-functional-plan.v1",',
        f'  "project_id": {_canonical(project["id"])},',
        f'  "project_revision": {_canonical(project["revision"])},',
        '  "checks": [',
    ]
    specs = []
    refs = []
    for index, check in enumerate(project["checks"]):
        case_id = check["id"]
        requirement = _requirement_id(project["id"], case_id)
        fingerprint = _rule_digest(check)
        explanation = _limit_text(describe(check), check["type"])[:900]
        expected = f"{explanation}\nRule fingerprint: {fingerprint}"
        specs.append({"id": case_id, "title": check["title"], "expected": expected})
        line = len(lines) + 1
        refs.append({
            "case_id": case_id,
            "requirement_id": requirement,
            "source": _PLAN_NAME,
            "start_line": line,
            "end_line": line,
        })
        row = {"requirement_id": requirement, "check": check, "expected": expected}
        comma = "," if index < len(project["checks"]) - 1 else ""
        line_json = _canonical(row).translate({0x85: r"\u0085", 0x2028: r"\u2028", 0x2029: r"\u2029"})
        lines.append(f"    {line_json}{comma}")
    lines.extend(["  ]", "}"])
    if evidence_dir.is_symlink():
        raise OSError("Artifact directory cannot be a symlink")
    evidence_dir.mkdir(parents=True, exist_ok=True)
    with (evidence_dir / _PLAN_NAME).open("x", encoding="utf-8", newline="\n") as stream:
        stream.write("\n".join(lines) + "\n")
    return specs, refs


def _observation_binds(
    evidence_dir: Path, name: str, project: dict, case_id: str, actual: str
) -> bool:
    try:
        path = evidence_dir / name
        with path.open("rb") as stream:
            data = stream.read(_MAX_OBSERVATION_BYTES + 1)
        if len(data) > _MAX_OBSERVATION_BYTES:
            return False
        record = json.loads(data)
    except (OSError, ValueError, RecursionError):
        return False
    return (
        isinstance(record, dict)
        and record.get("case_id") == case_id
        and record.get("project_id") == project["id"]
        and record.get("fixture_revision") == project["revision"]
        and record.get("project_revision", project["revision"]) == project["revision"]
        and isinstance(record.get("observed"), dict)
        and isinstance(record.get("actual"), str)
        and _limit_text(record["actual"], "") == actual
    )


def _verify(
    project: dict, specs: list[dict], observed: object, evidence_dir: Path, names_for: Callable[[str], tuple[str, str]],
) -> list[dict]:
    observations = {}
    repeated = set()
    allowed = {spec["id"] for spec in specs}
    if isinstance(observed, list):
        for row in observed:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            case_id = row["id"]
            if case_id not in allowed:
                continue
            if case_id in observations:
                repeated.add(case_id)
            observations[case_id] = row
    cases = []
    for spec in specs:
        case_id = spec["id"]
        raw = observations.get(case_id)
        notes = [_PLAN_NAME]
        if case_id in repeated:
            status, actual = "UNVERIFIED", "Runner returned multiple observations for the same check."
        elif raw is None:
            status, actual = "UNVERIFIED", "Runner returned no observation for this registered check."
        else:
            status = raw.get("status")
            reported_actual = raw.get("actual")
            actual = _limit_text(reported_actual, "Runner reported no measured observation.")
            evidence = _evidence_files(evidence_dir, raw.get("evidence"))
            notes = list(dict.fromkeys([*evidence, _PLAN_NAME]))
            if not isinstance(status, str) or status not in VALID_CASE_STATUS:
                status = "UNVERIFIED"
            if status in {"PASS", "FAIL", "PARTIAL"}:
                image_name, observation_name = names_for(case_id)
                if (
                    not isinstance(reported_actual, str)
                    or not reported_actual.strip()
                    or image_name not in evidence
                    or observation_name not in evidence
                    or not _observation_binds(evidence_dir, observation_name, project, case_id, actual)
                ):
                    status = "UNVERIFIED"
                    actual = "Result withheld: the screenshot and observation did not both bind to this check and project revision."
        cases.append({**spec, "status": status, "actual": actual, "evidence": notes})
    return cases


async def run_project_verification(
    project: dict, evidence_dir: Path, emit: Callable[[dict], None],
) -> dict:
    """Accept a trusted registry record and export actual evidence only."""
    def event(kind: str, message: str) -> None:
        emit({"type": kind, "message": message})

    def paused(message: str, **values: Any) -> dict:
        event("blocked", message)
        return {"status": "BLOCKED", "cases": [], "model_mode": "mock", **values}

    event("provider", "Registered offline project: deterministic browser checks only; no external model is called.")
    try:
        snapshot = _snapshot(project)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return paused("Registered project snapshot or revision does not match.")
    revision = snapshot["revision"]
    event("planner", f"Selected {len(snapshot['checks'])} explicitly registered functional checks.")
    try:
        from .project_runner import describe_registered_check, project_evidence_names, run_registered_project

        specs, references = _save_plan(snapshot, evidence_dir, describe_registered_check)
    except Exception:
        return paused("Registered acceptance manifest could not be saved.", fixture_revision=revision)
    event("explorer", "Saved the local acceptance plan with one traceable source row per check.")
    event("executor", "Starting offline browser checks on the registered snapshot.")
    failure = None
    try:
        async with asyncio.timeout(_EXECUTION_TIMEOUT_S):
            observed = await run_registered_project(snapshot, evidence_dir)
    except TimeoutError:
        failure = "Browser execution reached its time limit."
    except Exception:
        failure = "Browser execution stopped before results could be recorded."
    if failure:
        event("executor", failure)
        observed = [{"id": spec["id"], "status": "BLOCKED", "actual": failure} for spec in specs]
    cases = _verify(snapshot, specs, observed, evidence_dir, project_evidence_names)
    status = verdict_for(cases)
    evidence_count = sum(case["status"] in {"PASS", "FAIL", "PARTIAL"} for case in cases)
    event("verifier", f"Verified screenshot and run-bound observation evidence for {evidence_count}/{len(cases)} checks. Functional verdict: {status}.")
    return {
        "status": status,
        "cases": cases,
        "model_mode": "mock",
        "fixture_revision": revision,
        "requirement_refs": references,
        "project_check_digests": [
            {"case_id": check["id"], "sha256": _rule_digest(check)}
            for check in snapshot["checks"]
        ],
    }
