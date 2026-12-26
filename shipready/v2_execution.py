"""Bounded deterministic Playwright execution for v2 acceptance cases.

The browser has no unmediated network. Static assets are served directly from
a verified snapshot at a synthetic origin; authorized loopback services are
forwarded by a no-proxy/no-redirect bounded client only after registry checks.
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urljoin, urlsplit, unquote
from typing import Any

from .project_runner import _open_sandboxed_browser, _PERMISSIONS
from .v2_common import new_id
from .runtime_trace import TraceRun
from .backend_trace_ingest import REQUEST_HEADER, RESPONSE_HEADER
from .v2_projects import read_static_asset, snapshot_root, validate_service_url

_ORIGIN = "https://registered.shipready.invalid"
_CSP = ("default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; object-src 'none'; "
        "worker-src 'none'; frame-src 'none'; media-src 'none'; manifest-src 'none'; "
        "form-action 'none'; base-uri 'none'; frame-ancestors 'none'; sandbox allow-scripts allow-same-origin allow-downloads")
_MAX_RESPONSE = 2 * 1024 * 1024
_MAX_DOWNLOAD = 1024 * 1024
_MAX_EVIDENCE = 8 * 1024 * 1024
_MAX_TEXT = 16000
_SECRET_KEY = re.compile(r"(?i)(pass(word|phrase)?|secret|token|authorization|cookie|api[_-]?key|private[_-]?key|email|phone)")
_SECRET_TEXT = re.compile(r"(?i)(bearer\s+[A-Za-z0-9._~+/=-]{8,}|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|(?:password|token|secret|api[_-]?key|authorization|cookie)\s*[:=]\s*[^,;\s]{3,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,})")

class Issue(Exception):
    def __init__(self, message: str, status: str = "UNVERIFIED"):
        super().__init__(message)
        self.status = status

def redact(value: Any, depth: int = 0) -> Any:
    if depth > 12:
        return "[truncated]"
    if isinstance(value, str):
        return _SECRET_TEXT.sub("[redacted]", value[:_MAX_TEXT])
    if isinstance(value, list):
        return [redact(v, depth+1) for v in value[:500]]
    if isinstance(value, dict):
        return {str(k)[:150]: "[redacted]" if _SECRET_KEY.search(str(k)) else redact(v, depth+1)
                for k, v in list(value.items())[:200]}
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return "[unavailable]"

def safe_text(value: Any) -> str:
    if isinstance(value, str):
        return redact(value)
    return json.dumps(redact(value), ensure_ascii=False, separators=(",", ":"), allow_nan=False)

def _record(directory: Path, case_id: str, assertion_id: str, kind: str, content: bytes) -> dict:
    if not content or len(content) > _MAX_EVIDENCE:
        raise Issue("证据为空或超过采集预算。")
    trace_artifact=kind=="runtime_trace"
    evidence_id = new_id("tev" if trace_artifact else "ev")
    filename = evidence_id + (".png" if kind == "screenshot" else ".json")
    if directory.is_symlink() or not directory.is_dir():
        raise Issue("证据目录不可用。", "BLOCKED")
    total, count = 0, 0
    for existing in directory.iterdir():
        if existing.is_file() and not existing.is_symlink() and existing.name.startswith("tev_")==trace_artifact:
            total += existing.stat().st_size
            count += 1
    # Independent optional trace budget: collecting trace must not fill the
    # pre-existing functional screenshot/observation quota.
    if total+len(content) > (5*1024*1024 if trace_artifact else 128*1024*1024) or count >= (32 if trace_artifact else 1000):
        raise Issue("本轮证据存储已达到上限。")
    file = directory / filename
    with file.open("xb") as f:
        f.write(content)
    return {"evidence_id": evidence_id, "filename": filename, "kind": kind,
            "sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content),
            "case_id": case_id, "assertion_id": assertion_id}

def _origin(url: str) -> str:
    p = urlsplit(url)
    return p.scheme + "://" + p.netloc

async def _service_request(revision: dict, url: str, method: str, body: bytes | None,
                           headers: dict[str, str] | None = None, *, trace=None, request_meta=None) -> dict:
    """Do not trust redirects, proxy environment, browser credentials or response headers."""
    import httpx
    url = validate_service_url(revision, url, method)
    if body is not None and len(body) > 32768:
        raise Issue("登记服务的请求体超过预算。", "BLOCKED")
    allowed = {"accept-encoding":"identity"}
    for key, value in (headers or {}).items():
        if key.lower() in {"content-type", "accept"} and len(value) <= 300:
            allowed[key.lower()] = value
    # This value is never read from caller/browser-provided headers. It is
    # a platform random request correlation, not a credential.
    if trace:trace.request_event(request_meta,"upstream_start",summary="Authorized loopback forwarding began.")
    backend_id=trace.begin_backend(request_meta,revision,url) if trace else None
    if backend_id:allowed[REQUEST_HEADER.lower()]=backend_id
    try:
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=5.0) as client:
            async with client.stream(method, url, content=body, headers=allowed) as response:
                # Redirects are deliberately not followed even when same origin.
                if 300 <= response.status_code < 400:
                    if trace:
                        trace.request_event(request_meta,"redirect_blocked",response.status_code,summary="Loopback redirect refused; Location withheld.")
                        if backend_id:trace.backend_missing(request_meta,"redirect_blocked")
                    raise Issue("登记服务返回重定向；本轮不会自动跟随。", "BLOCKED")
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise Issue("登记服务返回未允许的压缩编码。", "UNVERIFIED")
                payload = bytearray()
                async for chunk in response.aiter_raw():
                    if len(payload)+len(chunk) > _MAX_RESPONSE:
                        raise Issue("登记服务响应超过采集预算。", "UNVERIFIED")
                    payload.extend(chunk)
                result={"status_code": response.status_code, "body": bytes(payload),
                        "content_type": response.headers.get("content-type", "application/octet-stream")[:200]}
                if trace:
                    fields=trace.response_fields(result["body"],result["content_type"],request_meta)
                    trace.request_event(request_meta,"upstream_response",response.status_code,
                        summary="Authorized loopback response completely received.",
                        **({"response_fields":fields} if fields else {}))
                    # Never inspect the reserved header without both opt-ins.
                    # httpx retains duplicate header instances via get_list.
                    if backend_id:
                        try:trace.backend_header(request_meta,response.headers.get_list(RESPONSE_HEADER))
                        except Exception:trace.backend_missing(request_meta,"response_unavailable")
                return result
    except asyncio.CancelledError:
        if trace and backend_id:trace.backend_missing(request_meta,"request_interrupted")
        raise
    except Issue:
        if trace and backend_id:trace.backend_missing(request_meta,"response_unavailable")
        raise
    except Exception as exc:
        if trace and backend_id:trace.backend_missing(request_meta,"response_unavailable")
        if trace:trace.request_event(request_meta,"upstream_error",summary="Loopback forwarding failed or timed out; raw error withheld.")
        raise Issue("已登记本地服务不可达或超时（"+type(exc).__name__+"）。", "BLOCKED") from None

def _service_url(revision: dict, path: str | None) -> str:
    service = revision.get("service") or {}
    base = service.get("base_url")
    if not isinstance(base, str):
        raise Issue("无已授权本地服务。", "BLOCKED")
    prefix = service.get("path_prefix", "/")
    if path is None:
        return base.rstrip("/") + (prefix if prefix.startswith("/") else "/"+prefix)
    if path.startswith("/"):
        return base.rstrip("/") + path
    return urljoin(base.rstrip("/") + "/" + prefix.strip("/") + "/", path)

def _static_url(revision: dict, path: str | None) -> str:
    if path is None:
        return _ORIGIN + revision.get("entry_url", "/")
    return _ORIGIN + "/" + path.lstrip("/")

async def _loc(page: Any, target: dict | None, timeout: int = 1200, *, need_visible: bool = True) -> Any:
    if target is None:
        raise Issue("缺少明确的定位目标。")
    locator = (page.get_by_test_id(target["test_id"]) if "test_id" in target
               else page.get_by_role(target["role"], name=target["name"], exact=True))
    if need_visible:
        try:
            await locator.first.wait_for(state="visible", timeout=timeout)
        except Exception:
            pass
    count = await locator.count()
    if count != 1:
        raise Issue(f"定位匹配 {count} 个元素；需要唯一目标。", "FAIL" if count == 0 else "UNVERIFIED")
    if need_visible and not await locator.is_visible():
        raise Issue("唯一目标不可见。", "FAIL")
    return locator

async def _goto(page: Any, url: str, state: dict) -> None:
    try:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=5000)
    except Exception:
        raise Issue("无法打开登记页面。", "BLOCKED") from None
    if not response or not response.ok or state["blocked_navigation"]:
        raise Issue("登记页面未成功返回，或发生未授权跳转。", "BLOCKED")

async def _number_rows(loc: Any) -> int:
    tag = (await loc.evaluate("(el) => el.tagName", timeout=1000)).lower()
    if tag in {"table", "tbody", "thead", "tfoot"}:
        if tag == "table":
            return await loc.locator("tbody tr").count()
        return await loc.locator("tr").count()
    content = (await loc.inner_text(timeout=1000)).strip()
    nums = re.findall(r"(?<!\d)\d+(?!\d)", content)
    if len(nums) != 1:
        raise Issue("行数显示无法解析为唯一整数。", "FAIL")
    return int(nums[0])

def _money_cents(text: str) -> int:
    # Consume exactly one number. Never infer quantity or expected from the
    # page, and never compare floating point currency.
    cleaned = text.replace("\u00a0", " ")
    values = re.findall(r"(?<![\d.,])[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?(?![\d.,])", cleaned)
    if len(values) != 1:
        raise Issue("金额文本无法解析为唯一的两位小数或整数。", "FAIL")
    try:
        value = Decimal(values[0].replace(",", ""))*100
        if value != value.to_integral_value() or abs(value) > 10**12:
            raise InvalidOperation
        return int(value)
    except (InvalidOperation, ValueError):
        raise Issue("金额超出可验证范围。", "UNVERIFIED") from None

async def _text_value(locator: Any) -> str:
    value = await locator.evaluate("(el) => el.innerText.slice(0, 16001)", timeout=1500) or ""
    if len(value) > _MAX_TEXT:
        raise Issue("目标文本超出采集预算。", "UNVERIFIED")
    return value.strip()

async def _step(page: Any, step: dict, revision: dict, state: dict) -> Any:
    action, target, value = step["action"], step.get("target"), step.get("value")
    timeout = step.get("timeout_ms", 2000)
    trace=state.get("runtime_trace")
    if action=="wait_requests":
        if trace is None:raise Issue("运行时追踪不可用，无法核验请求完成条件。","UNVERIFIED")
        path=value["path"]
        if state["service"]:
            try:validate_service_url(revision,_service_url(revision,path),value.get("method") or (revision["service"].get("allowed_methods") or ["GET"])[0])
            except Exception:raise Issue("等待请求路径不在登记授权范围。","UNVERIFIED") from None
        observed=await trace.wait_finished(path,value["count"],value.get("method"),timeout)
        trace.emit("wait_requests",path=path,status="OBSERVED" if observed is not None else "UNVERIFIED",
                   summary="Waited for real completed-request count, not a fixed delay.",
                   expected_count=value["count"],observed_count=observed)
        if observed is None:raise Issue("限定时间内未确认指定请求完成数量。","UNVERIFIED")
        return {"observed":True,"completed_requests":observed}
    if action == "open":
        url = (_service_url(revision, step.get("path")) if state["service"]
               else _static_url(revision, step.get("path")))
        await _goto(page, url, state)
        return {"opened": urlsplit(page.url).path}
    if action == "reload":
        try:
            response = await page.reload(wait_until="domcontentloaded", timeout=5000)
        except Exception:
            raise Issue("登记页面刷新失败。", "BLOCKED") from None
        if not response or not response.ok or state["blocked_navigation"]:
            raise Issue("刷新未返回登记页面。", "BLOCKED")
        return {"reloaded": True}
    if action == "resize":
        await page.set_viewport_size(value)
        return {"viewport": value}
    if action == "api":
        state["api"] = None
        if not state["service"]:
            raise Issue("静态项目不允许发起接口请求。", "BLOCKED")
        url = _service_url(revision, step["path"])
        body = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8") if "value" in step else None
        request_meta=None
        try:
            validate_service_url(revision,url,step["method"])
            if trace:request_meta=trace.new_request(step["method"],url,True,source="api_step")
            response = await _service_request(revision, url, step["method"], body, {"content-type": "application/json"},
                                              trace=trace,request_meta=request_meta)
            if trace:
                fields=trace.response_fields(response["body"],response["content_type"],request_meta)
                trace.request_event(request_meta,"api_response",response["status_code"],
                    summary="Real API-step response received.",**({"response_fields":fields} if fields else {}))
                trace.request_event(request_meta,"api_finished",response["status_code"],summary="Authorized API step completed.")
        except Issue:
            if trace:trace.request_event(request_meta,"api_failed",summary="API step failed or blocked; raw error withheld.")
            raise
        except Exception:
            if trace:
                if not request_meta:request_meta=trace.new_request(step["method"],url,False,source="api_step")
                trace.request_event(request_meta,"api_failed",summary="API step not authorized or failed; no raw data stored.")
            raise Issue("接口请求不符合登记服务授权范围。", "BLOCKED") from None
        parsed = None
        valid = False
        if len(response["body"]) <= 262144:
            try:
                parsed = json.loads(response["body"], parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
                valid = True
            except (ValueError, UnicodeError, RecursionError):
                pass
        # The body itself is never persisted. API field assertions read this
        # ephemeral response, and observations keep only the measured field.
        state["api"] = {"status_code": response["status_code"], "json": parsed, "valid_json": valid,
                        "method": step["method"], "path": urlsplit(url).path,
                        "response_sha256": hashlib.sha256(response["body"]).hexdigest(),
                        "response_bytes": len(response["body"])}
        return {k: v for k, v in state["api"].items() if k != "json"}
    loc = await _loc(page, target, timeout)
    try:
        if action == "observe":
            # Explicit approved unique visible target only. Never interrogate
            # controls, password fields, editable content or sensitive subtree.
            safe=await loc.evaluate("""(el) => !el.closest('input,textarea,select,[contenteditable],[data-sensitive]')""",timeout=timeout)
            if not safe:raise Issue("此目标不允许作为可见状态读取。","UNVERIFIED")
            observed=await _text_value(loc)
            shown=trace.value(observed) if trace else {"value_available":False}
            if trace:
                trace.emit("dom_read",assertion_id="step:"+step["step_id"],observation_ids=["step:"+step["step_id"]],target_type="test_id" if "test_id" in target else "role_name",
                           summary="Approved visible DOM target read; non-allowlisted text withheld.",**shown)
            return {"observed":True,**shown}
        if action == "fill":
            if not await loc.is_editable():
                raise Issue("输入控件不可编辑。", "FAIL")
            await loc.fill(value, timeout=timeout)
            return {"completed": True}
        if action == "select":
            await loc.select_option(value=value, timeout=timeout)
            return {"completed": True}
        if action == "click":
            await loc.click(timeout=timeout)
            if state["blocked_navigation"]:
                raise Issue("点击后试图离开登记范围。", "UNVERIFIED")
            return {"completed": True}
        if action == "wait":
            if value is not None:
                deadline = asyncio.get_running_loop().time()+timeout/1000
                while True:
                    if value in await _text_value(loc):
                        break
                    if asyncio.get_running_loop().time() >= deadline:
                        raise Issue("限定时间内未观察到期待状态。", "FAIL")
                    await asyncio.sleep(.05)
            return {"observed": True}
        if action == "read_table":
            result = await loc.evaluate("""(el) => {
                let rows = el.querySelectorAll('tbody tr');
                if (!rows.length) rows=el.querySelectorAll('tr');
                if (rows.length > 500) return {overflow:true};
                let data=[], size=0;
                for (const row of rows) {
                    const value=(row.innerText || '').slice(0,16001);
                    size+=value.length;if(size>16000)return {overflow:true};
                    data.push(value);
                }
                return {rows:data};
            }""", timeout=timeout)
            if result.get("overflow"):
                raise Issue("表格超过采集预算。", "UNVERIFIED")
            return {"rows": result["rows"]}
        if action == "download":
            state["csv"] = None
            state["csv_meta"] = {}
            async with page.expect_download(timeout=timeout) as info:
                await loc.click(timeout=timeout)
            download = await info.value
            path = await download.path()
            if path.stat().st_size > _MAX_DOWNLOAD:
                raise Issue("下载文件超过验收预算。", "UNVERIFIED")
            raw = path.read_bytes()
            try:
                reader = csv.reader(io.StringIO(raw.decode("utf-8-sig")), strict=True)
                parsed = []
                for row in reader:
                    if len(parsed) >= 501 or len(row) > 100 or any(len(x) > 500 for x in row):
                        raise ValueError
                    parsed.append(row)
            except (ValueError, UnicodeError, csv.Error):
                raise Issue("下载的内容不是受支持的 UTF-8 CSV 或超过预算。", "FAIL") from None
            state["csv"] = parsed
            state["csv_meta"] = {"row_count": max(0, len(parsed)-1), "bytes": len(raw),
                                 "sha256": hashlib.sha256(raw).hexdigest()}
            return state["csv_meta"]
    except Issue:
        raise
    except Exception as exc:
        raise Issue(f"步骤未在限定时间内完成（{type(exc).__name__}）。", "FAIL") from None
    raise Issue("未支持的步骤。", "BLOCKED")

async def _assert(page: Any, a: dict, state: dict) -> tuple[Any, dict]:
    kind, expected, target = a["kind"], a["expected"], a.get("target")
    timeout = a.get("timeout_ms", 1500)
    if kind == "no_overflow":
        viewport = page.viewport_size or {"width": 1280, "height": 860}
        if viewport["width"] > 500:
            await page.set_viewport_size({"width": 390, "height": 844})
        sizes = await page.evaluate("() => ({viewport: document.documentElement.clientWidth, width: document.documentElement.scrollWidth})")
        return sizes["width"] <= sizes["viewport"]+1, sizes
    if kind in {"csv_header", "csv_rows"}:
        if state.get("csv") is None:
            raise Issue("没有实际 CSV 下载证据。")
        data = state["csv"]
        return ((data[0] if data else []) if kind == "csv_header" else data[1:]), state.get("csv_meta", {})
    if kind in {"api_status", "api_field"}:
        api = state.get("api")
        if api is None:
            raise Issue("没有实际接口响应证据。")
        meta = {k: v for k, v in api.items() if k != "json"}
        if kind == "api_status":
            return api["status_code"], meta
        if not api["valid_json"]:
            raise Issue("接口未返回可解析 JSON。", "FAIL")
        value = api["json"]
        try:
            for key in a["field"]:
                if isinstance(value, list) and isinstance(key, str) and key.isdecimal():
                    key = int(key)
                value = value[key]
        except (KeyError, IndexError, TypeError):
            raise Issue("接口 JSON 未包含指定字段。", "FAIL") from None
        if len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")) > 32768:
            raise Issue("接口字段超出采集预算。")
        return value, meta
    if kind == "visible":
        loc = (page.get_by_test_id(target["test_id"]) if "test_id" in target
               else page.get_by_role(target["role"], name=target["name"], exact=True))
        if expected:
            try:
                await loc.first.wait_for(state="visible", timeout=timeout)
            except Exception:
                pass
        count = await loc.count()
        if count > 1:
            raise Issue(f"定位匹配 {count} 个元素；不具有唯一性。")
        return bool(count and await loc.is_visible()), {"matches": count}
    loc = await _loc(page, target, timeout)
    if kind in {"row_count", "repeated_submission"}:
        return await _number_rows(loc), {}
    if kind == "money_cents":
        content = await _text_value(loc)
        return _money_cents(content), {"display_text": content}
    if kind in {"text", "text_contains", "persisted_text"}:
        deadline = asyncio.get_running_loop().time()+timeout/1000
        while True:
            actual = await _text_value(loc)
            if (expected in actual if kind == "text_contains" else expected == actual):
                break
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(.05)
        return actual, {}
    raise Issue("不支持的断言。", "BLOCKED")

def _matches(a: dict, actual: Any) -> bool:
    if a["kind"] == "text_contains":
        return isinstance(actual, str) and a["expected"] in actual
    def equal(x,y):
        if type(x) is not type(y): return False
        if isinstance(x,list): return len(x)==len(y) and all(equal(v,w) for v,w in zip(x,y))
        if isinstance(x,dict): return set(x)==set(y) and all(equal(x[k],y[k]) for k in x)
        return x==y
    # Python otherwise equates booleans to integers, even nested in JSON.
    return equal(actual,a["expected"])

def _trace(state: dict) -> list[dict]:
    return [{"path": p, "kind": "loaded_asset"} for p in sorted(state["loaded"])[:100]]

async def _capture(page: Any, directory: Path, obs: dict, state: dict, details: dict,
                   *, visual: bool, api_evidence: bool = False) -> list[dict]:
    files = []
    ident = obs["assertion_id"]
    if visual:
        try:
            # Known sensitive inputs are covered; operators must only run
            # authorized synthetic data. Never save raw responses/logs.
            masks = [page.locator("input[type=password], [data-sensitive], [autocomplete^=cc-], [autocomplete=email], input[type=email], input[type=tel]")]
            png = await page.screenshot(timeout=3000, animations="disabled", mask=masks)
            if not png.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError
            files.append(_record(directory, obs["case_id"], ident, "screenshot", png))
        except Exception:
            if obs["status"] in {"PASS", "FAIL"}:
                obs["status"] = "UNVERIFIED"
                obs["limitation"] = "未取得可核验截图。"
    obs["trace_refs"] = _trace(state)
    if len(state["loaded"]) > 100:
        obs["trace_truncated"] = True
    if state["blocked_navigation"] and obs["status"] in {"PASS", "FAIL"}:
        obs["status"] = "UNVERIFIED"
        obs["limitation"] = "因未授权跳转，结论未确认。"
    try:
        evidence_meta = {**obs, "evidence_ids": [f["evidence_id"] for f in files],
                         "observed": redact(details), "blocked_requests": state["blocked_requests"]}
        file = _record(directory, obs["case_id"], ident,
                       "api_observation" if api_evidence else "observation",
                       (json.dumps(evidence_meta, ensure_ascii=False, allow_nan=False, indent=2)+"\n").encode("utf-8"))
        files.append(file)
    except Exception:
        if obs["status"] in {"PASS", "FAIL"}:
            obs["status"] = "UNVERIFIED"
            obs["limitation"] = "未取得可核验的运行观察记录。"
    obs["evidence_ids"] = [f["evidence_id"] for f in files]
    return files

def _observation(run_id: str, rev: dict, case: dict, a: dict, actual: Any, status: str,
                 step_id: str | None, details: dict | None = None) -> dict:
    result = {"run_id": run_id, "revision": rev["revision"], "case_id": case["case_id"],
              "case_version": case["case_version"], "step_id": step_id,
              "assertion_id": a["assertion_id"], "kind": a["kind"], "target": redact(a.get("target")),
              "expected": redact(a.get("expected")), "actual": redact(actual), "status": status,
              "evidence_ids": [], "trace_refs": []}
    if a["kind"] == "api_field" and any(_SECRET_KEY.search(str(k)) for k in a.get("field",[])):
        result["expected"] = result["actual"] = "[redacted]"
    if a["kind"] == "money_cents" and type(actual) is int:
        result["difference"] = actual-a["expected"]
        result["difference_cents"] = actual-a["expected"]
    return result

def _case_result(case: dict, observations: list[dict], evidence: list[dict]) -> dict:
    judged = [o for o in observations if o["kind"] != "step" or o["status"] != "OBSERVED"]
    statuses = [o["status"] for o in judged]
    if "FAIL" in statuses:
        status = "FAIL"
    elif "BLOCKED" in statuses:
        status = "BLOCKED"
    elif not statuses or any(s != "PASS" for s in statuses):
        status = "UNVERIFIED"
    else:
        status = "PASS"
    all_evidence = list(dict.fromkeys(e for o in judged for e in o["evidence_ids"]))
    expected = "; ".join(f"{o['kind']}: {safe_text(o['expected'])}" for o in judged)[:4000]
    actual = "; ".join(f"{o['kind']}: {safe_text(o['actual'])}" for o in judged)[:4000]
    return {"id": case["case_id"], "case_id": case["case_id"], "case_version": case["case_version"],
            "title": redact(case["title"]), "status": status, "expected": expected, "actual": actual,
            "evidence": [e["filename"] for e in evidence if e["evidence_id"] in all_evidence],
            "evidence_ids": all_evidence, "rule_digest": case["rule_digest"],
            "requirement_refs": redact(case["requirement_refs"])}

def blocked_case(run_id: str, revision: dict, case: dict, message: str, status: str = "BLOCKED") -> tuple[dict, list[dict], list[dict]]:
    observations = [_observation(run_id, revision, case, a, message, status, a.get("step_id")) for a in case["assertions"]]
    return _case_result(case, observations, []), observations, []

async def _run_plan(page: Any, revision: dict, case: dict, run_id: str, directory: Path, state: dict):
    observations, evidence = [], []
    service = state["service"]
    trace=state.get("runtime_trace")
    async def evaluate(a: dict, step_id: str | None) -> None:
        details = {}
        measured=False
        try:
            actual, details = await _assert(page, a, state)
            status = "PASS" if _matches(a, actual) else "FAIL"
            measured=True
            # Preserve actual read time BEFORE screenshot/evidence IO; a late
            # network response can occur while the screenshot is being saved.
            if trace and a.get("target"):
                trace.emit("dom_read",step_id=step_id,status=status,assertion_id=a["assertion_id"],
                           observation_ids=[a["assertion_id"]],assertion_kind=a["kind"],
                           target_type="test_id" if "test_id" in a["target"] else "role_name",
                           summary="Approved assertion target read at measurement time; evidence follows separately.",
                           **trace.value(actual))
        except Issue as exc:
            actual, status = str(exc), exc.status
            if a["kind"].startswith("api_") and state.get("api"):
                details = {k:v for k,v in state["api"].items() if k!="json"}
        except Exception as exc:
            actual, status = "无法得到完整观察（"+type(exc).__name__+"）。", "UNVERIFIED"
        obs = _observation(run_id, revision, case, a, actual, status, step_id)
        api_evidence = a["kind"].startswith("api_") and state.get("api") is not None
        if a["kind"].startswith("api_") and not api_evidence and status in {"PASS", "FAIL"}:
            obs["status"] = "UNVERIFIED"
        evidence.extend(await _capture(page, directory, obs, state, details,
                                       visual=not a["kind"].startswith("api_"), api_evidence=api_evidence))
        observations.append(obs)
        if trace:
            extra={"assertion_id":a["assertion_id"],"observation_ids":[a["assertion_id"]],
                   "observation_evidence_ids":list(obs["evidence_ids"]),"assertion_kind":a["kind"]}
            if a.get("target"):
                extra["target_type"]="test_id" if "test_id" in a["target"] else "role_name"
            if measured:
                shown=trace.value(actual) if a.get("target") and not a["kind"].startswith("api_") else {"value_available":False}
                extra.update(shown)
            trace.emit("assertion",step_id=step_id,status=obs["status"],
                       summary="Deterministic assertion observation; non-allowlisted data withheld.",**extra)

    steps = case["steps"]
    # API-only cases never need to load an unrelated page.
    has_visual = any(not a["kind"].startswith("api_") for a in case["assertions"]) or any(s["action"] != "api" for s in steps)
    if has_visual and (not steps or steps[0]["action"] != "open"):
        try:
            await _goto(page, _service_url(revision, None) if service else _static_url(revision, None), state)
        except Issue as exc:
            return blocked_case(run_id, revision, case, str(exc), exc.status)
    attempted = set()
    halted = False
    last_step = None
    for step in steps:
        last_step = step["step_id"]
        if trace:
            trace.current_step=last_step
            trace.emit("step_start",summary="Approved browser/API step began.",action=step["action"])
        a = {"assertion_id": "step:"+last_step, "kind": "step", "target": step.get("target"), "expected": step["action"]}
        try:
            actual = await _step(page, step, revision, state)
            status = "OBSERVED"
        except Issue as exc:
            actual, status = str(exc), exc.status
            halted = True
        except Exception as exc:
            actual, status = "步骤无法完成（"+type(exc).__name__+"）。", "UNVERIFIED"
            halted = True
        obs = _observation(run_id, revision, case, a, actual, status, last_step)
        evidence.extend(await _capture(page, directory, obs, state, {"action": step["action"]},
                                       visual=halted and step["action"]!="api",
                                       api_evidence=step["action"]=="api" and state.get("api") is not None))
        observations.append(obs)
        if trace:
            trace.emit("step_end",status=obs["status"],summary="Approved execution step ended.",
                       action=step["action"],assertion_id=obs["assertion_id"],observation_ids=[obs["assertion_id"]],
                       observation_evidence_ids=list(obs["evidence_ids"]))
        if halted:
            if trace:trace.current_step=None
            break
        for assertion in case["assertions"]:
            if assertion.get("step_id") == last_step:
                await evaluate(assertion, last_step)
                attempted.add(assertion["assertion_id"])
        if trace:trace.current_step=None
    for a in case["assertions"]:
        if a["assertion_id"] in attempted:
            continue
        if halted:
            observations.append(_observation(run_id, revision, case, a, "前置动作未完成，断言未执行。", "UNVERIFIED", a.get("step_id", last_step)))
        else:
            await evaluate(a, a.get("step_id", last_step))
    return _case_result(case, observations, evidence), observations, evidence


def _api_only(case: dict) -> bool:
    return bool(case["steps"]) and all(step["action"]=="api" for step in case["steps"]) and all(
        assertion["kind"].startswith("api_") for assertion in case["assertions"])

async def run_api_case(revision: dict, case: dict, run_id: str, directory: Path, trace=None):
    if revision.get("mode") not in {"service","combined"} or not (revision.get("service") or {}).get("authorized"):
        return blocked_case(run_id,revision,case,"接口验收需要明确且已授权的回环服务。")
    state={"service":True,"loaded":set(),"blocked_navigation":False,"blocked_requests":0,"api":None,"csv":None,"runtime_trace":trace}
    return await _run_plan(None,revision,case,run_id,directory,state)

async def run_case(browser: Any, revision: dict, case: dict, run_id: str, directory: Path, trace=None) -> tuple[dict, list[dict], list[dict]]:
    if not revision.get("can_run") or revision.get("mode") == "source":
        return blocked_case(run_id, revision, case, "项目仅含源码或缺可运行入口/已授权服务。")
    service = revision.get("mode") in {"service", "combined"} and bool(revision.get("service"))
    if service and not revision["service"].get("authorized"):
        return blocked_case(run_id, revision, case, "测试服务未授权。")
    if not service:
        try:
            snapshot_root(revision["project_id"], revision["revision"])
        except Exception:
            return blocked_case(run_id, revision, case, "项目快照缺失或未通过完整性核验。")
    state = {"service": service, "loaded": set(), "blocked_navigation": False, "blocked_requests": 0, "api": None, "csv": None, "runtime_trace":trace}
    context = await browser.new_context(viewport={"width": 1280, "height": 860}, device_scale_factor=1,
                                        locale="en-US", timezone_id="UTC", service_workers="block",
                                        offline=True, accept_downloads=True, reduced_motion="reduce", permissions=[])
    observations, evidence = [], []
    try:
        page = await context.new_page()
        page.set_default_timeout(2000)
        origin = _origin(_service_url(revision, None)) if service else _ORIGIN

        def authorized(req):
            try:
                if _origin(req.url)!=origin:return False
                if req.is_navigation_request() and req.frame!=page.main_frame:return False
                if service:validate_service_url(revision,req.url,req.method)
                elif req.method!="GET":return False
                return True
            except Exception:return False

        def request_meta(req):
            return trace.browser_request(req,authorized(req)) if trace else None
        if trace:
            def on_request(req):
                request_meta(req)
            def on_response(response):
                try:trace.request_event(request_meta(response.request),"request_response",response.status,
                                        summary="Browser received intercepted response.")
                except Exception:pass
            def on_finished(req):
                try:trace.request_event(request_meta(req),"request_finished",summary="Browser confirmed response body received.")
                except Exception:pass
            def on_failed(req):
                try:trace.request_event(request_meta(req),"request_failed",summary="Browser request failed or was aborted.")
                except Exception:pass
            context.on("request",on_request)
            context.on("response",on_response)
            context.on("requestfinished",on_finished)
            context.on("requestfailed",on_failed)
            page.on("console",trace.console)
            page.on("pageerror",trace.page_error)

        async def route_request(route: Any) -> None:
            req = route.request
            meta=request_meta(req)
            try:
                if _origin(req.url) != origin or (req.is_navigation_request() and req.frame != page.main_frame):
                    raise ValueError
                if service:
                    response = await _service_request(revision, req.url, req.method, req.post_data_buffer,
                                                      {k:v for k,v in req.headers.items() if k.lower() in {"content-type","accept"}},
                                                      trace=trace,request_meta=meta)
                    status, data, mime = response["status_code"], response["body"], response["content_type"]
                else:
                    if req.method != "GET":
                        raise ValueError
                    data, mime = read_static_asset(revision["project_id"], revision["revision"], urlsplit(req.url).path)
                    status = 200
                    path = unquote(urlsplit(req.url).path).lstrip("/")
                    if not path:
                        path = revision.get("entry") or ""
                    else:
                        if path.endswith("/"):
                            path += "index.html"
                        if revision.get("asset_root"):
                            path = revision["asset_root"].rstrip("/")+"/"+path
                    state["loaded"].add(path)
                await route.fulfill(status=status, content_type=mime, body=data, headers={
                    "Content-Security-Policy": _CSP, "Permissions-Policy": _PERMISSIONS,
                    "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
                })
            except Exception:
                if trace:trace.request_event(meta,"request_blocked",summary="Request denied or forwarding unavailable; no raw URL/error retained.")
                state["blocked_requests"] += 1
                if req.is_navigation_request():
                    state["blocked_navigation"] = True
                try:
                    await route.abort("blockedbyclient")
                except Exception:
                    pass

        async def route_websocket(ws: Any) -> None:
            await ws.close(code=1008, reason="Only registered HTTP resources are available")
        async def close_popup(popup: Any) -> None:
            await popup.close()
        if not hasattr(context, "route_web_socket"):
            return blocked_case(run_id, revision, case, "Playwright 缺少离线 WebSocket 隔离。")
        await context.route("**/*", route_request)
        await context.route_web_socket("**/*", route_websocket)
        context.on("page", close_popup)

        return await _run_plan(page, revision, case, run_id, directory, state)
    finally:
        await context.close()

async def execute_cases(revision: dict, cases: list[dict], run_id: str, directory: Path, publish) -> None:
    """Publish each case incrementally. API-only observations don't require Chromium."""
    from contextlib import AsyncExitStack
    try:trace_run=TraceRun(run_id,revision)
    except Exception:trace_run=None

    def start_trace(case):
        try:
            t=trace_run.case(case) if trace_run else None
            if t:t.emit("case_start",summary="Independent case execution began.")
            return t
        except Exception:return None

    def publish_traced(result,t):
        case_result,observations,evidence=result
        case_result["trace_status"]="UNAVAILABLE"
        case_result["trace_evidence_ids"]=[]
        if t:
            try:
                t.emit("case_end",status=case_result["status"],summary="Case execution ended.")
                document=t.seal()
                meta=_record(directory,t.case_id,"trace","runtime_trace",
                             (json.dumps(document,ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n").encode("utf-8"))
                evidence.append(meta)
                case_result["trace_status"]="TRUNCATED" if document["truncated"] else "RECORDED"
                case_result["trace_evidence_ids"]=[meta["evidence_id"]]
            except Exception:
                # This is optional evidence, independent of original assertions.
                case_result["trace_limitation"]="运行时追踪证据无法保存；不改变已有功能断言。"
        publish(case_result,observations,evidence)

    if not revision.get("can_run") or revision.get("mode") == "source":
        for case in cases:
            publish_traced(blocked_case(run_id, revision, case, "项目仅含源码或无法运行。"),start_trace(case))
        return
    async with AsyncExitStack() as stack:
        browser = None
        startup_error = None
        deadline = asyncio.get_running_loop().time()+180
        for case in cases:
            t=start_trace(case)
            remaining = deadline-asyncio.get_running_loop().time()
            if remaining <= 0:
                publish_traced(blocked_case(run_id,revision,case,"已达整轮测试时间上限。"),t)
                continue
            try:
                if _api_only(case):
                    result = await asyncio.wait_for(run_api_case(revision,case,run_id,directory,trace=t),timeout=min(35,remaining))
                else:
                    if browser is None and startup_error is None:
                        try:
                            from playwright.async_api import async_playwright
                            engine=await stack.enter_async_context(async_playwright())
                            browser=await _open_sandboxed_browser(engine)
                            stack.push_async_callback(browser.close)
                        except Exception as exc:
                            startup_error = "无法启动强制沙箱 Chromium（"+type(exc).__name__+"）。"
                    if startup_error:
                        result = blocked_case(run_id,revision,case,startup_error)
                    else:
                        result = await asyncio.wait_for(run_case(browser,revision,case,run_id,directory,trace=t),timeout=min(35,remaining))
            except asyncio.CancelledError:
                # Preserve observed prefix, but never manufacture a completed
                # case or resurrect the cancelled functional run.
                try:
                    callback=getattr(publish,"partial_trace",None)
                    if t and callback:
                        t.truncated=True;t.limitations.add("用例执行被中断；仅保留实际观察到的事件前缀。")
                        t.emit("case_end",status="INTERRUPTED",summary="Execution interrupted; no fabricated completion.")
                        document=t.seal()
                        meta=_record(directory,t.case_id,"trace","runtime_trace",
                            (json.dumps(document,ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n").encode("utf-8"))
                        callback(meta)
                except Exception:
                    pass
                raise
            except TimeoutError:
                if t:
                    t.truncated=True;t.limitations.add("用例执行超过时限；仅保留实际观察到的事件。")
                result = blocked_case(run_id,revision,case,"用例超过限定执行时间。")
            except Exception as exc:
                result = blocked_case(run_id,revision,case,"未能采集完整证据（"+type(exc).__name__+"）。","UNVERIFIED")
            publish_traced(result,t)
