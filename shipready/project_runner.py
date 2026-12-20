"""Bounded, offline functional assertions for registered single-file HTML projects.

Neither source code nor browser output can choose a target, a selector engine,
an executable, a network request or a tool. Only the registered data-testid
assertions below are interpreted by this runner.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from .runner import _write_evidence

_ORIGIN = "https://registered.shipready.invalid/"
_TEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}\Z", re.ASCII)
_CASE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z", re.ASCII)
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
_REVISION = re.compile(r"[a-f0-9]{64}\Z")
_MAX_HTML_BYTES = 256 * 1024
_MAX_CHECKS = 12
_MAX_FIELD = 400
_VIEW_WIDE = {"width": 1280, "height": 860}
_VIEW_NARROW = {"width": 390, "height": 844}
_FIELDS = frozenset({"id", "title", "type", "test_id", "expected", "action_test_id", "input_test_id", "value"})
_REQUIRED = {
    "visible": frozenset({"test_id"}),
    "text_contains": frozenset({"test_id", "expected"}),
    "click_then_text": frozenset({"test_id", "action_test_id", "expected"}),
    "fill_click_reload_text": frozenset({"test_id", "action_test_id", "input_test_id", "value", "expected"}),
    "no_overflow": frozenset(),
}
_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data:; font-src data:; connect-src 'none'; object-src 'none'; "
    "worker-src 'none'; frame-src 'none'; media-src 'none'; manifest-src 'none'; "
    "form-action 'none'; base-uri 'none'; frame-ancestors 'none'; "
    "sandbox allow-scripts allow-same-origin"
)
_PERMISSIONS = (
    "camera=(), microphone=(), geolocation=(), bluetooth=(), usb=(), serial=(), "
    "display-capture=(), payment=(), web-share=()"
)
_BROWSER_FLAGS = (
    "--disable-background-networking",
    "--disable-quic",
    "--proxy-server=http://127.0.0.1:9",
    "--proxy-bypass-list=<-loopback>",
    "--host-resolver-rules=MAP * ~NOTFOUND",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
)
_BROWSER_ENV = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "USERPROFILE", "LOCALAPPDATA",
    "APPDATA", "TEMP", "TMP", "TMPDIR", "HOME", "LANG", "LC_ALL", "TZ",
})


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and _TEST_ID.fullmatch(value) is not None


def _validate(project: dict) -> tuple[str, str, str, list[dict]]:
    if not isinstance(project, dict):
        raise ValueError("Registered project must be an object")
    html, checks = project.get("html"), project.get("checks")
    project_id, revision = project.get("id"), project.get("revision")
    if not _valid_id(project_id) or not isinstance(revision, str) or not _REVISION.fullmatch(revision):
        raise ValueError("Registered project has invalid identity or revision")
    if not isinstance(html, str) or not html.strip() or len(html.encode("utf-8")) > _MAX_HTML_BYTES:
        raise ValueError("Registered HTML exceeds the size limit or is empty")
    if not isinstance(checks, list) or not 0 < len(checks) <= _MAX_CHECKS:
        raise ValueError("Registered project requires 1–12 checks")
    seen: set[str] = set()
    snapshot: list[dict] = []
    for check in checks:
        if not isinstance(check, dict) or not set(check).issubset(_FIELDS):
            raise ValueError("Invalid registered check")
        ident, kind, title = check.get("id"), check.get("type"), check.get("title")
        if not isinstance(ident, str) or not _CASE_ID.fullmatch(ident) or ident.casefold() in seen | _RESERVED:
            raise ValueError("Invalid or duplicate registered check ID")
        if not isinstance(kind, str) or kind not in _REQUIRED:
            raise ValueError("Unsupported registered check type")
        if not isinstance(title, str) or not title.strip() or len(title) > 160:
            raise ValueError("Invalid registered check title")
        required = _REQUIRED[kind]
        # Validated manifests may explicitly set unused optional fields to null.
        given = {key for key, value in check.items() if value is not None} - {"id", "type", "title"}
        if given != required:
            raise ValueError("Registered check has missing or unexpected fields")
        for key in given:
            value = check[key]
            if key.endswith("test_id") and not _valid_id(value):
                raise ValueError("Invalid registered test ID")
            if key in {"expected", "value"} and (
                not isinstance(value, str) or len(value) > _MAX_FIELD or (key == "expected" and not value.strip())
            ):
                raise ValueError("Invalid registered expected text or input value")
        seen.add(ident.casefold())
        snapshot.append(dict(check))
    return project_id, revision, html, snapshot


def project_evidence_names(case_id: str) -> tuple[str, str]:
    """Return stable, Windows-safe names for a registered case's evidence."""
    if not isinstance(case_id, str) or not _CASE_ID.fullmatch(case_id) or case_id.casefold() in _RESERVED:
        raise ValueError("Invalid registered check ID")
    return f"check-{case_id}.png", f"check-{case_id}.observation.json"


