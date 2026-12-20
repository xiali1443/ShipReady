"""Bounded functional QA on bundled fixtures; the model is advisory only."""
from __future__ import annotations

import asyncio
import re
import struct
from collections.abc import Callable
from pathlib import Path
from typing import TypedDict

from .model_gateway import GatewayError, GatewaySettings, request_triage

FIXTURES = frozenset({"good", "faulty"})
CASE_TITLES = {
    "dashboard_load": "Dashboard loads",
    "save_after_reload": "Saved orders persist after reload",
    "duplicate_guard": "Repeated form submission preserves one record",
    "search_filter": "Search filters results",
    "order_total": "Displayed order total matches source values",
    "export_csv": "CSV export includes the expected rows",
    "mobile_layout": "Mobile layout stays within its viewport",
}
REQUIREMENTS = {
    "dashboard_load": "REQ-100",
    "save_after_reload": "REQ-101",
    "search_filter": "REQ-102",
    "export_csv": "REQ-103",
    "order_total": "REQ-104",
    "mobile_layout": "REQ-105",
    "duplicate_guard": "REQ-106",
}
VALID_CASE_STATUS = frozenset({"PASS", "FAIL", "PARTIAL", "BLOCKED", "UNVERIFIED"})
_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,126}\Z", re.ASCII)
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_RUNNER_LIMIT_S = 75


class _State(TypedDict, total=False):
    fixture: str
    model_mode: str
    plan: list[str]
    requirement_refs: list[dict]
    observed: list[dict]
    cases: list[dict]
    status: str
    model_triage: dict


def _placeholder(case_id: str, status: str, actual: str) -> dict:
    return {
        "id": case_id,
        "title": CASE_TITLES[case_id],
        "status": status,
        "expected": CASE_TITLES[case_id],
        "actual": actual,
        "evidence": [],
    }


def _png_available(directory: Path, name: str) -> bool:
    try:
        file = directory / name
        if not name.lower().endswith(".png") or file.is_symlink() or file.stat().st_size < 67:
            return False
        with file.open("rb") as stream:
            header = stream.read(24)
        if len(header) != 24 or header[:8] != _PNG_SIG or header[12:16] != b"IHDR":
            return False
        width, height = struct.unpack(">II", header[16:24])
        return 0 < width <= 16384 and 0 < height <= 16384
    except (OSError, ValueError):
        return False


def _evidence_files(directory: Path, raw_names: object) -> list[str]:
    if not isinstance(raw_names, list):
        return []
    names = []
    for name in raw_names[:24]:
        if not isinstance(name, str) or not _FILE.fullmatch(name) or name in names:
            continue
        try:
            file = directory / name
            if file.is_symlink() or not file.is_file() or file.stat().st_size <= 0:
                continue
        except OSError:
            continue
        # Browser captures must be PNGs; non-image attachments may complement them.
        if name.lower().endswith(".png") and not _png_available(directory, name):
            continue
        names.append(name)
    return names


def _limit_text(value: object, fallback: str) -> str:
    if not isinstance(value, str) or not value.strip():
        return fallback
    return value.strip()[:1500]


def verify_observations(plan: list[str], observed: list[dict], evidence_dir: Path) -> list[dict]:
    """Verify that every verdict refers to meaningful, run-local recorded evidence."""
    by_id: dict[str, dict] = {}
    duplicates: set[str] = set()
    for row in observed:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or row["id"] not in plan:
            continue
        if row["id"] in by_id:
            duplicates.add(row["id"])
        by_id[row["id"]] = row
    out = []
    for case_id in plan:
        if case_id in duplicates:
            out.append(_placeholder(case_id, "UNVERIFIED", "Runner returned conflicting observations."))
            continue
        row = by_id.get(case_id)
        if row is None:
            out.append(_placeholder(case_id, "UNVERIFIED", "Runner returned no result for this planned case."))
            continue
        outcome = row.get("status")
        actual = _limit_text(row.get("actual"), "Runner supplied no observation.")
        expected = _limit_text(row.get("expected"), CASE_TITLES[case_id])
        evidence = _evidence_files(evidence_dir, row.get("evidence"))
        if not isinstance(outcome, str) or outcome not in VALID_CASE_STATUS:
            outcome = "UNVERIFIED"
        if outcome in {"PASS", "FAIL", "PARTIAL"} and (
            not isinstance(row.get("actual"), str)
            or not row["actual"].strip()
            or not any(name.lower().endswith(".png") for name in evidence)
        ):
            outcome = "UNVERIFIED"
            actual = "Runner claim could not be confirmed without both an observation and a run-local screenshot."
        out.append(
            {
                "id": case_id,
                "title": _limit_text(row.get("title"), CASE_TITLES[case_id]),
                "status": outcome,
                "expected": expected,
                "actual": actual,
                "evidence": evidence,
            }
        )
    return out


