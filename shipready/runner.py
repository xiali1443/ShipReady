"""Deterministic browser acceptance checks for the two bundled Dispatch Desk builds.

There is deliberately no external URL, executable, uploaded project, or generated
code parameter. All targets and interactions are defined in this module.
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import os
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_FIXTURE_HTML = Path(__file__).parent / "fixtures" / "dispatch.html"
_FIXTURE_URL = "https://dispatch.shipready.invalid/"
_FIXTURE_IDS = frozenset({"good", "faulty"})
_VIEW_DESKTOP = {"width": 1280, "height": 860}
_VIEW_MOBILE = {"width": 390, "height": 844}
_CSV_HEADER = ["Reference", "Item", "Units", "Unit Price"]
_CSV_ORDERS = [["QA-001", "Blue Marker", "3", "12.50"], ["QA-002", "A5 Notebook", "2", "8.75"]]
_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'none'; object-src 'none'; base-uri 'none'; "
    "form-action 'none'; worker-src 'none'; frame-ancestors 'none'"
)
_Observation = tuple[bool, str, dict[str, Any], dict[str, bytes]]
_Check = Callable[[Any], Awaitable[_Observation]]


@dataclass(frozen=True)
class _Case:
    id: str
    title: str
    expected: str
    check: _Check
    mobile: bool = False


def _validate_fixture(fixture: str) -> None:
    if not isinstance(fixture, str) or fixture not in _FIXTURE_IDS:
        raise ValueError("fixture must be 'good' or 'faulty'")


def _fixture_source() -> bytes:
    # Match the universal-newline behavior of the prior text read. Different
    # Git autocrlf settings must not make the same bundled fixture look new.
    return _FIXTURE_HTML.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _fixture_digest(fixture: str, source: bytes) -> str:
    return hashlib.sha256(b"shipready-dispatch-v1\0" + fixture.encode("ascii") + b"\0" + source).hexdigest()


def fixture_revision(fixture: str) -> str:
    """SHA-256 hex identity of a bundled fixture variant's canonical source."""
    _validate_fixture(fixture)
    return _fixture_digest(fixture, _fixture_source())


async def _refs(page: Any) -> list[str]:
    return await page.locator("#entries tr td:first-child").all_text_contents()


async def _save(page: Any, reference: str) -> None:
    await page.get_by_label("Reference", exact=True).fill(reference)
    await page.get_by_label("Item", exact=True).fill("Green Label")
    await page.get_by_label("Units", exact=True).fill("2")
    await page.get_by_label("Unit price", exact=True).fill("4.50")
    await page.get_by_role("button", name="Save order", exact=True).click()


async def _dashboard_load(page: Any) -> _Observation:
    title = await page.locator("h1").text_content()
    refs = await _refs(page)
    button = await page.get_by_role("button", name="Save order", exact=True).is_visible()
    return (
        title == "Order log" and refs == ["QA-001", "QA-002"] and button,
        f"标题：{title!r}；初始订单 {len(refs)} 条；保存按钮{'可见' if button else '不可见'}。",
        {"heading": title, "references": refs, "save_button_visible": button},
        {},
    )


async def _save_after_reload(page: Any) -> _Observation:
    await _save(page, "QA-003")
    before = await _refs(page)
    message = await page.locator("#save-msg").text_content()
    await page.reload(wait_until="domcontentloaded")
    after = await _refs(page)
    return (
        before.count("QA-003") == 1 and after.count("QA-003") == 1,
        f"保存提示：{message or '无'}。刷新前 QA-003 有 {before.count('QA-003')} 条，刷新后有 {after.count('QA-003')} 条。",
        {"before_reload": before, "after_reload": after, "save_message": message},
        {},
    )


async def _duplicate_guard(page: Any) -> _Observation:
    await _save(page, "QA-003")
    await _save(page, "QA-003")
    refs = await _refs(page)
    message = await page.locator("#save-msg").text_content()
    n = refs.count("QA-003")
    return (
        n == 1 and message == "Reference already exists.",
        f"连续提交两次后 QA-003 有 {n} 条。第二次反馈：{message or '无'}。",
        {"references": refs, "second_message": message},
        {},
    )


async def _search_filter(page: Any) -> _Observation:
    await page.get_by_label("Search records", exact=True).fill("Notebook")
    refs = await _refs(page)
    return (
        refs == ["QA-002"],
        f"搜索 Notebook 后显示：{', '.join(refs) or '无记录'}。",
        {"search_term": "Notebook", "visible_references": refs},
        {},
    )