def describe_registered_check(check: dict) -> str:
    """Human-facing expected outcome for one validated declarative check."""
    kind = check["type"]
    target = check.get("test_id")
    if kind == "visible":
        return f"唯一的 test ID {target!r} 可见。"
    if kind == "no_overflow":
        return "390 × 844 CSS px 视口无横向溢出。"
    expectation = f"唯一且可见的 test ID {target!r} 包含区分大小写的文本 {check['expected']!r}。"
    if kind == "text_contains":
        return expectation
    if kind == "click_then_text":
        return f"点击 test ID {check['action_test_id']!r} 后，{expectation}"
    if kind == "fill_click_reload_text":
        return (
            f"向 test ID {check['input_test_id']!r} 填入验收数据，"
            f"点击 test ID {check['action_test_id']!r} 并刷新后，{expectation}"
        )
    raise ValueError("Unsupported registered check type")


def _result(check: dict, status: str, actual: str, files: list[str] | None = None) -> dict:
    return {
        "id": check["id"], "title": check["title"], "status": status,
        "expected": describe_registered_check(check), "actual": actual, "evidence": files or [],
    }


async def _open_sandboxed_browser(playwright: Any) -> Any:
    executable = os.environ.get("SHIPREADY_CHROMIUM_EXECUTABLE")
    if executable and (not Path(executable).is_absolute() or not Path(executable).is_file()):
        raise ValueError("Chromium executable is not available")
    args = {
        "chromium_sandbox": True,
        "headless": True,
        "args": list(_BROWSER_FLAGS),
        "env": {key: val for key, val in os.environ.items() if key.upper() in _BROWSER_ENV},
        "timeout": 8000,
    }
    if executable:
        return await playwright.chromium.launch(executable_path=executable, **args)
    try:
        return await playwright.chromium.launch(**args)
    except Exception:
        installed = shutil.which("chromium") or shutil.which("chromium-browser")
        if not installed:
            raise
        return await playwright.chromium.launch(executable_path=installed, **args)


async def _present(page: Any, name: str) -> tuple[Any, bool]:
    # get_by_test_id uses the one supported selector engine. The manifest cannot
    # inject a CSS, XPath, locator expression, site URL or JS action.
    locator = page.get_by_test_id(name)
    try:
        await locator.wait_for(state="visible", timeout=900)
    except Exception:
        return locator, False
    return locator, await locator.count() == 1 and await locator.is_visible()


