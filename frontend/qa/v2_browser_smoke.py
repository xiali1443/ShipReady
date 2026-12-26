"""Exercise the built v2 UI and genuine HTTP APIs with isolated synthetic data.

Run with SHIPREADY_CHROMIUM_EXECUTABLE set to a sandbox-capable local executable:
    python frontend/qa/v2_browser_smoke.py
Optional SHIPREADY_UI_EVIDENCE_DIR stores screenshots of synthetic test data.
"""
from __future__ import annotations
import os
import io
import zipfile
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
EXAMPLES = ROOT / "examples" / "upgrade"
EVIDENCE = os.environ.get("SHIPREADY_UI_EVIDENCE_DIR")

def screenshot(page, name):
    if EVIDENCE:
        directory = Path(EVIDENCE)
        directory.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=directory / (name+".png"), full_page=True)

def selected_project(page, version: str, *, append=False, name="合成订单（中文项目）", archive=False):
    if append:
        page.get_by_role("button", name="添加新版本", exact=True).click()
    else:
        page.get_by_role("button", name="导入多文件项目", exact=True).click()
    dialog = page.get_by_role("dialog", name="导入新版本" if append else "导入多文件项目", exact=True)
    expect(dialog).to_be_visible()
    dialog.get_by_label("项目名称").fill(name)
    if archive:
        data=io.BytesIO()
        with zipfile.ZipFile(data,"w",zipfile.ZIP_DEFLATED) as bundle:
            for source in (EXAMPLES / version).rglob("*"):
                if source.is_file():
                    bundle.writestr(source.relative_to(EXAMPLES / version).as_posix(),source.read_bytes())
            bundle.writestr("文档/中文验收路径很长用于验证窄屏文本回绕/需求依据说明.txt","R1：独立合成需求。")
        dialog.get_by_role("button",name="ZIP 压缩包",exact=True).click()
        dialog.get_by_test_id("v2-zip").set_input_files({"name":"中文合成项目.zip","mimeType":"application/zip","buffer":data.getvalue()})
    else:
        dialog.get_by_test_id("v2-directory").set_input_files(EXAMPLES / version)
    dialog.get_by_role("checkbox", name=re.compile("确认本次选择")).check()
    with page.expect_response(lambda r: r.request.method=="POST" and (r.url.endswith("/projects/import") or r.url.endswith("/revisions"))) as resp:
        dialog.get_by_role("button", name="保存新版本" if append else "导入项目", exact=True).click()
    assert resp.value.status==201, resp.value.text()
    value=resp.value.json()
    expect(page.get_by_role("heading",name=name,exact=True)).to_be_visible()
    expect(page.get_by_role("heading",name="项目识别结果")).to_be_visible()
    return value

def create_case(page):
    page.get_by_role("button",name="下一步：用例与审核").click()
    page.get_by_role("button",name="创建用例草稿").click()
    dialog=page.get_by_role("dialog",name="创建用例草稿")
    dialog.get_by_label("用例标题").fill("看板金额独立验收")
    dialog.get_by_label(re.compile("需求引用")).fill("R1：金额应由数量乘单价独立计算")
    dialog.get_by_label(re.compile("独立预期来源")).fill("合成 R1：3×1250 + 2×875 = 5500 分")
    dialog.get_by_label("断言类型").select_option("money_cents")
    dialog.get_by_label("断言目标 test_id").fill("dashboard-total")
    dialog.get_by_label(re.compile("预期值")).fill("5500")
    with page.expect_response(lambda r: r.url.endswith("/api/v2/cases") and r.request.method=="POST") as resp:
        dialog.get_by_role("button",name="保存草稿").click()
    assert resp.value.status==201,resp.value.text()
    case=resp.value.json()
    assert case["review_state"]=="draft"
    expect(page.get_by_text("待人工批准",exact=True)).to_be_visible()
    # Draft is not listed among executable approved cases.
    page.get_by_role("button",name="进入执行与复核").click()
    expect(page.get_by_role("button",name="运行 0 个用例")).to_be_disabled()
    page.get_by_role("button",name="02 用例与审核").click()
    page.get_by_role("button",name="人工批准",exact=True).click()
    confirm=page.get_by_role("dialog",name="人工审核用例")
    expect(confirm.get_by_role("button",name="确认批准")).to_be_disabled()
    confirm.get_by_role("checkbox").check()
    with page.expect_response(lambda r: r.url.endswith("/approve") and r.request.method=="POST") as resp:
        confirm.get_by_role("button",name="确认批准").click()
    assert resp.value.status==200,resp.value.text()
    assert resp.value.json()["review_state"]=="approved"
    expect(page.get_by_text("已批准",exact=True)).to_be_visible()
    return case

