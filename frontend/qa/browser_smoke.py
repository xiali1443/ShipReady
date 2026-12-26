"""Exercise the production UI with real bundled fixtures on an isolated local server."""
from __future__ import annotations

import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / 'examples' / 'offline-project'


def start_run(page, fixture_label: str) -> str:
    page.get_by_role("button", name="新建验收").click()
    expect(page.get_by_role("dialog", name="新建验收")).to_be_visible()
    page.get_by_role("radio", name=re.compile(fixture_label)).check()
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith("/api/runs")
    ) as created:
        page.get_by_role("button", name="开始验收").click()
    assert created.value.status == 202, created.value.text()
    expect(page.get_by_role("heading", name=fixture_label)).to_be_visible()
    return str(created.value.json()["id"])


def import_project(page, name: str, *, invalid_first: bool = False, negative: bool = False) -> str:
    page.get_by_role("banner").get_by_role("button", name="导入项目").click()
    editor = page.get_by_role("dialog",name="导入本地项目")
    expect(editor).to_be_visible()
    with page.expect_download() as example:
        editor.get_by_role("button",name="示例 JSON").click()
    assert "fill_click_reload_text" in Path(example.value.path()).read_text(encoding="utf-8")
    if invalid_first:
        editor.locator("#project-manifest").set_input_files({
            "name":"malformed.json","mimeType":"application/json","buffer":b"{oops}",
        })
        expect(editor.get_by_role("alert")).to_contain_text("不是有效的 JSON")
        expect(editor.get_by_role("button",name="导入项目",exact=True)).to_be_disabled()
    editor.locator("#project-html").set_input_files(EXAMPLES / "index.html")
    manifest = "checks-negative.json" if negative else "checks.json"
    editor.locator("#project-manifest").set_input_files(EXAMPLES / manifest)
    editor.get_by_label("项目名称").fill(name)
    expect(editor.get_by_role("button",name="导入项目",exact=True)).to_be_enabled()
    with page.expect_response(lambda r: r.url.endswith("/api/projects") and r.request.method == "POST") as created:
        editor.get_by_role("button",name="导入项目",exact=True).click()
    assert created.value.status == 201, created.value.text()
    meta = created.value.json()
    assert set(meta) == {"id","name","revision","checks_count","created_at"}, meta
    expect(page.get_by_role("heading",name=name,exact=True)).to_be_visible()
    return str(meta["id"])


def start_project(page, base: str, identifier: str) -> tuple[str, dict]:
    with page.expect_response(
        lambda r: r.url.endswith(f"/api/projects/{identifier}/runs") and r.request.method == "POST"
    ) as queued:
        page.get_by_role("banner").get_by_role("button", name="运行项目", exact=True).click()
    assert queued.value.status == 202, queued.value.text()
    value = queued.value.json()
    assert value["fixture"] == f"project:{identifier}" and value["model_mode"] == "mock", value
    expect(page.get_by_role("link",name="HTML 报告")).to_be_visible(timeout=90_000)
    return str(value["id"]), page.request.get(f"{base}/api/runs/{value['id']}/report.json").json()