async def _read_text(page: Any, target: str, expected: str) -> tuple[bool, dict]:
    locator, visible = await _present(page, target)
    if not visible:
        return False, {"kind": "text", "target_visible": False, "matches": await locator.count()}
    times = asyncio.get_running_loop()
    deadline = times.time() + 1.25
    consecutive_limit = 16_000
    text = ""
    while True:
        # Fixed browser-side expression; no manifest value becomes JavaScript.
        text = await locator.evaluate("(el) => el.innerText.slice(0, 16000)", timeout=1000) or ""
        if expected in text or times.time() >= deadline or not await locator.is_visible():
            break
        await asyncio.sleep(.06)
    return expected in text, {
        "kind": "text", "target_visible": True, "text_excerpt": text[:900],
        "text_excerpt_truncated": len(text) > 900, "inspection_limit_reached": len(text) >= consecutive_limit,
        "substring_found": expected in text,
    }


async def _assertion(page: Any, check: dict) -> tuple[bool | None, str, dict]:
    kind, target = check["type"], check.get("test_id")
    if kind == "no_overflow":
        sizes: dict = await page.evaluate(
            "() => ({ viewport: document.documentElement.clientWidth, width: document.documentElement.scrollWidth })"
        )
        flag = sizes["viewport"] == 390 and sizes["width"] <= 391
        actual = f"视口 {sizes['viewport']} CSS px；文档宽 {sizes['width']} CSS px。"
        return flag, actual, sizes
    if kind == "visible":
        loc, flag = await _present(page, target)
        count = await loc.count()
        return flag, f"匹配元素 {count} 个；" + ("唯一目标可见。" if flag else "没有唯一可见目标。"), {
            "matches": count, "unique_visible": flag,
        }

    if kind == "fill_click_reload_text":
        field, unique = await _present(page, check["input_test_id"])
        if not unique:
            return False, "未找到唯一可见的输入元素。", {"operation": "fill", "matched": await field.count()}
        if not await field.is_editable():
            return False, "输入元素不可编辑。", {"operation": "fill", "editable": False}
        try:
            await field.fill(check["value"], timeout=1000)
        except Exception:
            return False, "输入元素未接受填入动作。", {"operation": "fill", "completed": False}

    if kind in {"click_then_text", "fill_click_reload_text"}:
        action, unique = await _present(page, check["action_test_id"])
        if not unique:
            return False, "未找到唯一可见的操作元素。", {"operation": "click", "matched": await action.count()}
        try:
            await action.click(timeout=1000)
        except Exception:
            return False, "操作元素未在限定时间内响应点击。", {"operation": "click", "completed": False}
        if page.url != _ORIGIN:
            return None, "点击后离开被允许的本地文档；已停止对此页面的验收。", {
                "operation": "click", "allowed_origin_retained": False,
            }
    if kind == "fill_click_reload_text":
        try:
            response = await page.reload(wait_until="domcontentloaded", timeout=2500)
        except Exception:
            return None, "无法刷新被允许的本地文档。", {"operation": "reload", "completed": False}
        if not response or not response.ok or page.url != _ORIGIN:
            return None, "刷新未返回已注册的本地文档。", {"operation": "reload", "completed": False}

    found, observation = await _read_text(page, target, check["expected"])
    if kind == "fill_click_reload_text":
        observation["reloaded"] = True
    if not found and observation.get("inspection_limit_reached"):
        return None, "目标文字超过检查预算，未在取样范围内看到预期文字。", observation
    visible = observation.get("target_visible")
    actual = (
        ("目标已显示预期文本。" if found else "目标未显示预期文本。")
        if visible else "没有唯一可见目标。"
    )
    if visible and observation.get("text_excerpt"):
        actual += f" 实际片段：{observation['text_excerpt'][:240]}"
    return found, actual, observation