def execute(page, base, verdict):
    page.get_by_role("button",name="03 执行与复核").click()
    page.get_by_role("button",name=re.compile("^全选已批准")).click()
    with page.expect_response(lambda r:r.url.endswith("/api/v2/runs") and r.request.method=="POST") as resp:
        page.get_by_role("button",name="运行 1 个用例",exact=True).click()
    assert resp.value.status==202,resp.value.text()
    run_id=resp.value.json()["run_id"]
    expect(page.get_by_role("link",name="HTML 报告",exact=True)).to_be_visible(timeout=90000)
    raw=page.request.get(base+"/api/v2/runs/"+run_id).json()
    assert raw["functional_status"]==verdict,raw
    assert any(o["kind"]=="money_cents" and o["status"]==verdict for o in raw["observations"]),raw
    return raw

def exercise(base):
    errors=[]
    executable=os.environ.get("SHIPREADY_CHROMIUM_EXECUTABLE")
    with sync_playwright() as pw:
        browser=pw.chromium.launch(executable_path=executable,chromium_sandbox=True,args=["--disable-dev-shm-usage"])
        page=browser.new_page(viewport={"width":1440,"height":900})
        page.on("pageerror",lambda err:errors.append(str(err)))
        try:
            page.goto(base)
            expect(page.get_by_role("heading",name="交付结论，要有证据。")).to_be_visible()
            page.get_by_role("button",name="升级工作台").click()
            expect(page.get_by_role("heading",name="从项目快照开始，以真实证据验收。")).to_be_visible()
            a=selected_project(page,"A")
            case=create_case(page)
            run_a=execute(page,base,"PASS")
            assert run_a["revision"]==a["revision"]
            b=selected_project(page,"B",append=True)
            assert b["project_id"]==a["project_id"] and b["parent_revision"]==a["revision"]
            run_b=execute(page,base,"FAIL")
            assert run_b["revision"]==b["revision"]
            obs=next(o for o in run_b["observations"] if o["kind"]=="money_cents")
            assert obs["expected"]==5500 and obs["actual"]==2125 and obs["difference"]==-3375
            expect(page.get_by_text("¥21.25（2125 分）",exact=True)).to_be_visible()
            page.wait_for_function("document.querySelector('.v2-screenshot img')?.naturalWidth > 0")
            page.get_by_role("button",name="放大截图",exact=True).click()
            expect(page.get_by_role("dialog",name="实测截图放大")).to_be_visible()
            page.keyboard.press("Escape")
            screenshot(page,"01-v2-failed-evidence")
            page.get_by_role("button",name="加载定位与影响",exact=True).click()
            ref=page.get_by_role("button",name=re.compile("calculateTotal.*math")).first
            expect(ref).to_be_visible(timeout=30000)
            ref.click()
            expect(page.locator(".v2-code-view code").filter(has_text="calculateTotal").first).to_be_visible()
            expect(page.get_by_role("button",name="启动 1 个用例复测")).to_be_enabled()
            page.get_by_label("基准运行").select_option(run_a["run_id"])
            page.get_by_role("button",name="比较同一验收规则").click()
            expect(page.get_by_text("回归：1",exact=True)).to_be_visible()
            screenshot(page,"02-v2-source-impact-regression")
            page.set_viewport_size({"width":390,"height":844})
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth"),page.evaluate("({scroll:document.documentElement.scrollWidth,width:innerWidth})")
            screenshot(page,"03-v2-mobile")
            page.set_viewport_size({"width":1440,"height":900})
            page.get_by_role("button",name="本地 AI 分析",exact=True).click()
            expect(page.get_by_text("默认关闭",exact=True)).to_be_visible()
            expect(page.get_by_role("button",name="授权本项目")).to_be_disabled()
            page.get_by_role("button",name="预览将发送的输入").click()
            expect(page.get_by_text("尚未调用模型",exact=False)).to_be_visible(timeout=30000)
            assert page.request.get(base+"/api/v2/analysis?project_id="+a["project_id"]).json()==[]
            page.get_by_role("checkbox",name=re.compile("我允许本项目")).check()
            page.get_by_role("button",name="授权本项目").click()
            expect(page.get_by_text("本项目已授权",exact=True)).to_be_visible()
            page.get_by_role("button",name="预览将发送的输入").click()
            expect(page.get_by_text("尚未调用模型",exact=False)).to_be_visible(timeout=30000)
            screenshot(page,"04-v2-real-ai-preview")
            # With the offline test configuration, submitting the reviewed
            # preview saves a blocked job without making a model call.
            with page.expect_response(lambda r:r.url.endswith("/api/v2/analysis") and r.request.method=="POST") as response:
                page.get_by_role("button",name="记录受阻分析",exact=True).click()
            assert response.value.status==202,response.value.text()
            job=response.value.json()
            assert job["status"]=="blocked" and job["calls"]==0,job
            assert page.request.get(base+"/api/v2/runs/"+run_b["run_id"]).json()["functional_status"]=="FAIL"
            page.get_by_role("button",name="撤销本地分析授权").click()
            expect(page.get_by_text("默认关闭",exact=True)).to_be_visible()
            assert len(page.request.get(base+"/api/v2/analysis?project_id="+a["project_id"]).json())==1
            # T1 and T2 real form previews must use the selected revision
            # without unrelated run/case data. No model output is fabricated.
            page.get_by_label("分析任务").select_option("T1")
            page.get_by_label(re.compile("需求原文")).fill("独立合成需求：订单金额按数量乘单价求和。")
            with page.expect_response(lambda r:r.url.endswith("/analysis/preview") and r.request.method=="POST") as response:
                page.get_by_role("button",name="预览将发送的输入").click()
            assert response.value.status==200,response.value.text()
            req=response.value.request.post_data_json
            assert req["task"]=="T1" and "run_id" not in req and "case_id" not in req,req
            assert response.value.json()["input"]["passages"]
            page.get_by_label("分析任务").select_option("T2")
            page.get_by_label(re.compile("人工确认的规则")).fill('[{"rule_id":"R1","condition":"","action":"读取合计","expected":"5500分","passage_ids":["P1"]}]')
            page.get_by_label(re.compile("人工确认的测试目标")).fill('[{"target_id":"T1","test_id":"dashboard-total"}]')
            with page.expect_response(lambda r:r.url.endswith("/analysis/preview") and r.request.method=="POST") as response:
                page.get_by_role("button",name="预览将发送的输入").click()
            assert response.value.status==200,response.value.text()
            req=response.value.request.post_data_json
            assert req["task"]=="T2" and "run_id" not in req and "case_id" not in req,req
            assert response.value.json()["input"]["targets"]
            assert len(page.request.get(base+"/api/v2/analysis?project_id="+a["project_id"]).json())==1
            # Import C and use B's saved impact to create a new, version-pinned run.
            c=selected_project(page,"C",append=True)
            page.get_by_role("navigation",name="升级版运行记录").get_by_role("button",name=re.compile(run_b["run_id"][:12])).click()
            expect(page.get_by_text("模型调用 0 次",exact=False)).to_be_visible()
            page.get_by_role("button",name="加载定位与影响",exact=True).click()
            retest=page.get_by_role("button",name="启动 1 个用例复测",exact=True)
            expect(retest).to_be_enabled(timeout=30000)
            with page.expect_response(lambda r:r.url.endswith("/api/v2/runs") and r.request.method=="POST") as response:
                retest.click()
            assert response.value.status==202,response.value.text()
            req=response.value.request.post_data_json
            assert req["revision"]==c["revision"] and req["case_versions"]=={case["case_id"]:case["case_version"]},req
            new_run=response.value.json()["run_id"]
            assert new_run not in {run_a["run_id"],run_b["run_id"]}
            expect(page.get_by_role("link",name="HTML 报告",exact=True)).to_be_visible(timeout=90000)
            assert page.request.get(base+"/api/v2/runs/"+new_run).json()["functional_status"]=="PASS"
            page.get_by_label("基准运行").select_option(run_b["run_id"])
            page.get_by_role("button",name="比较同一验收规则").click()
            expect(page.get_by_text("已修复：1",exact=True)).to_be_visible()
            screenshot(page,"05-v2-fixed-retest")
            # Verify the project selection never shows another project's run/cases.
            second=selected_project(page,"A",name="第二个合成项目",archive=True)
            assert second["project_id"]!=a["project_id"]
            chinese="文档/中文验收路径很长用于验证窄屏文本回绕/需求依据说明.txt"
            assert chinese in {row["path"] for row in second["files"]}
            page.get_by_role("button",name=re.compile("需求依据说明.txt")).click()
            expect(page.get_by_text("R1：独立合成需求。",exact=True)).to_be_visible()
            page.set_viewport_size({"width":390,"height":844})
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
            page.set_viewport_size({"width":1440,"height":900})
            page.get_by_role("button",name="03 执行与复核").click()
            expect(page.get_by_text("没有选中验收运行。",exact=True)).to_be_visible()
            page.get_by_role("navigation",name="选择升级版项目").get_by_role("button",name=re.compile("合成订单（中文项目）")).click()
            expect(page.get_by_role("heading",name="合成订单（中文项目）",exact=True)).to_be_visible()
            page.get_by_role("navigation",name="升级版运行记录").get_by_role("button").first.click()
            expect(page.get_by_role("link",name="HTML 报告",exact=True)).to_be_visible()
            page.get_by_role("button",name="经典工作台").click()
            expect(page.get_by_role("heading",name="交付结论，要有证据。")).to_be_visible()
            page.set_viewport_size({"width":390,"height":844})
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
            assert not errors,errors
        except BaseException:
            screenshot(page,"failure")
            print("Page errors:",errors)
            raise
        finally:
            browser.close()

