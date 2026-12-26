"""Bounded, server-side model triage. No model output can execute a tool."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import weakref
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx

CASES = frozenset(
    {"dashboard_load", "save_after_reload", "duplicate_guard", "search_filter", "order_total", "export_csv", "mobile_layout"}
)
VERDICTS = frozenset({"PASS", "FAIL", "BLOCKED", "UNVERIFIED", "PARTIAL"})
PRIORITIES = frozenset({"HIGH", "MEDIUM", "LOW"})
CATEGORIES = frozenset({"PERSISTENCE", "EXPORT", "SEARCH", "CALCULATION", "LAYOUT", "WORKFLOW", "OTHER"})
_RETRYABLE = frozenset({408, 429, 500, 502, 503, 504})
_RESPONSE_LIMIT = 64 * 1024
_TRIAGE_PROMPT = Path(__file__).with_name("prompts") / "triage.txt"


class GatewayError(RuntimeError):
    """Only fixed, non-sensitive descriptions may leave the gateway."""


def _int_env(env: Mapping[str, str], key: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(env.get(key, str(default)))
    except ValueError:
        raise GatewayError(f"{key} must be an integer") from None
    if not lo <= value <= hi:
        raise GatewayError(f"{key} must be between {lo} and {hi}")
    return value


def _chat_endpoint(base_url: str, allow_loopback_http: bool) -> str:
    try:
        url = urlsplit(base_url)
        host = url.hostname
        broken_port = url.port == 0
    except ValueError:
        raise GatewayError("Invalid model API base URL") from None
    if (
        not host
        or not url.netloc
        or broken_port
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
        or not re.fullmatch(r"[A-Za-z0-9:/._\[\]-]+", base_url)
        or set(url.path.split("/")) & {".", ".."}
        or not host.isascii()
    ):
        raise GatewayError("Invalid model API base URL")
    try:
        is_literal_loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        is_literal_loopback = False
    if url.scheme != "https" and not (
        url.scheme == "http" and allow_loopback_http and is_literal_loopback
    ):
        raise GatewayError("Model API requires HTTPS or explicit literal loopback HTTP opt-in")
    path = url.path.rstrip("/")
    if path.endswith("/chat/completions"):
        raise GatewayError("Configure the model API base URL, not the chat endpoint")
    return f"{url.scheme}://{url.netloc}{path}/chat/completions"


@dataclass(frozen=True, slots=True)
class GatewaySettings:
    endpoint: str
    api_key: str = field(repr=False)
    model: str
    timeout_s: int = 20
    max_tokens: int = 320
    max_retries: int = 1
    call_budget: int = 2
    token_field: str = "max_tokens"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> GatewaySettings:
        values = os.environ if env is None else env
        if values.get("SHIPREADY_LIVE_ENABLED") != "1":
            raise GatewayError("Live provider is disabled; set SHIPREADY_LIVE_ENABLED=1 locally")
        api_key = values.get("SHIPREADY_API_KEY", "")
        model = values.get("SHIPREADY_MODEL", "").strip()
        base_url = values.get("SHIPREADY_API_BASE_URL", "").strip()
        if (
            not api_key
            or len(api_key) > 4096
            or any(ord(c) < 33 or ord(c) > 126 for c in api_key)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}", model)
            or not base_url
            or len(base_url) > 512
        ):
            raise GatewayError("Live provider needs a valid base URL, API key and model in the environment")
        token_field = values.get("SHIPREADY_MODEL_TOKEN_FIELD", "max_tokens")
        if token_field not in {"max_tokens", "max_completion_tokens"}:
            raise GatewayError("SHIPREADY_MODEL_TOKEN_FIELD is invalid")
        return cls(
            endpoint=_chat_endpoint(base_url, values.get("SHIPREADY_MODEL_ALLOW_LOOPBACK_HTTP") == "1"),
            api_key=api_key,
            model=model,
            timeout_s=_int_env(values, "SHIPREADY_MODEL_TIMEOUT_S", 20, 1, 90),
            max_tokens=_int_env(values, "SHIPREADY_MODEL_MAX_TOKENS", 320, 64, 2048),
            max_retries=_int_env(values, "SHIPREADY_MODEL_MAX_RETRIES", 1, 0, 3),
            call_budget=_int_env(values, "SHIPREADY_MODEL_CALL_BUDGET", 2, 1, 4),
            token_field=token_field,
        )


@dataclass(frozen=True, slots=True)
class TriageIssue:
    case_id: str
    priority: str
    category: str


@dataclass(frozen=True, slots=True)
class TriageResult:
    issues: tuple[TriageIssue, ...]
    calls: int
    input_tokens: int | None
    output_tokens: int | None


def fixture_case_summary(cases: list[dict]) -> list[dict[str, str]]:
    """An outbound allowlist: no title, actual values, file contents, or user paths."""
    verdicts = {
        c["id"]: c["status"]
        for c in cases
        if isinstance(c, dict)
        and isinstance(c.get("id"), str)
        and c["id"] in CASES
        and isinstance(c.get("status"), str)
        and c["status"] in VERDICTS
    }
    return [{"case_id": case, "verdict": verdicts[case]} for case in sorted(verdicts)]


def _exhaustive_json(body: str) -> dict:
    # Duplicate properties are invalid rather than last-key-wins.
    def unique(pairs: list[tuple]) -> dict:
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError
            value[key] = item
        return value

    try:
        parsed = json.loads(body, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise GatewayError("Model returned invalid triage JSON") from None
    if not isinstance(parsed, dict):
        raise GatewayError("Model returned invalid triage JSON")
    return parsed


def _decode(body: bytes, failed: set[str], attempts: int) -> TriageResult:
    try:
        response = _exhaustive_json(body.decode("utf-8"))
        choice = response["choices"][0]
        msg = choice["message"]
        content = msg["content"]
    except (KeyError, ValueError, TypeError, IndexError):
        raise GatewayError("Model did not return a Chat Completions message") from None
    if (
        not isinstance(content, str)
        or len(content) > 4096
        or msg.get("tool_calls")
        or msg.get("function_call")
        or msg.get("refusal")
        or choice.get("finish_reason") in ("length", "content_filter")
    ):
        raise GatewayError("Model did not return complete, usable triage JSON")
    data = _exhaustive_json(content)
    if set(data) != {"issues"} or not isinstance(data["issues"], list) or len(data["issues"]) > len(failed):
        raise GatewayError("Model triage did not match the expected schema")
    issues: list[TriageIssue] = []
    seen: set[str] = set()
    for item in data["issues"]:
        if (
            not isinstance(item, dict)
            or set(item) != {"case_id", "priority", "category"}
            or not all(isinstance(v, str) for v in item.values())
            or item["case_id"] not in failed
            or item["case_id"] in seen
            or item["priority"] not in PRIORITIES
            or item["category"] not in CATEGORIES
        ):
            raise GatewayError("Model triage did not match the expected schema")
        seen.add(item["case_id"])
        issues.append(TriageIssue(item["case_id"], item["priority"], item["category"]))
    usage = response.get("usage")

    def token(key: str) -> int | None:
        v = usage.get(key) if isinstance(usage, dict) else None
        return v if type(v) is int and 0 <= v <= 1_000_000 else None

    return TriageResult(tuple(issues), attempts, token("prompt_tokens"), token("completion_tokens"))


async def _request_triage_unlocked(
    settings: GatewaySettings, cases: list[dict], *, transport: httpx.AsyncBaseTransport | None = None
) -> TriageResult:
    """Call the configured provider with a fixed shape and a per-run attempt budget."""
    summary = fixture_case_summary(cases)
    if not summary:
        raise GatewayError("No known fixture verdicts available for model triage")
    failed = {c["case_id"] for c in summary if c["verdict"] == "FAIL"}
    payload = {
        "model": settings.model,
        "messages": [
            {"role": "system", "content": _TRIAGE_PROMPT.read_text(encoding="utf-8")},
            {"role": "user", "content": json.dumps({"cases": summary}, separators=(",", ":"))},
        ],
        "response_format": {"type": "json_object"},
        settings.token_field: settings.max_tokens,
        "stream": False,
    }
    # Local Ollama Qwen: disable lengthy reasoning for bounded JSON classification.
    # Restrict to the explicitly configured loopback model; other providers are not changed.
    if (settings.endpoint == "http://127.0.0.1:11434/v1/chat/completions"
            and settings.model == "qwen3.5:9b-q4_K_M"):
        payload["reasoning_effort"] = "none"
        payload["temperature"] = 0
    attempts = min(settings.max_retries + 1, settings.call_budget)
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(settings.timeout_s),
        follow_redirects=False,
        trust_env=False,
        transport=transport,
        headers={"Authorization": f"Bearer {settings.api_key}", "Accept": "application/json"},
    ) as client:
        for attempt in range(1, attempts + 1):
            retry = False
            try:
                async with asyncio.timeout(settings.timeout_s):
                    async with client.stream("POST", settings.endpoint, json=payload) as response:
                        code = response.status_code
                        if code == 200:
                            body = bytearray()
                            async for chunk in response.aiter_bytes(8192):
                                body.extend(chunk)
                                if len(body) > _RESPONSE_LIMIT:
                                    raise GatewayError("Model response exceeded the permitted size")
                            return _decode(bytes(body), failed, attempt)
                        retry = code in _RETRYABLE
                        if not retry or attempt == attempts:
                            raise GatewayError(f"Model provider returned HTTP {code}")
            except (TimeoutError, httpx.TimeoutException):
                retry = True
                if attempt == attempts:
                    raise GatewayError("Model provider request timed out") from None
            except httpx.TransportError:
                retry = True
                if attempt == attempts:
                    raise GatewayError("Model provider connection failed") from None
            except httpx.HTTPError:
                raise GatewayError("Model provider request failed") from None
            if retry:
                await asyncio.sleep(0.25 * 2 ** (attempt - 1))
    raise GatewayError("Model call budget exhausted")

# The local analysis worker and old fixture gateway share one provider slot.
# A different event loop (e.g. isolated tests) has a different lock.
_MODEL_LOCKS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def model_call_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _MODEL_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _MODEL_LOCKS[loop] = lock
    return lock


async def request_triage(
    settings: GatewaySettings, cases: list[dict], *, transport: httpx.AsyncBaseTransport | None = None
) -> TriageResult:
    async with model_call_lock():
        return await _request_triage_unlocked(settings, cases, transport=transport)