async def _run_check(
    browser: Any, project_id: str, revision: str, html: str, check: dict, directory: Path,
) -> dict:
    mobile = check["type"] == "no_overflow"
    viewport = _VIEW_NARROW if mobile else _VIEW_WIDE
    context = await browser.new_context(
        viewport=viewport, is_mobile=mobile, has_touch=mobile, device_scale_factor=1,
        locale="en-US", timezone_id="UTC", service_workers="block", offline=True,
        accept_downloads=False, reduced_motion="reduce", permissions=[],
    )
    try:
        # A single page gets its own context, has no network, and receives only
        # exact in-memory responses for the fixed main-document URL.
        page = await context.new_page()
        page.set_default_timeout(1000)
        navigation_count = 0

        async def route_request(route: Any) -> None:
            nonlocal navigation_count
            request = route.request
            allow = (
                request.url == _ORIGIN and request.method == "GET" and request.is_navigation_request()
                and request.frame == page.main_frame and navigation_count < 2
            )
            if not allow:
                await route.abort("blockedbyclient")
                return
            navigation_count += 1
            await route.fulfill(
                status=200, content_type="text/html; charset=utf-8", body=html,
                headers={
                    "Content-Security-Policy": _CSP, "Permissions-Policy": _PERMISSIONS, "Referrer-Policy": "no-referrer",
                    "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
                },
            )

        async def route_websocket(sock: Any) -> None:
            await sock.close(code=1008, reason="This browser session is offline")

        async def close_popup(popup: Any) -> None:
            await popup.close()

        if not hasattr(context, "route_web_socket"):
            return _result(check, "BLOCKED", "Playwright 版本缺少离线 WebSocket 隔离。")
        await context.route("**/*", route_request)
        await context.route_web_socket("**/*", route_websocket)
        context.on("page", close_popup)
        response = await page.goto(_ORIGIN, wait_until="domcontentloaded", timeout=3000)
        if not response or not response.ok or page.url != _ORIGIN:
            return _result(check, "BLOCKED", "固定本地文档未成功启动。")
        flag, actual, observed = await _assertion(page, check)
        if flag is None or page.url != _ORIGIN:
            return _result(check, "UNVERIFIED", actual if flag is None else "离开固定本地文档；未保留证据。")
        screenshot = await page.screenshot(timeout=2200, animations="disabled")
        image, note = project_evidence_names(check["id"])
        _write_evidence(directory, image, screenshot)
        _write_evidence(
            directory, note, (json.dumps({
                "project_id": project_id, "fixture_revision": revision, "project_revision": revision,
                "case_id": check["id"],
                "check_type": check["type"], "viewport": viewport, "expected": describe_registered_check(check),
                "actual": actual, "observed": observed,
            }, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )
        return _result(check, "PASS" if flag else "FAIL", actual, [image, note])
    finally:
        await context.close()


async def run_registered_project(project: dict, evidence_dir: Path) -> list[dict]:
    """Run registered functional checks; never executes a remote or host target."""
    ident, revision, html, checks = _validate(project)
    try:
        directory = Path(evidence_dir)
        if directory.is_symlink():
            raise ValueError("artifact directory cannot be a symlink")
        directory.mkdir(parents=True, exist_ok=True)
    except (OSError, ValueError):
        return [_result(c, "BLOCKED", "无法写入本轮证据目录。") for c in checks]
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return [_result(c, "BLOCKED", "未安装 Playwright Python 运行依赖。") for c in checks]

    out: list[dict] = []
    try:
        async with async_playwright() as engine:
            browser = await _open_sandboxed_browser(engine)
            try:
                deadline = asyncio.get_running_loop().time() + 58
                for check in checks:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        out.append(_result(check, "BLOCKED", "本轮测试已达到执行时间上限。"))
                        continue
                    try:
                        out.append(await asyncio.wait_for(
                            _run_check(browser, ident, revision, html, check, directory),
                            timeout=min(10, remaining),
                        ))
                    except Exception as exc:
                        out.append(_result(check, "UNVERIFIED", f"未能采集完整运行证据（{type(exc).__name__}）。"))
            finally:
                await browser.close()
    except Exception as exc:
        reason = f"无法启动强制启用浏览器沙箱的 Chromium（{type(exc).__name__}）。"
        out.extend(_result(c, "BLOCKED", reason) for c in checks[len(out):])
    return out