def verdict_for(cases: list[dict]) -> str:
    statuses = {x["status"] for x in cases}
    if "FAIL" in statuses:
        return "FAIL"
    if statuses == {"PASS"}:
        return "PASS"
    if "PASS" in statuses or "PARTIAL" in statuses:
        return "PARTIAL"
    if statuses == {"BLOCKED"}:
        return "BLOCKED"
    return "UNVERIFIED"


async def run_verification(
    fixture: str,
    model_mode: str,
    evidence_dir: Path,
    emit: Callable[[dict], None],
) -> dict:
    """Run fixed allowlisted checks, validate evidence, and optionally classify failures."""
    def event(event_type: str, message: str, **fields: object) -> None:
        emit({"type": event_type, "message": message, **fields})

    if fixture not in FIXTURES or model_mode not in {"mock", "live"}:
        event("blocked", "Only bundled fixtures and known model modes are allowed.")
        return {"status": "BLOCKED", "cases": [], "model_mode": model_mode}

    settings = None
    if model_mode == "live":
        try:
            settings = GatewaySettings.from_env()
        except GatewayError as exc:
            event("blocked", f"Live provider not ready: {exc}")
            return {"status": "BLOCKED", "cases": [], "model_mode": "live"}
    else:
        event("provider", "Mock provider selected: local functional checks, zero external model calls.")

    def plan(_: _State) -> dict:
        selection = list(CASE_TITLES)
        event("planner", f"Selected {len(selection)} predefined functional checks for the bundled fixture.")
        return {"plan": selection}

    def explore(state: _State) -> dict:
        from .knowledge import search_requirements

        references = []
        for case_id in state["plan"]:
            requirement = REQUIREMENTS[case_id]
            hits = search_requirements(state["fixture"], requirement, limit=1)
            if hits and hits[0].get("requirement_id") == requirement:
                hit = hits[0]
                references.append(
                    {
                        "case_id": case_id,
                        "requirement_id": requirement,
                        "source": hit["source"],
                        "start_line": hit["start_line"],
                        "end_line": hit["end_line"],
                    }
                )
        event("explorer", f"Retrieved {len(references)} requirement references from the fixture's own corpus.")
        return {"requirement_refs": references}

    async def execute(state: _State) -> dict:
        from .runner import run_fixture

        event("executor", "Starting Playwright on the bundled local fixture.")
        try:
            async with asyncio.timeout(_RUNNER_LIMIT_S):
                evidence_dir.mkdir(parents=True, exist_ok=True)
                observations = await run_fixture(state["fixture"], evidence_dir)
        except TimeoutError:
            event("executor", "Browser execution reached its time limit.")
            return {"observed": [_placeholder(case_id, "BLOCKED", "Browser execution timed out.") for case_id in state["plan"]]}
        except Exception:
            event("executor", "Browser execution stopped without complete results.")
            return {"observed": [_placeholder(case_id, "BLOCKED", "Browser execution could not finish.") for case_id in state["plan"]]}
        if not isinstance(observations, list):
            event("executor", "Runner did not return a usable observation list.")
            return {"observed": []}
        event("executor", f"Browser runner returned {len(observations)} observation records.")
        return {"observed": observations}

    def visual(state: _State) -> dict:
        observation = next(
            (
                row
                for row in state["observed"]
                if isinstance(row, dict) and row.get("id") == "mobile_layout"
            ),
            None,
        )
        if observation is not None and any(
            name.lower().endswith(".png")
            for name in _evidence_files(evidence_dir, observation.get("evidence"))
        ):
            event("visual", "Mobile layout measurement includes a captured viewport screenshot.")
        else:
            event("visual", "No mobile layout screenshot available to review.")
        return {}

    def verify(state: _State) -> dict:
        cases = verify_observations(state["plan"], state["observed"], evidence_dir)
        status = verdict_for(cases)
        supported = sum(row["status"] in {"PASS", "FAIL", "PARTIAL"} for row in cases)
        event("verifier", f"Confirmed evidence for {supported}/{len(cases)} checks. Functional verdict: {status}.")
        return {"cases": cases, "status": status}

    def diagnose(state: _State) -> dict:
        failed_ids = ", ".join(row["id"] for row in state["cases"] if row["status"] == "FAIL")
        event("diagnostician", f"Confirmed failing checks: {failed_ids}. Root causes are not established.")
        return {}

    def _can_advise(state: _State) -> bool:
        return settings is not None and state["status"] in {"PASS", "FAIL", "PARTIAL"}

    async def advise(state: _State) -> dict:
        assert settings is not None
        event("provider", "Requesting advisory model triage; functional verdicts cannot be changed.")
        try:
            triage = await request_triage(settings, state["cases"])
        except GatewayError as exc:
            event("provider", f"Live model stage blocked: {exc}. Browser evidence remains available.")
            return {"status": "BLOCKED", "model_triage": {"status": "BLOCKED", "functional_status": state["status"]}}
        event(
            "provider",
            f"Live model triage returned {len(triage.issues)} advisory labels in {triage.calls} request attempt(s).",
            input_tokens=triage.input_tokens,
            output_tokens=triage.output_tokens,
        )
        for issue in triage.issues:
            event("advisory", f"{issue.case_id}: {issue.priority} · {issue.category} (advisory only)")
        return {
            "model_triage": {
                "status": "COMPLETE",
                "functional_status": state["status"],
                "calls": triage.calls,
                "input_tokens": triage.input_tokens,
                "output_tokens": triage.output_tokens,
                "issues": [
                    {"case_id": x.case_id, "priority": x.priority, "category": x.category} for x in triage.issues
                ],
            }
        }

    initial: _State = {"fixture": fixture, "model_mode": model_mode}
    try:
        from langgraph.graph import END, START, StateGraph
    except ModuleNotFoundError as exc:
        if exc.name != "langgraph":
            raise
        event("engine", "Local finite workflow selected; optional LangGraph is not installed.")
        state = initial.copy()
        state.update(plan(state))
        state.update(explore(state))
        state.update(await execute(state))
        state.update(visual(state))
        state.update(verify(state))
        if state["status"] == "FAIL":
            state.update(diagnose(state))
        if _can_advise(state):
            state.update(await advise(state))
    else:
        from langsmith import tracing_context

        event("engine", "LangGraph finite workflow selected.")
        graph = StateGraph(_State)
        for name, handler in [
            ("plan", plan), ("explore", explore), ("execute", execute), ("visual", visual),
            ("verify", verify), ("diagnose", diagnose), ("advise", advise),
        ]:
            graph.add_node(name, handler)
        graph.add_edge(START, "plan")
        for source, destination in [("plan", "explore"), ("explore", "execute"), ("execute", "visual"), ("visual", "verify")]:
            graph.add_edge(source, destination)

        def next_after_verifier(s: _State) -> str:
            if s["status"] == "FAIL":
                return "diagnose"
            return "advise" if _can_advise(s) else "done"

        graph.add_conditional_edges(
            "verify", next_after_verifier, {"diagnose": "diagnose", "advise": "advise", "done": END}
        )
        graph.add_conditional_edges(
            "diagnose", lambda s: "advise" if _can_advise(s) else "done", {"advise": "advise", "done": END}
        )
        graph.add_edge("advise", END)
        with tracing_context(enabled=False):
            state = await graph.compile().ainvoke(initial, config={"recursion_limit": 12})
    return {
        "status": state["status"],
        "cases": state["cases"],
        "model_mode": model_mode,
        "model_triage": state.get("model_triage"),
        "requirement_refs": state["requirement_refs"],
    }