async def _order_total(page: Any) -> _Observation:
    total = (await page.locator("#order-total").text_content() or "").strip()
    return (
        total == "¥55.00",
        f"工作台显示订单总额：{total or '未显示'}。",
        {"displayed_total": total, "baseline_math": "3*12.50 + 2*8.75"},
        {},
    )


async def _export_csv(page: Any) -> _Observation:
    async with page.expect_download(timeout=5000) as downloaded:
        await page.get_by_role("button", name="Export CSV", exact=True).click()
    download = await downloaded.value
    path = await download.path()
    # This is the ephemeral path created by Playwright, not a path supplied by
    # the app. The fixed browser action downloads only our synthetic ledger.
    content = path.read_bytes()
    suggested = download.suggested_filename
    rows: list[list[str]] = []
    malformed = False
    try:
        rows = list(csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""), strict=True))
    except (UnicodeDecodeError, csv.Error):
        malformed = True
    correct = not malformed and suggested == "dispatch.csv" and rows == [_CSV_HEADER, *_CSV_ORDERS]
    return (
        correct,
        f"收到下载 {suggested}，{len(content)} 字节；"
        + ("CSV 无法解析。" if malformed else f"表头与内容合计 {len(rows)} 行。"),
        {"suggested_name": suggested, "bytes": len(content), "rows": rows, "malformed_csv": malformed},
        {"actual-export.csv": content} if content else {},
    )


async def _mobile_layout(page: Any) -> _Observation:
    measured = await page.evaluate(
        """() => {
          const button = document.querySelector('#export').getBoundingClientRect();
          return {
            viewport_width: document.documentElement.clientWidth,
            document_width: document.documentElement.scrollWidth,
            export_left: Math.round(button.left), export_right: Math.round(button.right)
          };
        }"""
    )
    available = measured["viewport_width"]
    return (
        available == 390
        and measured["document_width"] <= available + 1
        and 0 <= measured["export_left"] < measured["export_right"] <= available,
        f"{available} px 视口；文档宽 {measured['document_width']} px；"
        f"导出按钮横坐标 {measured['export_left']}–{measured['export_right']} px。",
        measured,
        {},
    )


_CASES = (
    _Case("dashboard_load", "打开订单工作台", "打开订单页，显示两条基线订单，保存按钮可见。", _dashboard_load),
    _Case("save_after_reload", "保存后刷新仍有记录", "保存 QA-003 后刷新，订单仍恰好有一条。", _save_after_reload),
    _Case("duplicate_guard", "重复提交不创建第二条订单", "相同编号提交两次只留一条，并提示编号已存在。", _duplicate_guard),
    _Case("search_filter", "按商品名检索", "搜索 Notebook 时只显示 QA-002。", _search_filter),
    _Case("order_total", "订单金额计算", "3 × 12.50 元 + 2 × 8.75 元 = 55.00 元。", _order_total),
    _Case("export_csv", "CSV 下载内容", "dispatch.csv 含固定表头与两条基线订单。", _export_csv),
    _Case("mobile_layout", "窄屏宽度与导出按钮", "390 px 视口无横向溢出，导出按钮完整露出。", _mobile_layout, mobile=True),
)


def _result(case: _Case, status: str, actual: str, evidence: list[str] | None = None) -> dict[str, Any]:
    return {
        "id": case.id,
        "title": case.title,
        "status": status,
        "expected": case.expected,
        "actual": actual,
        "evidence": evidence or [],
    }


def _write_evidence(directory: Path, name: str, payload: bytes) -> None:
    # Names are internal constants. Exclusive creation will not overwrite files
    # or follow existing symlinks if the run directory has unexpected contents.
    if not payload:
        raise ValueError("empty artifact")
    with (directory / name).open("xb") as destination:
        destination.write(payload)


async def _launch(playwright: Any) -> Any:
    explicit = os.environ.get("SHIPREADY_CHROMIUM_EXECUTABLE")
    launch = playwright.chromium.launch
    if explicit:
        path = Path(explicit)
        if not path.is_absolute() or not path.is_file():
            raise ValueError("Chromium executable must be an existing absolute path")
        return await launch(executable_path=str(path), timeout=8000)
    try:
        return await launch(timeout=8000)
    except Exception:
        system = shutil.which("chromium") or shutil.which("chromium-browser")
        if not system:
            raise
        return await launch(executable_path=system, timeout=8000)


