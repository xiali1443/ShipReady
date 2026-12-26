"""Opt-in v2 advisory tasks. Work and verdicts remain independent.

Local by default. Cloud submissions require a separately confirmed preview. Raw prompts and raw model responses are never stored in the sidecar.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from contextlib import contextmanager
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import sol
from . import local_analysis as la
from .model_gateway import GatewayError, model_call_lock
from .v2_common import connect, data_dir, error, new_id, utc_now

router = APIRouter()
_ACTIVE = ("queued", "running")
_MAX_ACTIVE = 8
# Bump only the affected task identities; old stored advice remains history,
# but never satisfies a new safe analysis request via the cache.
_ADVISORY_SAFETY_REVISION = "D2"
_UNVERIFIED_FACTS = "源码与运行版本未核验：仅记录已核验的程序实测事实，不生成代码级根因或源码假设，未调用模型。"
_UNVERIFIED_PATCH = "源码与运行版本未核验：禁止代码级修改建议和补丁，未调用模型。"
_ALLOWED_FIELDS = [
    "已选需求原文小段（脱敏）", "已确认需求规则、少量独立数值预期输入（排除敏感字段及文本值）和显式测试目标",
    "已证实失败的预期/实际、步骤与证据标识（不含原图和原始响应）",
    "当前快照候选源码最小脱敏片段和已发现的关联路径",
]
_TASKS: dict[tuple[str, str], asyncio.Task] = {}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Authorization(Strict):
    authorized: bool


class RuleInput(Strict):
    rule_id: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_.:-]+$")
    condition: str = Field(default="", max_length=400)
    action: str = Field(min_length=1, max_length=400)
    expected: str = Field(min_length=1, max_length=400)
    passage_ids: list[str] = Field(default_factory=list, max_length=20)


class TargetInput(Strict):
    target_id: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_.:-]+$")
    test_id: str | None = Field(default=None, max_length=120)
    role: str | None = Field(default=None, max_length=40)
    name: str | None = Field(default=None, max_length=240)


class AnalysisRequest(Strict):
    project_id: str = Field(min_length=1, max_length=120)
    revision: str = Field(min_length=1, max_length=120)
    task: Literal["T1", "T2", "T3", "T4", "T5"] = "T3"
    run_id: str | None = Field(default=None, max_length=120)
    case_id: str | None = Field(default=None, max_length=120)
    requirements: str | None = Field(default=None, max_length=12_000)
    rules: list[RuleInput] = Field(default_factory=list, max_length=24)
    targets: list[TargetInput] = Field(default_factory=list, max_length=40)
    related_job_id: str | None = Field(default=None, max_length=120)
    provider: Literal["local", "sol"] = "local"
    cloud_consent: bool = False
    preview_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


@contextmanager
def _db():
    conn = connect()
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS v2_analysis_auth(
            project_id TEXT PRIMARY KEY, authorized INTEGER NOT NULL,
            updated_at TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS v2_analysis_jobs(
            job_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, revision TEXT NOT NULL,
            run_id TEXT, case_id TEXT, task TEXT NOT NULL, status TEXT NOT NULL,
            phase TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT,
            finished_at TEXT, cache_key TEXT NOT NULL, input_digest TEXT NOT NULL,
            model TEXT, calls INTEGER NOT NULL DEFAULT 0, cached INTEGER NOT NULL DEFAULT 0,
            input_bytes INTEGER NOT NULL, input_tokens INTEGER, output_tokens INTEGER,
            queue_ms INTEGER, inference_ms INTEGER, parse_ms INTEGER, duration_ms INTEGER,
            output_json TEXT, limitations_json TEXT NOT NULL)""")
        conn.execute("CREATE INDEX IF NOT EXISTS v2_analysis_cache ON v2_analysis_jobs(cache_key,status)")
        conn.execute("CREATE INDEX IF NOT EXISTS v2_analysis_run ON v2_analysis_jobs(run_id)")
        conn.commit()
        with conn:
            yield conn
    finally:
        conn.close()


def _project(project_id: str, revision: str | None = None) -> dict:
    from .v2_projects import get_revision
    return get_revision(project_id, revision)


def _permitted(req):
    if req.provider == "sol":
        return sol.enabled() and req.cloud_consent and bool(req.preview_digest)
    return _authorized(req.project_id)


def _settings(req):
    return sol.SolSettings.configured() if req.provider == "sol" else la.LocalSettings.configured()


def _authorized(project_id: str) -> bool:
    with _db() as db:
        row = db.execute("SELECT authorized FROM v2_analysis_auth WHERE project_id=?", (project_id,)).fetchone()
        return bool(row and row["authorized"])


def _agent_enabled():
    from .v2_agent_analysis import enabled
    return enabled()


def _auth_payload(project_id: str) -> dict:
    with _db() as db:
        row = db.execute("SELECT * FROM v2_analysis_auth WHERE project_id=?", (project_id,)).fetchone()
    return {"project_id": project_id, "authorized": bool(row and row["authorized"]),
            "allowed_fields": _ALLOWED_FIELDS, "updated_at": row["updated_at"] if row else None,
            "model": la.MODEL, "local_only": True, "sol_enabled": sol.enabled(),
            "sol_agent_enabled": _agent_enabled()}


@router.get("/projects/{project_id}/analysis-authorization")
def authorization(project_id: str):
    _project(project_id)
    return _auth_payload(project_id)


