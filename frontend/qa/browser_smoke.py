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


def exercise(base: str) -> None:
    errors: list[str] = []
    chromium = os.environ.get("SHIPREADY_CHROMIUM_EXECUTABLE")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=chromium,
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
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        page.locator(".run-card").filter(has_text="缺陷样例").click()
        expect(page.get_by_role("heading", name="缺陷样例")).to_be_visible()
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
