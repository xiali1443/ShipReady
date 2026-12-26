"""Strict, local-only advisory model adapter for v2.  It cannot execute actions."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import ipaddress
import json
import math
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from .model_gateway import GatewayError, GatewaySettings, _exhaustive_json

MODEL = "qwen3.5:9b-q4_K_M"
PROMPTS = Path(__file__).with_name("prompts")
ACTIONS = ("open", "fill", "select", "click", "wait", "reload", "resize", "read_table", "download", "api")
ASSERTIONS = ("text", "text_contains", "visible", "row_count", "money_cents", "persisted_text",
              "repeated_submission", "csv_header", "csv_rows", "no_overflow", "api_status", "api_field")
TASKS = ("T1", "T2", "T3", "T4", "T5")
MAX_CONTEXT = 4096
_MAX_RESPONSE_BYTES = 64 * 1024
MAX_OUTPUT = 896

# Text is only passed in from allowlisted fields of an explicitly authorized,
# synthetic local project.  This filter is additional defence, not a general
# personal-information classifier. Never send requests/responses/logs in full.
_SECRET = re.compile(
    r"(?i)(?s:-----BEGIN [^-\r\n]{1,45}PRIVATE KEY-----.*?(?:-----END [^-\r\n]{1,45}PRIVATE KEY-----|$))|"
    r"(?:authorization|api[_ -]?key|access[_ -]?token|refresh[_ -]?token|"
    r"secret|password|passwd|cookie|credential)[\"']?\s*[=:]\s*[^\r\n,;]{1,300}|"
    r"bearer\s+[A-Za-z0-9._~+\-/=]{4,}|"
    r"\b(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{8,}|"
    r"eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,})\b|"
    r"\b[A-Za-z0-9_+.-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b|"
    r"(?<![A-Za-z0-9])1[3-9]\d{9}(?![A-Za-z0-9])|(?<![A-Za-z0-9])\d{17}[\dXx](?![A-Za-z0-9])"
)
_SECRETS_ENV = ("SHIPREADY_API_KEY", "SHIPREADY_MODEL_API_KEY", "OPENAI_API_KEY")
_BLOCK_PATH = re.compile(r"(?i)(?:^|/)(?:\.env(?:\..*)?|\.git|\.ssh|secrets?|credentials?|.*\.(?:pem|key|pfx|p12))(?:$|/)")


def redacted(text: str, max_chars: int = 400) -> str:
    for key in _SECRETS_ENV:
        value = os.environ.get(key, "").strip()
        if value:
            text = text.replace(value, "[REDACTED]")
    text = _SECRET.sub("[REDACTED]", text)
    text = "".join(c if c in "\n\t" or ord(c) >= 32 else " " for c in text)
    return text[:max_chars]


def safe_snippet(path: str, text: str, max_chars: int = 420) -> str | None:
    if _BLOCK_PATH.search(path.replace("\\", "/")) or redacted(text, max(len(text), 1)) != text:
        return None
    if len(text) > max_chars:
        # Trim to a line boundary, so fragments are still literally present.
        end = text.rfind("\n", 0, max_chars)
        text = text[:end] if end > 0 else text[:max_chars]
    return text or None


def limited_value(value):
    if value is None or type(value) in (bool, int):
        return value
    if type(value) is float:
        return value if math.isfinite(value) else "[非有限值]"
    if type(value) is str:
        return redacted(value, 180)
    if type(value) is list and len(value) <= 12 and all(type(v) in (str, int, float, bool, type(None)) for v in value):
        return [limited_value(v) for v in value]
    return "[复杂值已省略]"


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def prompt(task: str) -> str:
    if task not in TASKS:
        raise GatewayError("Unknown local advisory task")
    return (PROMPTS / "local_common.txt").read_text(encoding="utf-8").strip() + "\n" + (
        PROMPTS / f"local_{task.lower()}.txt").read_text(encoding="utf-8").strip()


@dataclass(frozen=True)
class LocalSettings:
    gateway: GatewaySettings
    max_tokens: int

    @classmethod
    def configured(cls) -> "LocalSettings":
        s = GatewaySettings.from_env()
        # Never accept a remote provider even if the old fixture gateway
        # supports one. Literal loopback, explicit port, exact Ollama route.
        try:
            u = urlsplit(s.endpoint)
            ip = ipaddress.ip_address(u.hostname or "")
            valid = (u.scheme == "http" and ip.is_loopback and u.port is not None
                     and 1 <= u.port <= 65535 and u.path == "/v1/chat/completions"
                     and not u.query and not u.fragment and not u.username and not u.password)
        except ValueError:
            valid = False
        if not valid or s.model != MODEL or s.token_field != "max_tokens":
            raise GatewayError("本地分析仅支持已配置的回环 Ollama 与现有千问模型")
        return cls(s, min(s.max_tokens, MAX_OUTPUT))

    def cache_fields(self) -> dict:
        return {"endpoint": self.gateway.endpoint, "model": self.gateway.model,
                "max_tokens": self.max_tokens, "timeout_s": self.gateway.timeout_s,
                "temperature": 0, "context_limit": MAX_CONTEXT, "schema_version": 4}


# Outbound aliases are deterministic per request and per identifier domain.
# Only identifier fields change, not requirements, expected values, snippets,
# or any model-visible free text. Validate against BOTH alias and real inputs.
_OUTPUT_DOMAINS = {
    "evidence_ids": "evidence", "source_ref_ids": "sources", "source_ref_id": "sources",
    "retest_case_ids": "cases", "case_ids": "cases", "feature_id": "features",
    "path_ids": "paths", "target_id": "targets", "requirement_refs": "rules",
    "oracle_source": "rules",
}


def compact_payload(task: str, source: dict) -> tuple[dict, dict[str, dict[str, str]]]:
    data = deepcopy(source)
    reverse: dict[str, dict[str, str]] = {}
    forward: dict[str, dict[str, str]] = {}

    def alias(domain: str, prefix: str, actual: str | None) -> str | None:
        if actual is None:
            return None
        by_id = forward.setdefault(domain, {})
        if actual not in by_id:
            short = prefix + str(len(by_id) + 1)
            by_id[actual] = short
            reverse.setdefault(domain, {})[short] = actual
        return by_id[actual]

    def rows(domain, prefix, name, field):
        for row in data.get(name, []):
            row[field] = alias(domain, prefix, row[field])

    def replace_list(row, key, domain):
        if key in row:
            row[key] = [forward.get(domain, {}).get(v, v) for v in row[key]]

    if task == "T2":
        rows("rules", "R", "rules", "rule_id")
        rows("targets", "T", "targets", "target_id")
    elif task in ("T3", "T4"):
        rows("evidence", "E", "evidence", "id")
        if data.get("case_id"):
            data["case_id"] = alias("cases", "C", data["case_id"])
        key = "candidates" if task == "T3" else "source_refs"
        rows("sources", "S", key, "ref_id")
        rows("cases", "C", "related_cases", "case_id")
        for row in data.get("observations", []) + data.get(key, []) + data.get("diagnosis", []) + data.get("numeric_witnesses", []):
            replace_list(row, "evidence_ids", "evidence")
            replace_list(row, "source_ref_ids", "sources")
    elif task == "T5":
        rows("features", "F", "features", "feature_id")
        rows("paths", "P", "verified_paths", "path_id")
        rows("cases", "C", "cases", "case_id")
        for row in data.get("features", []):
            replace_list(row, "path_ids", "paths")
            replace_list(row, "case_ids", "cases")
    return data, reverse


def restore_references(value, reverse: dict[str, dict[str, str]], field: str | None = None):
    if isinstance(value, str) and field in _OUTPUT_DOMAINS:
        return reverse.get(_OUTPUT_DOMAINS[field], {}).get(value, value)
    if isinstance(value, list):
        return [restore_references(v, reverse, field) for v in value]
    if isinstance(value, dict):
        return {k: restore_references(v, reverse, k) for k, v in value.items()}
    return value


def input_size(task: str, data: dict) -> int:
    compact, _ = compact_payload(task, data)
    return len(prompt(task).encode("utf-8")) + len(canonical(compact).encode("utf-8"))


def fits(task: str, data: dict, max_tokens: int = MAX_OUTPUT) -> bool:
    # Byte upper bound is intentionally conservative for tokenizer-independent
    # estimation, reserving output budget and Chat Completions envelope.
    return input_size(task, data) + max_tokens + 128 <= MAX_CONTEXT


Short = Annotated[str, StringConstraints(strict=True, max_length=400)]
NonEmpty = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=400)]
Id = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=160, pattern=r"^[A-Za-z0-9_.:-]+$")]
IdList = Annotated[list[Id], Field(max_length=20)]
StrList = Annotated[list[Short], Field(max_length=20)]
Scalar = str | int | float | bool | None
Value = Scalar | list[Scalar]
Action = Literal["open", "fill", "select", "click", "wait", "reload", "resize", "read_table", "download", "api"]
Assertion = Literal["text", "text_contains", "visible", "row_count", "money_cents", "persisted_text",
                    "repeated_submission", "csv_header", "csv_rows", "no_overflow", "api_status", "api_field"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Rule(Strict):
    passage_ids: IdList
    condition: Short
    action: NonEmpty
    expected: NonEmpty


class Conflict(Strict):
    passage_ids: IdList
    detail: NonEmpty


class Rules(Strict):
    rules: list[Rule] = Field(max_length=12)
    conflicts: list[Conflict] = Field(max_length=12)
    limitations: StrList


class DraftStep(Strict):
    action: Action
    target_id: Id | None
    value: Value


class DraftAssertion(Strict):
    kind: Assertion
    target_id: Id | None
    expected: Value


class Draft(Strict):
    title: NonEmpty
    requirement_refs: IdList
    preconditions: StrList
    steps: list[DraftStep] = Field(min_length=1, max_length=12)
    assertions: list[DraftAssertion] = Field(min_length=1, max_length=12)
    oracle_source: Id


class Drafts(Strict):
    drafts: list[Draft] = Field(max_length=8)
    questions: StrList
    limitations: StrList


class Fact(Strict):
    text: NonEmpty
    evidence_ids: IdList


class Hypothesis(Strict):
    cause: NonEmpty
    evidence_ids: IdList
    source_ref_ids: IdList
    verify: NonEmpty


class Diagnosis(Strict):
    facts: list[Fact] = Field(max_length=8)
    hypotheses: list[Hypothesis] = Field(max_length=3)
    limitations: StrList


class Suggestion(Strict):
    source_ref_id: Id
    evidence_ids: IdList
    change: NonEmpty
    before: Annotated[str, StringConstraints(strict=True, max_length=800)] | None
    after: Annotated[str, StringConstraints(strict=True, max_length=800)] | None
    side_effects: StrList
    retest_case_ids: IdList


class Suggestions(Strict):
    suggestions: list[Suggestion] = Field(max_length=4)
    limitations: StrList


class ImpactEntry(Strict):
    feature_id: Id
    path_ids: IdList
    reason: NonEmpty
    case_ids: IdList
    priority: Literal["HIGH", "MEDIUM", "LOW"]


class Impacts(Strict):
    impacts: list[ImpactEntry] = Field(max_length=12)
    expand_regression: bool
    limitations: StrList


SCHEMAS = {"T1": Rules, "T2": Drafts, "T3": Diagnosis, "T4": Suggestions, "T5": Impacts}


def response_schema(task: str, reverse: dict[str, dict[str, str]], data: dict) -> dict:
    """Grammar constrains keys, types and known alias values; server validation
    still independently checks every reference and exact snippet match."""
    schema = SCHEMAS[task].model_json_schema()
    def visit(node):
        if isinstance(node, dict):
            props = node.get("properties", {})
            for name, field in props.items():
                domain = _OUTPUT_DOMAINS.get(name)
                allowed = list(reverse.get(domain, {})) if domain else []
                if domain is None:
                    continue
                if field.get("type") == "array":
                    if allowed:
                        field["items"] = {"type": "string", "enum": allowed}
                    else:
                        field["maxItems"] = 0
                elif allowed:
                    if "anyOf" in field:
                        field["anyOf"] = [{"type":"string","enum":allowed},{"type":"null"}]
                    else:
                        field["enum"] = allowed
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)
    visit(schema)
    if task == "T2":
        # Constrain action/target/value together; JSON schema format alone
        # cannot enforce a conditional field rule if all actions share a union.
        targets = list(reverse.get("targets", {}))
        def variant(tag_name, tag, target, value_name, value):
            return {"type":"object","additionalProperties":False,
                    "required":[tag_name,"target_id",value_name],
                    "properties":{tag_name:{"type":"string","enum":[tag]},
                                  "target_id":target,value_name:value}}
        select = {"type":"string","enum":targets}
        null = {"type":"null"}
        string = {"type":"string"}
        step_variants = []
        for action in data.get("allowed_actions", []):
            if action in ("open", "reload"):
                step_variants.append(variant("action",action,null,"value",null))
            elif action in ("click", "download", "read_table") and targets:
                step_variants.append(variant("action",action,select,"value",null))
            elif action in ("fill", "select") and targets:
                step_variants.append(variant("action",action,select,"value",string))
            elif action == "wait" and targets:
                step_variants.append(variant("action",action,select,"value",{"anyOf":[string,null]}))
        if step_variants:
            schema["$defs"]["DraftStep"] = {"anyOf":step_variants}
        assertion_variants = []
        kinds_with_target={"text","text_contains","visible","row_count","money_cents","persisted_text","repeated_submission"}
        for kind in data.get("allowed_assertions", []):
            if kind in kinds_with_target and not targets:
                continue
            target = select if kind in kinds_with_target else null
            if kind in ("row_count","money_cents","repeated_submission"):
                expected={"type":"integer"}
            elif kind in ("visible","no_overflow"):
                expected={"type":"boolean"}
            elif kind in ("text","text_contains","persisted_text"):
                expected=string
            elif kind=="csv_header":
                expected={"type":"array","items":string,"minItems":1}
            else:
                continue
            assertion_variants.append(variant("kind",kind,target,"expected",expected))
        if assertion_variants:
            schema["$defs"]["DraftAssertion"] = {"anyOf":assertion_variants}
        schema["properties"]["drafts"]["maxItems"] = min(4, int(data.get("limit", 4)))
    # Keep output concise without removing support or changing server schema.
    props = schema["properties"]
    for name, limit in {"facts":1,"hypotheses":1,"suggestions":1,"impacts":3,"questions":3,"limitations":3}.items():
        if name in props:
            props[name]["maxItems"] = limit
    return schema


def _ids(rows: list[dict], key: str) -> set[str]:
    return {row[key] for row in rows if isinstance(row, dict) and isinstance(row.get(key), str)}


def _refs(values: list[str], allow: set[str], *, mandatory: bool = False) -> None:
    if (mandatory and not values) or len(values) != len(set(values)) or not set(values) <= allow:
        raise GatewayError("模型返回了不存在、跨项目或重复引用")


_REFERENCE_FIELDS = {
    "passage_ids", "requirement_refs", "target_id", "oracle_source",
    "evidence_ids", "source_ref_ids", "source_ref_id", "retest_case_ids",
    "feature_id", "path_ids", "case_ids",
}


def _safe_output(value, field: str | None = None) -> None:
    if isinstance(value, str):
        # ID fields are strictly typed and verified against input allowlists
        # below. Random signed IDs can resemble phone numbers by coincidence.
        if field in _REFERENCE_FIELDS:
            return
        # Limit freeform value fields that are unions, and reject secrets rather
        # than persist them or echo potentially sensitive model output.
        if len(value) > 1000 or redacted(value, max(len(value), 1)) != value:
            raise GatewayError("模型输出包含超限或敏感内容")
    elif isinstance(value, list):
        if len(value) > 30:
            raise GatewayError("模型输出超限")
        for v in value:
            _safe_output(v, field)
    elif isinstance(value, dict):
        for key, v in value.items():
            _safe_output(v, key)


def validate_output(task: str, data: dict, content: str) -> dict:
    try:
        parsed = _exhaustive_json(content)
        result = SCHEMAS[task].model_validate(parsed, strict=True).model_dump()
    except (GatewayError, KeyError, ValidationError, TypeError, ValueError, RecursionError):
        raise GatewayError("模型返回无效 JSON 或不符合严格任务结构") from None
    _safe_output(result)
    if task == "T1":
        allowed = _ids(data.get("passages", []), "id")
        for row in result["rules"]:
            _refs(row["passage_ids"], allowed, mandatory=True)
        for row in result["conflicts"]:
            _refs(row["passage_ids"], allowed, mandatory=True)
            if len(row["passage_ids"]) < 2:
                raise GatewayError("冲突规则缺少双侧原文引用")
    elif task == "T2":
        rules = _ids(data.get("rules", []), "rule_id")
        allowed_actions = set(data.get("allowed_actions", []))
        allowed_assertions = set(data.get("allowed_assertions", []))
        if len(result["drafts"]) > data.get("limit", 0):
            raise GatewayError("用例草稿超出本次允许数量")
        targets = _ids(data.get("targets", []), "target_id")
        for row in result["drafts"]:
            _refs(row["requirement_refs"], rules, mandatory=True)
            if row["oracle_source"] not in row["requirement_refs"]:
                raise GatewayError("用例预期缺少已确认的独立规则")
            # Only named, supplied targets; no invented selector/URL.
            for step in row["steps"] + row["assertions"]:
                if ("action" in step and step["action"] not in allowed_actions) or (
                    "kind" in step and step["kind"] not in allowed_assertions
                ):
                    raise GatewayError("草稿使用了本次未登记动作或断言")
                target = step["target_id"]
                if target is not None and target not in targets:
                    raise GatewayError("用例返回了不存在的目标引用")
                if step.get("action") in ("fill", "select", "click", "wait", "read_table") and target is None:
                    raise GatewayError("动作缺少登记目标")
                if step.get("kind") in ("text", "text_contains", "visible", "row_count", "money_cents", "persisted_text") and target is None:
                    raise GatewayError("断言缺少登记目标")
                if step.get("action") == "open" and step["value"] not in (None, ""):
                    raise GatewayError("草稿不得提供任意运行地址")
                # V2 drafts cannot execute unreviewed API steps; source app
                # provides explicit operations separately, not model values.
                if step.get("action") == "api":
                    raise GatewayError("AI 草稿不允许自主构造接口请求")
    elif task in ("T3", "T4"):
        evidence = _ids(data.get("evidence", []), "id")
        sources = data.get("candidates", []) if task == "T3" else data.get("source_refs", [])
        allowed_sources = _ids(sources, "ref_id")
        if task == "T3":
            for row in result["facts"] + result["hypotheses"]:
                _refs(row["evidence_ids"], evidence, mandatory=True)
            for row in result["hypotheses"]:
                _refs(row["source_ref_ids"], allowed_sources)
        else:
            cases = _ids(data.get("related_cases", []), "case_id")
            by_id = {row["ref_id"]: row for row in sources}
            for row in result["suggestions"]:
                _refs([row["source_ref_id"]], allowed_sources, mandatory=True)
                _refs(row["evidence_ids"], evidence, mandatory=True)
                _refs(row["retest_case_ids"], cases)
                before, after = row["before"], row["after"]
                snippet = by_id[row["source_ref_id"]].get("snippet")
                if before is not None and after is not None and before.strip() == after.strip():
                    raise GatewayError("修改建议 before/after 未产生实际片段变更")
                if (before is None) != (after is None) or (
                    before is not None and (not before or not snippet or snippet.count(before) != 1)
                ):
                    raise GatewayError("修改建议 before 未唯一匹配输入片段")
    elif task == "T5":
        features = {f["feature_id"]: f for f in data.get("features", [])}
        paths = _ids(data.get("verified_paths", []), "path_id")
        cases = _ids(data.get("cases", []), "case_id")
        for row in result["impacts"]:
            _refs([row["feature_id"]], set(features), mandatory=True)
            feature = features[row["feature_id"]]
            _refs(row["path_ids"], set(feature["path_ids"]) & paths, mandatory=True)
            _refs(row["case_ids"], set(feature["case_ids"]) & cases)
    return result


@dataclass(frozen=True)
class Response:
    output: dict
    input_tokens: int | None
    output_tokens: int | None
    inference_ms: int
    parse_ms: int


async def request_local(settings: LocalSettings, task: str, data: dict, *, transport=None, on_parsing=None) -> Response:
    g = settings.gateway
    # Revalidate in case constructed directly, e.g. test/mock, and prevent all
    # local API calls from ever silently using the legacy remote provider path.
    u = urlsplit(g.endpoint)
    try:
        local = (u.scheme == "http" and ipaddress.ip_address(u.hostname or "").is_loopback
                 and u.port is not None and u.path == "/v1/chat/completions"
                 and not u.username and not u.password and not u.query and not u.fragment)
    except ValueError:
        local = False
    if not local or g.model != MODEL or not fits(task, data, settings.max_tokens):
        raise GatewayError("模型配置或输入超出本地分析允许范围")
    compact, reverse = compact_payload(task, data)
    payload = {
        "model": g.model,
        "messages": [{"role": "system", "content": prompt(task)},
                     {"role": "user", "content": canonical(compact)}],
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "shipready_" + task.lower(), "strict": True, "schema": response_schema(task, reverse, compact)}},
        "max_tokens": settings.max_tokens,
        "reasoning_effort": "none", "temperature": 0, "stream": False,
    }
    began = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(g.timeout_s), follow_redirects=False,
                                     trust_env=False, transport=transport,
                                     headers={"Authorization": f"Bearer {g.api_key}",
                                              "Accept": "application/json"}) as client:
            async with asyncio.timeout(g.timeout_s):
                async with client.stream("POST", g.endpoint, json=payload) as response:
                    if response.status_code != 200:
                        raise GatewayError(f"本地模型返回 HTTP {response.status_code}")
                    body = bytearray()
                    async for chunk in response.aiter_bytes(8192):
                        body.extend(chunk)
                        if len(body) > _MAX_RESPONSE_BYTES:
                            raise GatewayError("模型返回超出允许大小")
    except (TimeoutError, httpx.TimeoutException):
        raise GatewayError("本地模型推理超时") from None
    except httpx.HTTPError:
        raise GatewayError("本地模型连接失败") from None
    parsed_start = time.monotonic()
    if on_parsing:
        on_parsing()
    try:
        result = _exhaustive_json(body.decode("utf-8"))
        choice = result["choices"][0]
        message = choice["message"]
        content = message["content"]
        if (not isinstance(content, str) or len(content) > 12_000
            or message.get("tool_calls") or message.get("function_call") or message.get("refusal")
            or choice.get("finish_reason") != "stop"):
            raise GatewayError("模型未返回完整 JSON")
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        raise GatewayError("模型响应不符合 Chat Completions 结构") from None
    aliased = validate_output(task, compact, content)
    restored = restore_references(aliased, reverse)
    output = validate_output(task, data, canonical(restored))
    usage = result.get("usage")
    def count(field):
        n = usage.get(field) if isinstance(usage, dict) else None
        return n if type(n) is int and 0 <= n <= 1_000_000 else None
    return Response(output, count("prompt_tokens"), count("completion_tokens"),
                    round((parsed_start - began) * 1000),
                    round((time.monotonic() - parsed_start) * 1000))