async def _case_in_browser(
    browser: Any, html: str, revision: str, evidence_dir: Path, case: _Case
) -> dict[str, Any]:
    context = await browser.new_context(
        viewport=_VIEW_MOBILE if case.mobile else _VIEW_DESKTOP,
        is_mobile=case.mobile,
        has_touch=case.mobile,
        device_scale_factor=1,
        locale="en-US",
        timezone_id="UTC",
        service_workers="block",
        accept_downloads=True,
        reduced_motion="reduce",
    )
    try:
        async def route_request(route: Any) -> None:
            request = route.request
            if request.url == _FIXTURE_URL and request.method == "GET" and request.is_navigation_request():
                await route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    headers={"Content-Security-Policy": _CSP, "Cache-Control": "no-store"},
                    body=html,
                )
                return
            await route.abort("blockedbyclient")

        async def route_websocket(websocket: Any) -> None:
            await websocket.close(code=1008, reason="fixture denies external socket connections")

        await context.route("**/*", route_request)
        if hasattr(context, "route_web_socket"):
            await context.route_web_socket("**/*", route_websocket)
        page = await context.new_page()
        page.set_default_timeout(4000)
        response = await page.goto(_FIXTURE_URL, wait_until="domcontentloaded", timeout=5000)
        if not response or response.status != 200:
            return _result(case, "BLOCKED", "合成验收页面没有成功加载。")
        try:
            success, actual, observed, extra = await asyncio.wait_for(case.check(page), timeout=10)
        except Exception as exc:
            return _result(case, "UNVERIFIED", f"未得到完整运行观察（{type(exc).__name__}）。")
        try:
            screenshot = await page.screenshot(timeout=6000, animations="disabled")
            image_name = f"{case.id}.png"
            observation_name = f"{case.id}.observation.json"
            structured = {
                "case_id": case.id,
                "fixture": await page.locator("html").get_attribute("data-build"),
                "fixture_revision": revision,
                "browser_url": _FIXTURE_URL,
                "viewport": _VIEW_MOBILE if case.mobile else _VIEW_DESKTOP,
                "expected": case.expected,
                "actual": actual,
                "observed": observed,
            }
            _write_evidence(evidence_dir, image_name, screenshot)
            _write_evidence(
                evidence_dir, observation_name,
                (json.dumps(structured, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
            )
            for name, data in extra.items():
                _write_evidence(evidence_dir, name, data)
            return _result(case, "PASS" if success else "FAIL", actual, [image_name, observation_name, *extra])
        except Exception as exc:
            return _result(case, "UNVERIFIED", f"有运行观察，但证据未能完整保存（{type(exc).__name__}）。")
    finally:
        await context.close()


async def run_fixture(fixture: str, evidence_dir: Path) -> list[dict[str, Any]]:
    """Exercise one bundled fixture with real Chromium and return case evidence.

    Unknown fixture names raise ValueError before reading any source or opening a
    browser. Infrastructure failure yields BLOCKED, never an inferred verdict.
    """
    _validate_fixture(fixture)
    try:
        evidence_dir = Path(evidence_dir)
        if evidence_dir.is_symlink():
            raise ValueError("artifact directory cannot be a symlink")
        evidence_dir.mkdir(parents=True, exist_ok=True)
        source = _fixture_source()
        revision = _fixture_digest(fixture, source)
        html = source.decode("utf-8").replace("__SHIPREADY_BUILD__", fixture)
    except (OSError, ValueError):
        return [_result(case, "BLOCKED", "内置示例或证据目录不可用。") for case in _CASES]

    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return [_result(case, "BLOCKED", "未安装 Playwright Python 运行依赖。") for case in _CASES]

    results: list[dict[str, Any]] = []
    try:
        async with async_playwright() as playwright:
            browser = await _launch(playwright)
            try:
                for case in _CASES:
                    try:
                        verdict = await asyncio.wait_for(
                            _case_in_browser(browser, html, revision, evidence_dir, case),
                            timeout=24,
                        )
                    except Exception as exc:
                        verdict = _result(case, "BLOCKED", f"浏览器执行环境中断（{type(exc).__name__}）。")
                    results.append(verdict)
            finally:
                await browser.close()
    except Exception as exc:
        message = (
            f"无法启动或保持 Chromium（{type(exc).__name__}）。"
            "可执行 python -m playwright install chromium，或配置 SHIPREADY_CHROMIUM_EXECUTABLE。"
        )
        results.extend(_result(case, "BLOCKED", message) for case in _CASES[len(results):])
    return results