@router.put("/projects/{project_id}/analysis-authorization")
async def set_authorization(project_id: str, payload: Authorization):
    _project(project_id)
    cancelled = []
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""INSERT INTO v2_analysis_auth VALUES(?,?,?)
            ON CONFLICT(project_id) DO UPDATE SET authorized=excluded.authorized,updated_at=excluded.updated_at""",
                   (project_id, int(payload.authorized), utc_now()))
        if not payload.authorized:
            from .v2_agent_analysis import revoke_project
            revoke_project(db, project_id)
            cancelled = [r["job_id"] for r in db.execute(
                "SELECT job_id FROM v2_analysis_jobs WHERE project_id=? AND model IS NOT ? AND status IN ('queued','running')",
                (project_id, sol.MODEL))]
            db.execute("""UPDATE v2_analysis_jobs SET status='cancelled',phase='cancelled',finished_at=?
                         WHERE project_id=? AND model IS NOT ? AND status IN ('queued','running')""", (utc_now(), project_id, sol.MODEL))
    for job in cancelled:
        task = _TASKS.get((str(data_dir()), job))
        if task:
            task.cancel()
    return _auth_payload(project_id)


def _status(row) -> dict:
    item = dict(row)
    output = json.loads(item.pop("output_json") or "{}")
    limitations = json.loads(item.pop("limitations_json"))
    item.pop("cache_key")
    item["cached"] = bool(item["cached"])
    for key in ("facts", "hypotheses", "suggestions", "rules", "conflicts", "drafts", "questions", "impacts"):
        item[key] = output.get(key, [])
    item["source_ref_ids"] = sorted({
        ref for h in item["hypotheses"] for ref in h["source_ref_ids"]
    } | {s["source_ref_id"] for s in item["suggestions"]})
    item["evidence_ids"] = sorted({
        e for row in item["facts"] + item["hypotheses"] + item["suggestions"] for e in row["evidence_ids"]
    })
    item["limitations"] = limitations + [x for x in output.get("limitations", []) if x not in limitations]
    item["expand_regression"] = output.get("expand_regression", False)
    item["advisory_only"] = True
    item["drafts_require_review"] = True
    return item


def get_analysis(job_id: str) -> dict:
    with _db() as db:
        row = db.execute("SELECT * FROM v2_analysis_jobs WHERE job_id=?", (job_id,)).fetchone()
    if row is None:
        error(404, "ANALYSIS_NOT_FOUND", "分析任务不存在。")
    return _status(row)


def list_analysis(run_id: str) -> list[dict]:
    with _db() as db:
        values = db.execute("SELECT * FROM v2_analysis_jobs WHERE run_id=? ORDER BY created_at,job_id", (run_id,))
        return [_status(row) for row in values]


@router.get("/analysis")
def analysis_list(project_id: str, run_id: str | None = None):
    _project(project_id)
    with _db() as db:
        if run_id:
            rows = db.execute("""SELECT * FROM v2_analysis_jobs WHERE project_id=? AND run_id=?
                              ORDER BY created_at DESC LIMIT 100""", (project_id, run_id))
        else:
            rows = db.execute("SELECT * FROM v2_analysis_jobs WHERE project_id=? ORDER BY created_at DESC LIMIT 100",
                              (project_id,))
        return [_status(row) for row in rows]


@router.get("/analysis/{job_id}")
def analysis_detail(job_id: str):
    return get_analysis(job_id)


def _job_update(job_id: str, fields: dict, statuses: tuple[str, ...] = _ACTIVE) -> bool:
    # Field names are trusted internal constants, never derived from requests.
    with _db() as db:
        sql = ",".join(f"{key}=?" for key in fields)
        where = ",".join("?" for _ in statuses)
        cur = db.execute(f"UPDATE v2_analysis_jobs SET {sql} WHERE job_id=? AND status IN ({where})",
                         (*fields.values(), job_id, *statuses))
        return cur.rowcount == 1


@router.post("/analysis/{job_id}/cancel")
async def cancel_analysis(job_id: str):
    job = get_analysis(job_id)
    if job["status"] == "cancelled":
        return job
    if not _job_update(job_id, {"status": "cancelled", "phase": "cancelled", "finished_at": utc_now()}):
        error(409, "ANALYSIS_TERMINAL", "分析任务已经结束。")
    running = _TASKS.get((str(data_dir()), job_id))
    if running:
        running.cancel()
    return get_analysis(job_id)


def recover_interrupted_analysis() -> None:
    from .v2_agent_analysis import recover_interrupted
    recover_interrupted()
    with _db() as db:
        rows = list(db.execute("SELECT job_id,limitations_json FROM v2_analysis_jobs WHERE status IN ('queued','running')"))
        for row in rows:
            limits = json.loads(row["limitations_json"]) + ["服务已重启，未完成分析不会自动重试。"]
            db.execute("""UPDATE v2_analysis_jobs SET status='blocked',phase='blocked',finished_at=?,limitations_json=?
                        WHERE job_id=? AND status IN ('queued','running')""",
                       (utc_now(), la.canonical(limits), row["job_id"]))


async def shutdown_analysis() -> None:
    jobs = [task for (directory, _), task in list(_TASKS.items()) if directory == str(data_dir())]
    for job in jobs:
        job.cancel()
    if jobs:
        await asyncio.gather(*jobs, return_exceptions=True)
    recover_interrupted_analysis()


def _target(row: TargetInput) -> dict:
    if la.redacted(row.target_id, 120) != row.target_id:
        error(422, "SENSITIVE_TARGET", "目标标识需为非敏感合成标识。")
    if row.test_id and not row.role and not row.name:
        selector = {"test_id": la.redacted(row.test_id, 120)}
    elif row.role and row.name and not row.test_id:
        selector = {"role": la.redacted(row.role, 40), "name": la.redacted(row.name, 240)}
    else:
        error(422, "INVALID_TARGET", "目标只能为 test_id 或 role/name。")
    if any("[REDACTED]" in v for v in selector.values()):
        error(422, "SENSITIVE_TARGET", "目标包含敏感字段，请用合成测试标识。")
    return {"target_id": row.target_id, **selector}


def _case_rows(project_id: str, versions: dict[str, int]) -> list[dict]:
    from .v2_cases import get_case
    rows = []
    # Retest suggestions refer to approved definitions pinned by the impact
    # result, not the current/latest edited rule of the same case ID.
    for cid, version in sorted(versions.items())[:20]:
        if type(version) is not int or version < 1:
            continue
        try:
            case = get_case(cid, version)
        except HTTPException:
            continue
        if case.get("project_id") == project_id and case.get("review_state") == "approved":
            rows.append(case)
    return [{"case_id": c["case_id"], "title": la.redacted(c.get("title", ""), 80),
             "case_version": c["case_version"], "rule_digest": c["rule_digest"]} for c in rows]


def _requirement_refs(case: dict) -> list:
    values = []
    for ref in case.get("requirement_refs", [])[:6]:
        if isinstance(ref, str):
            values.append(la.redacted(ref, 120))
        elif isinstance(ref, dict):
            ident = ref.get("id", ref.get("requirement_id"))
            if isinstance(ident, str):
                values.append({"id": la.redacted(ident, 120), "passage_ids": [
                    la.redacted(v, 100) for v in ref.get("passage_ids", [])[:8] if isinstance(v, str)]})
    return values


def _confirmed_rule(case: dict) -> list[dict]:
    oracle = case.get("oracle_source")
    if isinstance(oracle, str):
        return [{"oracle_source": la.redacted(oracle, 140)}]
    if isinstance(oracle, dict):
        # Only provenance text, never raw independent input datasets.
        value = {key: la.redacted(oracle[key], 140) for key in
                 ("kind", "id", "source", "reference", "description", "text") if isinstance(oracle.get(key), str)}
        # A small independently-approved numeric oracle is not a raw service
        # response or log. Keep only bounded numeric inputs, and omit all text
        # values and names suggesting credentials or personal information.
        rows = oracle.get("inputs")
        if oracle.get("kind") == "independent_inputs" and isinstance(rows, list) and 0 < len(rows) <= 8:
            cleaned = []
            for row in rows:
                if not isinstance(row, dict) or not 0 < len(row) <= 8:
                    cleaned = []
                    break
                numeric = {k: v for k, v in row.items()
                           if isinstance(k, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,39}", k)
                           and not re.search(r"(?i)password|secret|token|cookie|credential|phone|email|address|(?:^|_)id(?:_|$)|key", k)
                           and type(v) in (int, float) and abs(v) <= 10**9}
                if not numeric:
                    cleaned = []
                    break
                cleaned.append(numeric)
            if cleaned:
                value["independent_numeric_inputs"] = cleaned
        return [value] if value else []
    return []


def _numeric_witnesses(confirmed_rules: list[dict], observations: list[dict]) -> list[dict]:
    """Exact arithmetic correspondences, grouped by the observed assertion.

    Duplicate rule inputs must not manufacture ambiguity. More than one
    distinct matching expression for the same observation is ambiguous;
    independent assertions cannot make one another ambiguous.
    """
    from decimal import Decimal
    from itertools import combinations
    from math import isfinite
    groups: dict[tuple, list[dict]] = {}
    seen: dict[tuple, set[tuple]] = {}
    for rule in confirmed_rules:
        rows = rule.get("independent_numeric_inputs", [])
        if not rows:
            continue
        fields = sorted(set.intersection(*(set(row) for row in rows)))[:8]
        if not fields:
            continue
        sums = {k: sum((Decimal(str(row[k])) for row in rows), Decimal(0)) for k in fields}
        products = {(i, j): sum((Decimal(str(row[i])) * Decimal(str(row[j])) for row in rows), Decimal(0))
                    for i, j in combinations(fields, 2)}
        for obs in observations:
            actual, expected = obs.get("actual"), obs.get("expected")
            if (type(actual) not in (int, float) or type(expected) not in (int, float)
                    or (type(actual) is float and not isfinite(actual))
                    or (type(expected) is float and not isfinite(expected)) or actual == expected):
                continue
            evidence = list(dict.fromkeys(obs.get("evidence_ids", [])))
            if not evidence:
                continue
            # Include the assertion/step and exact observed values plus its
            # evidence identity. Repeated input rows for this same observation
            # merge, but separate assertions/observations do not.
            group = (obs.get("assertion_id"), obs.get("step_id"), obs.get("kind"),
                     Decimal(str(actual)), Decimal(str(expected)), tuple(sorted(evidence)))
            matches = groups.setdefault(group, [])
            combinations_seen = seen.setdefault(group, set())
            for field, total in sums.items():
                if total != Decimal(str(actual)):
                    continue
                for pair, product in products.items():
                    combination = (field, pair)
                    if field not in pair or product != Decimal(str(expected)) or combination in combinations_seen:
                        continue
                    combinations_seen.add(combination)
                    matches.append({"observed_expression": f"sum({field})", "observed_value": actual,
                        "expected_expression": f"sum({pair[0]} * {pair[1]})", "expected_value": expected,
                        "evidence_ids": evidence, "basis": "approved_numeric_inputs_exact_match_not_root_cause"})
    result = []
    for matches in groups.values():
        if len(matches) > 1:
            for row in matches:
                row["ambiguous"] = True
        result.extend(matches)
    return result[:2]


def _program_facts(data: dict) -> list[dict]:
    """Display measured facts only from the server-verified observation set.

    The model never supplies this text. Keep the unchanged public Fact shape,
    bounded display values, and the exact allowed evidence IDs.
    """
    allowed = {r["id"] for r in data.get("evidence", []) if isinstance(r.get("id"), str)}
    facts = []

    def shown(value) -> str:
        text = la.canonical(la.limited_value(value))
        return text if len(text) <= 95 else text[:87] + "…（节选）"

    for obs in data.get("observations", [])[:8]:
        if obs.get("status") != "FAIL":
            continue
        ids = list(dict.fromkeys(e for e in obs.get("evidence_ids", []) if e in allowed))[:20]
        if not ids:
            continue
        label = la.redacted(str(obs.get("assertion_id") or obs.get("step_id") or obs.get("kind") or "失败断言"), 60)
        text = f"程序核验失败观察（{label}）：预期={shown(obs.get('expected'))}；实际={shown(obs.get('actual'))}"
        # Always recompute the signed difference from the two verified
        # values, even if an older observation has no stored difference.
        # Boolean/text/complex or non-finite values are not measurements of
        # the same numeric quantity; never coerce them into a numeric delta.
        actual, expected = obs.get("actual"), obs.get("expected")
        from math import isfinite
        if (type(actual) in (int, float) and type(expected) in (int, float)
                and (type(actual) is int or isfinite(actual))
                and (type(expected) is int or isfinite(expected))):
            if type(actual) is int and type(expected) is int:
                delta_text = str(actual - expected)
            else:
                # Use the exact decimal spellings of the JSON numbers,
                # not binary float subtraction; expand the Decimal context
                # to retain the full precision across disparate magnitudes.
                from decimal import Decimal, localcontext
                a, e = Decimal(str(actual)), Decimal(str(expected))
                with localcontext() as ctx:
                    ctx.prec = (max(len(a.as_tuple().digits), len(e.as_tuple().digits))
                                + abs(a.as_tuple().exponent - e.as_tuple().exponent) + 2)
                    delta = a - e
                delta_text = str(delta) if delta else "0"
            if len(delta_text) > 95:
                delta_text = delta_text[:87] + "…（节选）"
            unit = {"money_cents": "分", "row_count": "条"}.get(obs.get("kind"), "与原值同单位")
            text += f"；差额（实际-预期）={delta_text}（{unit}）"
        facts.append({"text": text, "evidence_ids": ids})
    return facts


def _get_failure(req: AnalysisRequest, omissions: list[str]) -> tuple[dict, str, list[dict], list[dict]]:
    from .v2_runs import get_run, verified_evidence_path
    if not req.run_id:
        error(422, "RUN_REQUIRED", "该分析必须指定运行。")
    run = get_run(req.run_id)
    if run.get("project_id") != req.project_id or run.get("revision") != req.revision:
        error(404, "RUN_NOT_IN_REVISION", "运行不属于所选项目快照。")
    if run.get("functional_status") not in {"FAIL", "PARTIAL"}:
        error(422, "NO_CONFIRMED_FAILURE", "仅已证实的功能失败可进行缺陷诊断。")
    failed = [x for x in run.get("observations", []) if x.get("status") == "FAIL"]
    case_ids = list(dict.fromkeys(x["case_id"] for x in failed if x.get("case_id")))
    if not case_ids:
        error(422, "NO_CONFIRMED_FAILURE", "当前运行没有可引用的失败观察。")
    case_id = req.case_id or case_ids[0]
    if case_id not in case_ids:
        error(422, "CASE_NOT_FAILED", "所选用例没有已证实失败。")
    if not req.case_id and len(case_ids) > 1:
        omissions.append("仅分析首个失败用例；可另选 case_id 分组诊断。")
    evidence_rows = {r["evidence_id"]: r for r in run.get("evidence", []) if isinstance(r, dict) and r.get("evidence_id")}
    evidence = {}
    observations = []
    for obs in failed:
        if obs.get("case_id") != case_id:
            continue
        valid = []
        for eid in obs.get("evidence_ids", []):
            row = evidence_rows.get(eid)
            if not row or row.get("case_id") != case_id or row.get("assertion_id") != obs.get("assertion_id"):
                continue
            try:
                path = verified_evidence_path(req.run_id, eid)
            except (HTTPException, OSError, ValueError):
                continue
            if not path:
                continue
            valid.append(eid)
            evidence[eid] = {"id": eid, "kind": str(row.get("kind", "observation"))[:40]}
        if valid:
            observations.append({
                "step_id": obs.get("step_id"), "assertion_id": obs.get("assertion_id"),
                "kind": obs.get("kind"), "expected": la.limited_value(obs.get("expected")),
                "actual": la.limited_value(obs.get("actual")), "evidence_ids": valid,
                "status": "FAIL", **({"difference": la.limited_value(obs["difference"])} if "difference" in obs else {}),
            })
    if not observations:
        error(422, "EVIDENCE_REQUIRED", "失败快照没有经校验的关联证据，不能生成缺陷诊断。")
    return run, case_id, observations[:8], list(evidence.values())[:24]


def _candidate_rows(req: AnalysisRequest, case_id: str, evidence: list[dict], omissions: list[str]) -> tuple[str, list[dict]]:
    from .v2_source import analyze_run, get_source_detail
    source = analyze_run(req.run_id)
    binding = source.get("source_binding", "unverified")
    refs = []
    evidence_ids = {r["id"] for r in evidence}
    for row in source.get("source_refs", [])[:5]:
        if row.get("revision") != req.revision or (row.get("case_ids") and case_id not in row["case_ids"]):
            continue
        ref = {"ref_id": row["ref_id"], "symbol": la.redacted(row.get("symbol", ""), 80),
               "basis": row.get("basis", "heuristic"), "reason": la.redacted(row.get("reason", ""), 100),
               "evidence_ids": sorted(set(row.get("evidence_ids", [])) & evidence_ids)}
        if binding == "verified":
            try:
                detail = get_source_detail(req.run_id, row["ref_id"])
                snip = la.safe_snippet(row["path"], detail.get("snippet", ""))
                if snip:
                    ref["snippet"] = snip
            except (HTTPException, OSError, ValueError, KeyError):
                pass
            ref.update(path=la.redacted(row["path"], 180), start_line=row["start_line"], end_line=row["end_line"],
                       snippet_hash=row["snippet_hash"])
        refs.append(ref)
    if not refs:
        omissions.append("未找到可提供给模型的候选源码，原因只作待验证假设。")
    if binding != "verified":
        omissions.append("源码与运行目标未核实，禁止行级归因及代码替换。")
    return binding, refs


def _build(req: AnalysisRequest) -> tuple[dict, str | None, list[str], dict]:
    if req.task in ("T1", "T2") and req.run_id is not None:
        error(422, "RUN_NOT_APPLICABLE", "需求提取或草拟用例不能绑定其他运行。")
    if req.related_job_id is not None and req.task != "T4":
        error(422, "RELATED_JOB_NOT_APPLICABLE", "仅修改建议接受前序缺陷诊断。")
    if req.requirements is not None and req.task != "T1":
        error(422, "REQUIREMENTS_NOT_APPLICABLE", "仅需求提取接受需求文本。")
    if (req.rules or req.targets) and req.task != "T2":
        error(422, "RULES_TARGETS_NOT_APPLICABLE", "仅草拟用例接受已确认规则与测试目标。")
    revision = _project(req.project_id, req.revision)
    omissions: list[str] = []
    identity = {"project_id": req.project_id, "revision": req.revision, "task": req.task,
                "snapshot": revision.get("content_digest"), "run_id": req.run_id}
    case_id = req.case_id
    if req.task in ("T1", "T2", "T5") and req.case_id:
        error(422, "CASE_NOT_APPLICABLE", "该任务不接受单个失败用例。")
    if req.task == "T1":
        text = req.requirements or ""
        raw = [x.strip() for x in re.split(r"\n\s*\n", text.replace("\r\n", "\n")) if x.strip()]
        if not raw:
            error(422, "REQUIREMENTS_REQUIRED", "请输入需求文本或 Markdown。")
        passages = []
        for i, passage in enumerate(raw[:24], 1):
            if len(passage) > 400:
                omissions.append(f"段落 P{i} 已限制长度，可拆分原文后补充提取。")
            passages.append({"id": f"P{i}", "text": la.redacted(passage, 400)})
        if len(raw) > 24:
            omissions.append("超出 24 段的需求未发送。")
        payload = {"passages": passages}
    elif req.task == "T2":
        if not req.rules or not req.targets:
            error(422, "RULES_TARGETS_REQUIRED", "先由人工确认独立需求规则，并指定测试目标。")
        if any(la.redacted(r.rule_id, 120) != r.rule_id for r in req.rules):
            error(422, "SENSITIVE_RULE_ID", "规则标识需为非敏感合成标识。")
        rules = [{"rule_id": r.rule_id, "condition": la.redacted(r.condition), "action": la.redacted(r.action),
                  "expected": la.redacted(r.expected),
                  "passage_ids": [la.redacted(p, 100) for p in r.passage_ids]} for r in req.rules]
        targets = [_target(row) for row in req.targets]
        if len({r["rule_id"] for r in rules}) != len(rules) or len({r["target_id"] for r in targets}) != len(targets):
            error(422, "DUPLICATE_INPUT_IDS", "规则或目标标识不唯一。")
        payload = {"rules": rules, "targets": targets,
                   "allowed_actions": [a for a in la.ACTIONS if a not in ("api", "resize")],
                   "allowed_assertions": [a for a in la.ASSERTIONS if a not in ("api_status", "api_field", "csv_rows")],
                   "limit": 4}
    elif req.task in ("T3", "T4"):
        run, case_id, observations, evidence = _get_failure(req, omissions)
        from .v2_cases import get_case
        selected = next((x for x in run.get("observations", []) if x.get("case_id") == case_id), {})
        case = get_case(case_id, selected.get("case_version"))
        if case.get("project_id") != req.project_id:
            error(404, "CASE_NOT_IN_PROJECT", "用例不属于项目。")
        identity["rule_digest"] = case.get("rule_digest")
        identity["case_version"] = case.get("case_version")
        binding, refs = _candidate_rows(req, case_id, evidence, omissions)
        payload = {"case_id": case_id, "source_binding": binding,
                    "requirement_refs": _requirement_refs(case),
                    "observations": observations, "evidence": evidence, "confirmed_rules": _confirmed_rule(case)}
        payload["numeric_witnesses"] = _numeric_witnesses(payload["confirmed_rules"], observations)
        if req.task == "T3":
            payload["candidates"] = refs
        else:
            payload["source_refs"] = refs
            from .v2_source import get_impact
            impact = get_impact(req.run_id)
            related_versions = dict(impact.get("recommended_case_versions", {}))
            related_versions[case_id] = case["case_version"]
            case_rows = _case_rows(req.project_id, related_versions)
            identity["related_rules"] = [(c["case_id"], c["case_version"], c["rule_digest"]) for c in case_rows]
            payload["related_cases"] = [{"case_id": c["case_id"], "title": c["title"]} for c in case_rows]
            payload["diagnosis"] = []
            if req.related_job_id:
                if req.related_job_id.startswith("agentanalysis_"):
                    from .v2_agent_analysis import get_agent_analysis
                    preceding = get_agent_analysis(req.related_job_id)
                else:
                    preceding = get_analysis(req.related_job_id)
                if (preceding["project_id"], preceding["revision"], preceding["run_id"], preceding["case_id"]) != (
                    req.project_id, req.revision, req.run_id, case_id
                ) or preceding["task"] != "T3" or preceding["status"] != "complete":
                    error(409, "DIAGNOSIS_MISMATCH", "前序诊断与本次失败不一致。")
                allowed_e = {x["id"] for x in evidence}
                allowed_s = {x["ref_id"] for x in refs}
                payload["diagnosis"] = [
                    h for h in preceding["hypotheses"]
                    if set(h["evidence_ids"]) <= allowed_e and set(h["source_ref_ids"]) <= allowed_s
                ][:3]
    else:
        if not req.run_id:
            error(422, "RUN_REQUIRED", "影响解释需指定实测运行。")
        from .v2_runs import get_run
        from .v2_source import get_impact
        run = get_run(req.run_id)
        if run.get("project_id") != req.project_id or run.get("revision") != req.revision:
            error(404, "RUN_NOT_IN_REVISION", "运行不属于所选项目快照。")
        impact = get_impact(req.run_id)
        original_versions = impact.get("recommended_case_versions", {})
        original_features = impact.get("affected_features", [])
        original_unknowns = impact.get("unknowns", [])
        case_rows = _case_rows(req.project_id, original_versions)
        # These are server-side policy flags, intentionally NOT model fields.
        # Preserve upstream uncertainty and local pre-budget relation loss.
        relation_truncated = (len(original_versions) > len(case_rows)
                              or len(original_features) > 8 or len(original_unknowns) > 8
                              or any(value is True for key, value in impact.items()
                                     if key == "truncated" or key.endswith("_truncated")))
        identity["t5_safety"] = {"original_expand": bool(impact.get("expand_regression")),
                                  "original_unknowns": bool(original_unknowns),
                                  "relations_truncated": bool(relation_truncated)}
        identity["related_rules"] = [(c["case_id"], c["case_version"], c["rule_digest"]) for c in case_rows]
        valid_cases = {c["case_id"] for c in case_rows}
        paths = {e["edge_id"]: {"path_id": e["edge_id"], "relation": e.get("relation"),
                    "basis": e.get("basis"), "from_symbol": la.redacted(e.get("from_symbol", ""), 80),
                    "to_symbol": la.redacted(e.get("to_symbol", ""), 80)}
                 for e in impact.get("edges", []) if e.get("edge_id") and e.get("basis") in ("runtime_trace", "static")}
        features = []
        for f in original_features[:8]:
            original_paths = f.get("path_ids", [])
            original_case_ids = set(f.get("case_ids", []))
            valid_paths = [p for p in original_paths if p in paths]
            if not valid_paths:
                identity["t5_safety"]["relations_truncated"] = True
                continue
            kept_cases = original_case_ids & valid_cases
            if len(valid_paths) < len(original_paths) or kept_cases != original_case_ids:
                identity["t5_safety"]["relations_truncated"] = True
            features.append({"feature_id": f["feature_id"], "name": la.redacted(f.get("name", ""), 100),
                "path_ids": valid_paths, "case_ids": sorted(kept_cases),
                "relationship": f.get("relationship", ""), "basis": f.get("basis", "")})
        keep = {p for f in features for p in f["path_ids"]}
        payload = {"source_binding": impact.get("source_binding", "unverified"),
                   "features": features, "verified_paths": [p for k, p in paths.items() if k in keep],
                    "cases": [{"case_id": c["case_id"], "title": c["title"]} for c in case_rows], "unknowns": [la.redacted(x, 140) for x in impact.get("unknowns", []) if isinstance(x, str)][:8]}
        if not features:
            omissions.append("没有具备明确关系路径的功能，不能断言关联影响。")
    identity["case_id"] = case_id
    return payload, case_id, list(dict.fromkeys(omissions)), identity


def _budget(task: str, data: dict, omissions: list[str]) -> None:
    # Keep required evidence paired with each retained observation. Reduce
    # lower-ranked optional rows before considering loss of required facts.
    if task in ("T3", "T4"):
        ref_key = "candidates" if task == "T3" else "source_refs"
        while not la.fits(task, data):
            if data.get("diagnosis"):
                data["diagnosis"].pop()
            elif len(data.get("related_cases", [])) > 1:
                data["related_cases"].pop()
            elif len(data.get(ref_key, [])) > 1:
                data[ref_key].pop()
            elif data.get(ref_key) and data[ref_key][0].get("snippet"):
                row = data[ref_key][0]
                snippet = row["snippet"]
                if len(snippet) > 100:
                    row["snippet"] = snippet[:100]
                else:
                    row.pop("snippet")
            elif len(data["observations"]) > 1:
                data["observations"].pop()
                keep = {e for x in data["observations"] for e in x["evidence_ids"]}
                data["evidence"] = [e for e in data["evidence"] if e["id"] in keep]
                for ref in data[ref_key]:
                    ref["evidence_ids"] = [x for x in ref["evidence_ids"] if x in keep]
            elif data.get("confirmed_rules"):
                data["confirmed_rules"].pop()
            elif data.get("requirement_refs"):
                data["requirement_refs"].pop()
            elif data.get(ref_key):
                data[ref_key].pop()
            elif data.get("related_cases"):
                data["related_cases"].pop()
            else:
                break
            omissions.append("上下文预算限制：部分低相关候选、需求或同组观察已省略。")
        # Evidence can be trimmed only with corresponding observations.
        keep = {e for row in data["observations"] for e in row["evidence_ids"]}
        data["evidence"] = [e for e in data["evidence"] if e["id"] in keep]
        allowed = {e["id"] for e in data["evidence"]}
        for row in data["observations"]:
            row["evidence_ids"] = [x for x in row["evidence_ids"] if x in allowed]
        for ref in data[ref_key]:
            ref["evidence_ids"] = [x for x in ref["evidence_ids"] if x in allowed]
        data["numeric_witnesses"] = [row for row in data.get("numeric_witnesses",[])
                                     if set(row["evidence_ids"]) <= allowed]
        if data.get("diagnosis"):
            refs = {r["ref_id"] for r in data[ref_key]}
            data["diagnosis"] = [h for h in data["diagnosis"] if set(h["evidence_ids"]) <= allowed
                                 and set(h["source_ref_ids"]) <= refs]
        if any(not row["evidence_ids"] for row in data["observations"]):
            error(422, "EVIDENCE_BUDGET", "必要证据不足，不发送分析。")
    else:
        while not la.fits(task, data):
            if task == "T1" and len(data["passages"]) > 1:
                data["passages"].pop()
            elif task == "T2" and len(data["targets"]) > 1:
                data["targets"].pop()
            elif task == "T2" and len(data["rules"]) > 1:
                data["rules"].pop()
            elif task == "T5" and data["unknowns"]:
                data["unknowns"].pop()
            elif task == "T5" and len(data["features"]) > 1:
                data["features"].pop()
                keep = {p for f in data["features"] for p in f["path_ids"]}
                data["verified_paths"] = [p for p in data["verified_paths"] if p["path_id"] in keep]
            elif task == "T5" and data["cases"]:
                removed = data["cases"].pop()["case_id"]
                for feature in data["features"]:
                    feature["case_ids"] = [c for c in feature["case_ids"] if c != removed]
            else:
                break
            omissions.append("上下文预算限制：部分输入已省略；可拆分后另行分析。")


def _prepare(req: AnalysisRequest):
    data, case_id, omissions, identity = _build(req)
    policy: dict = {"mode": "model"}
    if req.task in ("T3", "T4", "T5"):
        identity["advisory_safety_revision"] = _ADVISORY_SAFETY_REVISION
    if req.task == "T3":
        policy["facts"] = _program_facts(data)
    if req.task in ("T3", "T4") and data.get("source_binding") != "verified":
        policy["mode"] = "program_facts" if req.task == "T3" else "program_blocked"
        omissions.append(_UNVERIFIED_FACTS if req.task == "T3" else _UNVERIFIED_PATCH)
    if req.task == "T5":
        policy.update(identity["t5_safety"])
        before_budget = la.digest(data)
    # A deterministic, no-model outcome is independent of model budget/config.
    if policy["mode"] == "model":
        _budget(req.task, data, omissions)
    if req.task == "T5" and before_budget != la.digest(data):
        policy["relations_truncated"] = True
    if req.task in ("T3", "T4", "T5"):
        identity["safety_policy"] = policy
    omissions = list(dict.fromkeys(omissions))
    if req.provider == "sol":
        identity["cloud"] = [sol.MODEL, sol.PROTOCOL]
    input_digest = la.digest({"identity": identity, "input": data, "prompt": la.prompt(req.task)})
    settings = None
    if policy["mode"] == "model":
        try:
            settings = _settings(req)
        except GatewayError:
            pass
    fitted = policy["mode"] != "model" or la.fits(req.task, data)
    return data, case_id, omissions, input_digest, settings, fitted, policy


@router.post("/analysis/preview")
def preview(req: AnalysisRequest):
    data, case_id, omissions, input_digest, settings, fitted, policy = _prepare(req)
    allowed = sol.enabled() if req.provider == "sol" else _authorized(req.project_id)
    mode = policy["mode"]
    if mode == "program_blocked":
        status = "blocked"
    elif mode == "program_facts":
        status = "ready" if allowed else "authorization_required"
    else:
        status = ("blocked" if not fitted or settings is None else
                  "ready" if allowed else "authorization_required")
    model_input, aliases = la.compact_payload(req.task, data) if mode == "model" else ({}, {})
    limitations = ([] if fitted else ["必要资料超出分析输入预算。"])
    if mode == "program_facts":
        limitations.append(_UNVERIFIED_FACTS)
    elif mode == "program_blocked":
        limitations.append(_UNVERIFIED_PATCH)
    elif settings is None:
        limitations.append("Sol 未启用或找不到 Codex。" if req.provider == "sol" else "本地模型未启用或配置不符合回环千问要求。")
    return {"project_id": req.project_id, "revision": req.revision, "task": req.task,
            "run_id": req.run_id, "case_id": case_id, "authorized": allowed, "status": status,
            "input": data, "model_input": model_input, "reference_aliases": aliases,
            "input_bytes": la.input_size(req.task, data) if mode == "model" else 0,
            "preview_digest": input_digest, "omissions": omissions, "model": sol.MODEL if req.provider == "sol" else la.MODEL,
            "local_only": req.provider == "local", "limitations": limitations}


def _postvalidate(task: str, data: dict, output: dict, project_id: str, policy: dict | None = None) -> dict:
    policy = policy or {}
    if task == "T1":
        for rule in output["rules"]:
            rule["rule_id"] = new_id("rule")
    elif task == "T2":
        from .v2_cases import validate_draft
        targets = {t["target_id"]: {k: v for k, v in t.items() if k != "target_id"} for t in data["targets"]}
        rules = {r["rule_id"]: r for r in data["rules"]}
        drafts = []
        for draft in output["drafts"]:
            steps = []
            for row in draft["steps"]:
                step = {"action": row["action"]}
                if row["target_id"] is not None:
                    step["target"] = targets[row["target_id"]]
                if row["value"] is not None:
                    step["value"] = row["value"]
                steps.append(step)
            assertions = []
            for row in draft["assertions"]:
                item = {"kind": row["kind"], "expected": row["expected"]}
                if row["target_id"] is not None:
                    item["target"] = targets[row["target_id"]]
                assertions.append(item)
            # Preserve original segment IDs and the independent human-supplied
            # expected rule rather than merely storing a model-generated ID.
            refs = [{"id": rid, "passage_ids": rules[rid].get("passage_ids", [])}
                    for rid in draft["requirement_refs"]]
            rule = rules[draft["oracle_source"]]
            oracle = {"kind": "confirmed_rule", "id": rule["rule_id"], "source": rule["expected"],
                      "passage_ids": rule.get("passage_ids", [])}
            definition = {**draft, "project_id": project_id, "steps": steps, "assertions": assertions,
                          "requirement_refs": refs, "oracle_source": oracle}
            try:
                drafts.append(validate_draft(definition))
            except HTTPException:
                raise GatewayError("AI 草稿未通过正式用例结构校验") from None
        output["drafts"] = drafts
    elif task == "T3":
        # request_local has already strictly validated the original model
        # response and all its references. Its hypotheses stay unchanged,
        # but no freeform model claim is displayed as a measured fact.
        output["facts"] = policy.get("facts", _program_facts(data))
        output["limitations"] = list(dict.fromkeys(output["limitations"] + [
            "程序事实仅来自已核验的失败观察；模型文本事实未采纳，模型假设仍待实际验证。"]))
    elif task == "T5":
        force_expand = bool(policy.get("original_expand") or policy.get("original_unknowns")
                            or policy.get("relations_truncated") or data.get("unknowns"))
        if force_expand:
            # This is a deterministic conservative program decision, not an
            # additional model impact/relation or inferred failure.
            output["expand_regression"] = True
            output["limitations"] = list(dict.fromkeys(output["limitations"] + [
                "程序限制：原影响范围存在未知、扩大回归标记或关联裁剪，必须扩大回归。"]))
    return output


async def _execute(job_id: str, req: AnalysisRequest, data: dict, settings: la.LocalSettings | sol.SolSettings, queued_at: float, policy: dict):
    started = None
    try:
        async with model_call_lock():
            if not _permitted(req):
                _job_update(job_id, {"status": "cancelled", "phase": "cancelled", "finished_at": utc_now()})
                return
            current_settings = _settings(req)
            if current_settings.cache_fields() != settings.cache_fields():
                raise GatewayError("模型配置在排队期间变化，请重新预览。")
            if req.task in {"T3", "T4", "T5"}:
                _, _, _, current_digest, _, fitted, _ = _prepare(req)
                if not fitted or current_digest != get_analysis(job_id)["input_digest"]:
                    raise GatewayError("已保存的证据或分析输入发生变化，请重新预览。")
            started = time.monotonic()
            if not _job_update(job_id, {"status": "running", "phase": "inference",
                                       "started_at": utc_now(), "queue_ms": round((started - queued_at) * 1000),
                                       "calls": 1}, ("queued",)):
                return
            def parsing():
                _job_update(job_id, {"phase": "parsing"}, ("running",))
            request_model = sol.request_sol if req.provider == "sol" else la.request_local
            result = await request_model(settings, req.task, data, on_parsing=parsing)
            output = _postvalidate(req.task, data, result.output, req.project_id, policy)
            if req.task in {"T3", "T4", "T5"}:
                _, _, _, current_digest, _, fitted, _ = _prepare(req)
                if not fitted or current_digest != get_analysis(job_id)["input_digest"]:
                    raise GatewayError("推理期间证据或分析输入发生变化，本次建议不保存。")
            if not _permitted(req):
                _job_update(job_id, {"status": "cancelled", "phase": "cancelled", "finished_at": utc_now()})
                return
            _job_update(job_id, {"status": "complete", "phase": "complete", "finished_at": utc_now(),
                "output_json": la.canonical(output), "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens, "inference_ms": result.inference_ms,
                "parse_ms": result.parse_ms, "duration_ms": round((time.monotonic() - queued_at) * 1000)}, ("running",))
    except asyncio.CancelledError:
        _job_update(job_id, {"status": "cancelled", "phase": "cancelled", "finished_at": utc_now(),
                            "duration_ms": round((time.monotonic() - queued_at) * 1000)})
        raise
    except Exception as exc:
        existing = get_analysis(job_id)
        message = str(exc) if isinstance(exc, GatewayError) else "分析无法完成；功能验收结果保留。"
        _job_update(job_id, {"status": "blocked", "phase": "blocked", "finished_at": utc_now(),
                            "limitations_json": la.canonical(existing["limitations"] + [message]),
                            "duration_ms": round((time.monotonic() - queued_at) * 1000)})


@router.post("/analysis", status_code=202)
async def submit(req: AnalysisRequest):
    _project(req.project_id, req.revision)
    if not _permitted(req):
        error(403, "ANALYSIS_NOT_AUTHORIZED", "未授权分析。云端任务需启用 Sol 并逐次确认预览。")
    data, case_id, omissions, input_digest, settings, fitted, policy = _prepare(req)
    mode = policy["mode"]
    if req.preview_digest and req.preview_digest != input_digest:
        error(409, "PREVIEW_CHANGED", "分析输入在预览后变化，请重新预览。")
    key = la.digest({"input": input_digest, "settings": settings.cache_fields() if settings else None})
    job_id = new_id("analysis")
    created_at = utc_now()
    limitations = list(omissions)
    initial = "queued"
    cached_output = None
    program_output = None
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        auth = db.execute("SELECT authorized FROM v2_analysis_auth WHERE project_id=?", (req.project_id,)).fetchone()
        if req.provider == "local" and (not auth or not auth["authorized"]):
            error(403, "ANALYSIS_NOT_AUTHORIZED", "授权已撤销；未发送模型请求。")
        if mode == "program_facts":
            initial = "complete"
            program_output = la.canonical({"facts": policy["facts"], "hypotheses": [],
                                           "limitations": [_UNVERIFIED_FACTS]})
        elif mode == "program_blocked":
            initial = "blocked"
        elif not fitted or settings is None:
            initial = "blocked"
            if not fitted:
                limitations.append("必要资料超出 4096 分析输入预算，未发送模型请求。")
            if settings is None:
                limitations.append("Sol 未启用或找不到 Codex。" if req.provider == "sol" else "本地模型未启用或配置不符合回环千问要求。")
        else:
            cached = db.execute("""SELECT output_json FROM v2_analysis_jobs
                WHERE project_id=? AND revision=? AND cache_key=? AND status='complete'
                ORDER BY created_at DESC LIMIT 1""", (req.project_id, req.revision, key)).fetchone()
            if cached and cached["output_json"]:
                initial = "complete"
                cached_output = cached["output_json"]
            elif db.execute("SELECT count(*) FROM v2_analysis_jobs WHERE status IN ('queued','running')").fetchone()[0] >= _MAX_ACTIVE:
                error(429, "ANALYSIS_QUEUE_FULL", "分析队列已满，稍后再试。")
        db.execute("""INSERT INTO v2_analysis_jobs
            (job_id,project_id,revision,run_id,case_id,task,status,phase,created_at,finished_at,
             cache_key,input_digest,model,cached,input_bytes,output_json,limitations_json)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (job_id, req.project_id, req.revision, req.run_id, case_id, req.task, initial, initial, created_at,
             None if initial == "queued" else created_at, key, input_digest,
             (sol.MODEL if req.provider == "sol" else la.MODEL) if mode == "model" else None,
             int(cached_output is not None), la.input_size(req.task, data) if mode == "model" else 0,
             program_output if program_output is not None else cached_output, la.canonical(limitations)))
    if initial == "queued":
        key_ = (str(data_dir()), job_id)
        task = asyncio.create_task(_execute(job_id, req, data, settings, time.monotonic(), policy))
        _TASKS[key_] = task
        def done(finished):
            _TASKS.pop(key_, None)
            if not finished.cancelled():
                finished.exception()
        task.add_done_callback(done)
    return get_analysis(job_id)


# Additive work-order API, independent of local and Sol CLI providers.
from .v2_agent_analysis import router as agent_router
router.include_router(agent_router)