def main():
    with tempfile.TemporaryDirectory(prefix="shipready-v2-ui-") as data_dir:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            port=sock.getsockname()[1]
        base=f"http://127.0.0.1:{port}"
        env={**os.environ,"SHIPREADY_DATA_DIR":data_dir,"SHIPREADY_REQUIRE_BROWSER":"1","PYTHONDONTWRITEBYTECODE":"1", "SHIPREADY_API_BASE_URL":"", "SHIPREADY_API_KEY":"", "SHIPREADY_MODEL":""}
        with (Path(data_dir)/"server.log").open("wb") as log:
            server=subprocess.Popen([sys.executable,"-m","uvicorn","shipready.api:app","--host","127.0.0.1","--port",str(port)],cwd=ROOT,env=env,stdout=log,stderr=subprocess.STDOUT)
            try:
                until=time.monotonic()+20
                while time.monotonic()<until and server.poll() is None:
                    try:
                        with urlopen(base+"/api/health",timeout=1) as response:
                            if response.status==200: break
                    except (URLError,TimeoutError): time.sleep(.1)
                else:
                    raise RuntimeError((Path(data_dir)/"server.log").read_text(errors="replace"))
                exercise(base)
            finally:
                server.terminate()
                try: server.wait(timeout=10)
                except subprocess.TimeoutExpired: server.kill();server.wait()
    print("ShipReady v2 browser smoke passed: import/version, draft approval, PASS/FAIL evidence, source/impact/regression, AI authorization, project switch, narrow-screen and legacy entry.")

if __name__=="__main__":
    main()
