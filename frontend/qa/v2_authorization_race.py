"""Reproduce and prevent the real API authorization/preview timing race.

A local isolated backend handles every successful response. Playwright delays
delivery of the genuine authorization GET and preview POST responses to the
UI, rather than substituting fake data. No analysis job or model call is made.
Run without flags for the fixed regression; --observe-legacy-race demonstrates
the original failure with the pre-fix dist.
"""
from __future__ import annotations

import argparse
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


def await_held(page, queue, label):
    deadline = time.monotonic() + 15
    while not queue and time.monotonic() < deadline:
        page.wait_for_timeout(30)
    if not queue:
        raise AssertionError(f"Real {label} response was not held")
    return queue[0]


def release(queue):
    route, response = queue.pop(0)
    payload = response.json()
    route.fulfill(response=response)
    return payload


def exercise(base, legacy):
    errors = []
    pending_auth, pending_preview = [], []
    controls = {"hold_auth": True, "fail_auth": False, "fail_preview": False}
    preview_posts = []
    executable = os.environ.get("SHIPREADY_CHROMIUM_EXECUTABLE")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=executable, chromium_sandbox=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.on("pageerror", lambda err: errors.append(str(err)))

        def hold_authorization(route):
            if route.request.method != "GET":
                route.continue_()
            elif controls["fail_auth"]:
                route.abort("failed")
            elif controls["hold_auth"]:
                response = route.fetch()
                assert response.status == 200, response.text()
                pending_auth.append((route, response))
            else:
                route.continue_()

        def hold_preview(route):
            assert route.request.method == "POST"
            preview_posts.append(route.request.post_data_json)
            if controls["fail_preview"]:
                route.abort("failed")
                return
            response = route.fetch()
            assert response.status == 200, response.text()
            pending_preview.append((route, response))

        def seed(name):
            result = page.request.post(base + "/api/v2/projects/import", data={
                "name": name, "mode": "static",
                "files": [{"path": "index.html", "content": "<!doctype html><html><body><p>synthetic</p></body></html>"}],
            })
            assert result.status == 201, result.text()
            return result.json()

        def select(name):
            page.get_by_role("navigation", name="选择升级版项目").get_by_role(
                "button", name=re.compile(name)).click()
            expect(page.get_by_role("heading", name=name, exact=True)).to_be_visible()
            page.get_by_role("button", name="04 本地 AI", exact=True).click()

        try:
            a = seed("授权竞态合成A")
            b = seed("授权竞态合成B")
            page.route("**/api/v2/projects/*/analysis-authorization", hold_authorization)
            page.route("**/api/v2/analysis/preview", hold_preview)
            page.goto(base + "/?workspace=v2")
            select(a["name"])
            await_held(page, pending_auth, "authorization GET")
            field = page.get_by_label(re.compile("需求原文"))
            button = page.get_by_role("button", name="预览将发送的输入", exact=True)
            field.fill("合成需求：金额必须由数量和单价独立计算。")

            if legacy:
                expect(button).to_be_enabled()
                button.click()
                await_held(page, pending_preview, "preview POST")
                controls["hold_auth"] = False
                initial = release(pending_auth)
                assert initial["authorized"] is False
                expect(page.get_by_text("允许发送的字段", exact=True)).to_be_visible()
                preview = release(pending_preview)
                assert preview["authorized"] is False and preview["input"]["passages"]
                expect(button).to_be_enabled()
                expect(page.get_by_role("heading", name="真实请求预览")).to_have_count(0)
                assert not errors, errors
                print("REPRODUCED: preview POST succeeded, initial authorization GET resolved false, response silently discarded (0 JS errors).")
                return

            expect(button).to_be_disabled()
            expect(page.get_by_text("正在读取本项目授权状态", exact=False)).to_be_visible()
            assert not preview_posts and not pending_preview
            controls["hold_auth"] = False
            assert release(pending_auth)["authorized"] is False
            expect(button).to_be_enabled()
            expect(page.get_by_text("默认关闭", exact=True)).to_be_visible()
            button.click()
            await_held(page, pending_preview, "preview POST after GET")
            preview = release(pending_preview)
            assert preview["authorized"] is False and preview["input"]["passages"]
            expect(page.get_by_role("heading", name="真实请求预览")).to_be_visible()
            assert len(preview_posts) == 1

            # Changing input while a genuine AJAX preview is in flight invalidates
            # the old response, but must immediately permit the new request.
            button.click()
            await_held(page, pending_preview, "stale input preview")
            field.fill("合成需求变更：必须展示独立预期。")
            expect(button).to_be_enabled()
            release(pending_preview)
            expect(page.get_by_role("heading", name="真实请求预览")).to_have_count(0)
            button.click()
            await_held(page, pending_preview, "replacement input preview")
            assert "必须展示" in release(pending_preview)["input"]["passages"][0]["text"]
            expect(page.get_by_role("heading", name="真实请求预览")).to_be_visible()

            # Explicit authorization change always invalidates the prior preview.
            page.get_by_role("checkbox", name=re.compile("我允许本项目")).check()
            page.get_by_role("button", name="授权本项目", exact=True).click()
            expect(page.get_by_text("本项目已授权", exact=True)).to_be_visible()
            expect(page.get_by_role("heading", name="真实请求预览")).to_have_count(0)
            expect(button).to_be_enabled()
            button.click()
            await_held(page, pending_preview, "authorized preview")
            page.get_by_role("button", name="撤销本地分析授权").click()
            expect(page.get_by_text("默认关闭", exact=True)).to_be_visible()
            # This genuine response reflected old authorized=true and is stale.
            assert release(pending_preview)["authorized"] is True
            expect(page.get_by_role("heading", name="真实请求预览")).to_have_count(0)
            expect(button).to_be_enabled()

            # Authorization GET transport failure leaves state unknown, never
            # pretends disabled authorization is known, and provides a retry.
            controls["fail_auth"] = True
            page.get_by_role("button", name="刷新分析任务").click()
            expect(page.get_by_text("授权状态读取失败", exact=False)).to_be_visible()
            expect(button).to_be_disabled()
            controls["fail_auth"] = False
            page.get_by_role("button", name="重新读取授权状态").click()
            expect(page.get_by_text("默认关闭", exact=True)).to_be_visible()
            expect(button).to_be_enabled()

            # A network failure during preview must leave no submittable
            # preview or hung busy flag, and a real retry must work.
            controls["fail_preview"] = True
            button.click()
            expect(page.get_by_text("无法连接验收服务", exact=False)).to_be_visible()
            expect(page.get_by_role("heading", name="真实请求预览")).to_have_count(0)
            expect(button).to_be_enabled()
            controls["fail_preview"] = False
            button.click()
            await_held(page, pending_preview, "preview after network error")
            release(pending_preview)
            expect(page.get_by_role("heading", name="真实请求预览")).to_be_visible()

            # The server may change authorization out-of-band. A genuine
            # response carrying a different authorization must refresh the
            # state and never make that preview submittable.
            response = page.request.put(base+"/api/v2/projects/"+a["project_id"]+"/analysis-authorization",data={"authorized": True})
            assert response.status == 200 and response.json()["authorized"] is True
            button.click()
            await_held(page, pending_preview, "server authorization changed")
            assert release(pending_preview)["authorized"] is True
            expect(page.get_by_text("服务器授权状态已变化", exact=False)).to_be_visible()
            expect(page.get_by_text("本项目已授权", exact=True)).to_be_visible()
            expect(page.get_by_role("heading", name="真实请求预览")).to_have_count(0)
            expect(button).to_be_enabled()
            page.get_by_role("button", name="撤销本地分析授权").click()
            expect(page.get_by_text("默认关闭", exact=True)).to_be_visible()

            # A held response from project A must not restore its preview after
            # switching to project B. A new B request works normally.
            button.click()
            await_held(page, pending_preview, "project A preview")
            select(b["name"])
            expect(page.get_by_text("默认关闭", exact=True)).to_be_visible()
            release(pending_preview)
            expect(page.get_by_role("heading", name="真实请求预览")).to_have_count(0)
            field.fill("项目B合成需求：独立审核。")
            expect(button).to_be_enabled()
            button.click()
            await_held(page, pending_preview, "project B preview")
            response = release(pending_preview)
            assert response["project_id"] == b["project_id"]
            assert preview_posts[-1]["project_id"] == b["project_id"]
            expect(page.get_by_role("heading", name="真实请求预览")).to_be_visible()
            page.set_viewport_size({"width": 390, "height": 844})
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
            for item in (a, b):
                response = page.request.get(base + "/api/v2/analysis?project_id=" + item["project_id"])
                assert response.status == 200 and response.json() == []
            assert not errors, errors
            print("PASS: held real GET/POST, load guard, stale input, revoke, GET/POST failures and retry, out-of-band authorization, project switch, narrow screen, zero jobs/model calls.")
        finally:
            browser.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--observe-legacy-race", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="shipready-ui-auth-race-") as data_dir:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        env = {**os.environ, "SHIPREADY_DATA_DIR": data_dir, "SHIPREADY_REQUIRE_BROWSER": "1",
               "PYTHONDONTWRITEBYTECODE": "1", "SHIPREADY_API_BASE_URL": "",
               "SHIPREADY_API_KEY": "", "SHIPREADY_MODEL": ""}
        with (Path(data_dir) / "server.log").open("wb") as log:
            server = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "shipready.api:app", "--host", "127.0.0.1", "--port", str(port)],
                cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline and server.poll() is None:
                    try:
                        with urlopen(base + "/api/health", timeout=1) as response:
                            if response.status == 200:
                                break
                    except (URLError, TimeoutError):
                        time.sleep(.1)
                else:
                    raise RuntimeError((Path(data_dir) / "server.log").read_text(errors="replace"))
                exercise(base, args.observe_legacy_race)
            finally:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()


if __name__ == "__main__":
    main()