def exercise(base: str) -> None:
    errors: list[str] = []
    chromium = os.environ.get("SHIPREADY_CHROMIUM_EXECUTABLE")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=chromium,
            chromium_sandbox=True,
            args=["--disable-dev-shm-usage"],
        )
        page = browser.new_page(viewport={"width": 1440, "height": 960})
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(base)
        expect(page.get_by_role("heading", name="交付结论，要有证据。")).to_be_visible()

        faulty = start_run(page, "缺陷样例")
        expect(page.get_by_role("link", name="HTML 报告")).to_be_visible(timeout=90_000)
        report = page.request.get(f"{base}/api/runs/{faulty}/report.json").json()
        assert report["status"] == "FAIL", report
        assert any(case["status"] == "FAIL" and case["evidence"] for case in report["cases"])
        expect(page.locator(".case-row")).to_have_count(len(report["cases"]))
        page.wait_for_function("document.querySelector('.screen-view img')?.naturalWidth > 0")
        expect(page.locator(".event").first).to_be_visible()
        page.get_by_role("button", name="放大截图").click()
        expect(page.locator("dialog.lightbox")).to_be_visible()
        page.keyboard.press("Escape")

        with page.expect_popup() as report_window:
            page.get_by_role("link", name="HTML 报告").click()
        detail = report_window.value
        expect(detail.locator("body")).to_contain_text("FAIL")
        detail.close()
        for label in ("PDF", "JSON", "修复任务"):
            with page.expect_download() as downloaded:
                page.get_by_role("link", name=label, exact=True).click()
            assert downloaded.value.failure() is None, downloaded.value.failure()
            assert Path(downloaded.value.path()).stat().st_size > 0

        good = start_run(page, "标准样例")
        expect(page.get_by_role("link", name="HTML 报告")).to_be_visible(timeout=90_000)
        report = page.request.get(f"{base}/api/runs/{good}/report.json").json()
        assert report["status"] == "PASS", report
        assert report["cases"] and all(case["status"] == "PASS" for case in report["cases"])
        page.get_by_role("button", name="版本对比").click()
        expect(page.get_by_label("选择基准运行")).to_have_value(faulty)
        page.get_by_role("button", name="开始比较").click()
        expect(page.locator(".comparison-overall")).to_have_text("已比较")
        expect(page.get_by_role("button", name=re.compile("^已修复")).locator("strong")).to_have_text("6")
        expect(page.get_by_role("button", name=re.compile("^仍通过")).locator("strong")).to_have_text("1")
        page.wait_for_function("Array.from(document.querySelectorAll('.compare-lanes img')).filter(x => x.naturalWidth > 0).length === 2")
        page.get_by_role("button", name=re.compile("^已修复")).click()
        expect(page.locator(".compare-row")).to_have_count(6)
        page.get_by_role("button", name="显示全部").click()
        expect(page.locator(".compare-row")).to_have_count(7)
        with page.expect_download() as comparison_download:
            page.get_by_role("link", name="比较报告").click()
        comparison_text = Path(comparison_download.value.path()).read_text(encoding="utf-8")
        assert faulty in comparison_text and good in comparison_text
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        page.set_viewport_size({"width": 1440, "height": 960})
        newest = start_run(page, "缺陷样例")
        assert newest != faulty
        expect(page.get_by_role("link", name="HTML 报告")).to_be_visible(timeout=90_000)
        page.get_by_role("button", name="版本对比").click()
        page.get_by_label("选择基准运行").select_option(good)
        page.get_by_role("button", name="开始比较").click()
        expect(page.get_by_role("button", name=re.compile("^回归")).locator("strong")).to_have_text("6")
        expect(page.locator(".compare-focus").get_by_text("同一验收标准下，基线通过，当前失败。")).to_be_visible()
        expect(page.get_by_role("link", name="打开基准运行原始截图")).to_have_attribute("href",re.compile(good))
        expect(page.get_by_role("link", name="打开当前运行原始截图")).to_have_attribute("href",re.compile(newest))
        page.get_by_role("button", name="运行详情").click()
        expect(page.get_by_role("region", name="原始验收证据")).to_be_visible()
        first_project = import_project(page, "离线笔记：正向验收", invalid_first=True)
        assert page.locator(".run-card").count() == 0
        first_run, verified = start_project(page, base, first_project)
        assert verified["status"] == "PASS", verified
        assert len(verified["cases"]) == 5
        page.wait_for_function("document.querySelector('.screen-view img')?.naturalWidth > 0")
        page.get_by_role("button",name="版本对比").click()
        expect(page.get_by_text("只能比较同一项目的历史记录。", exact=False)).to_be_visible()
        second_run, verified = start_project(page, base, first_project)
        assert verified["status"] == "PASS" and second_run != first_run
        page.get_by_role("button",name="版本对比").click()
        expect(page.get_by_label("选择基准运行").locator("option")).to_have_count(1)
        expect(page.get_by_label("选择基准运行")).to_have_value(first_run)
        page.get_by_role("button", name="开始比较").click()
        expect(page.get_by_role("button", name=re.compile("^仍通过")).locator("strong")).to_have_text("5")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        other_project = import_project(page, "离线笔记：负向验收", negative=True)
        assert first_project != other_project
        other_run, failed = start_project(page, base, other_project)
        assert failed["status"] == "FAIL", failed
        denied = page.request.get(f"{base}/api/runs/{other_run}/compare?baseline={first_run}")
        assert denied.status == 422, denied.text()
        page.get_by_role("button",name="版本对比").click()
        expect(page.get_by_text("只能比较同一项目的历史记录。", exact=False)).to_be_visible()
        page.reload()
        expect(page.get_by_role("heading",name="离线笔记：负向验收",exact=True)).to_be_visible()
        page.get_by_role("navigation",name="选择项目").get_by_role("button",name="内置样例").click()
        expect(page.get_by_role("heading",name="缺陷样例")).to_be_visible()
        assert not errors, errors
        browser.close()


def main() -> None:
    if not (ROOT / "frontend" / "dist" / "index.html").exists():
        raise SystemExit("Build frontend/dist first (npm --prefix frontend run build).")
    with tempfile.TemporaryDirectory(prefix="shipready-ui-") as data_dir:
        with socket.socket() as socket_owner:
            socket_owner.bind(("127.0.0.1", 0))
            port = socket_owner.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        env = {**os.environ, "SHIPREADY_DATA_DIR": data_dir}
        log_path = Path(data_dir) / "server.log"
        with log_path.open("wb") as log:
            server = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "shipready.api:app", "--host", "127.0.0.1", "--port", str(port)],
                cwd=ROOT,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            try:
                until = time.monotonic() + 15
                while time.monotonic() < until and server.poll() is None:
                    try:
                        with urlopen(base + "/api/health", timeout=1) as response:
                            if response.status == 200:
                                break
                    except (URLError, TimeoutError):
                        time.sleep(0.1)
                else:
                    raise RuntimeError(f"Local service did not start: {log_path.read_text(errors='replace')}")
                exercise(base)
            finally:
                server.terminate()
                try:
                    server.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()
    print("ShipReady browser smoke passed.")


if __name__ == "__main__":
    main()
