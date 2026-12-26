"""Real built UI coverage, trace, operator-handoff and consent regression.

Uses only synthetic example data, a temporary server store and a sandboxed
Chromium. No external model, account, or network service is contacted.
"""
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright
from v2_browser_smoke import ROOT, execute, selected_project, screenshot


def exercise(base):
    errors = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=os.environ["SHIPREADY_CHROMIUM_EXECUTABLE"],
            chromium_sandbox=True, args=["--disable-dev-shm-usage"])
        page = browser.new_page(viewport={"width":1440,"height":900},accept_downloads=True)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        try:
            page.goto(base)
            page.get_by_role("button", name="升级工作台").click()
            project = selected_project(page, "A", name="运行时真实 UI 合成订单")
            project_id, revision = project["project_id"], project["revision"]
            root = base+"/api/v2/knowledge/projects/"+project_id
            page.get_by_role("button",name="登记业务需求与预期").click()
            expect(page.get_by_role("heading",name="业务规则与覆盖中心")).to_be_visible()
            page.get_by_role("button",name="登记需求草稿",exact=True).click()
            page.get_by_label("需求标题").fill("独立订单金额规则")
            page.get_by_label("原文文档 / 出处").fill("合成规格说明")
            page.get_by_label("段落标识").fill("R1")
            page.get_by_label("需求原文",exact=True).fill("订单金额按数量乘单价之和计算。")
            page.get_by_label("独立预期",exact=True).fill("3×1250 + 2×875 = 5500 分")
            page.get_by_label("适用范围",exact=True).fill("合成订单看板")
            with page.expect_response(lambda r:r.url==root+"/requirements" and r.request.method=="POST") as result:
                page.get_by_role("button",name="保存需求草稿").click()
            assert result.value.status==201,result.value.text()
            req=result.value.json()
            assert req["review_state"]=="draft"
            card=page.locator("article").filter(has=page.get_by_role("heading",name="独立订单金额规则"))
            expect(card.get_by_role("button",name="审核此固定版本")).to_be_enabled()
            card.get_by_role("button",name="审核此固定版本").click()
            expect(card.get_by_role("button",name="确认批准需求")).to_be_disabled()
            card.get_by_role("checkbox").check()
            with page.expect_response(lambda r:r.url.endswith("/approve") and r.request.method=="POST") as result:
                card.get_by_role("button",name="确认批准需求").click()
            assert result.value.json()["review_state"]=="approved"
            expect(card.get_by_text("已批准",exact=True)).to_be_visible()
            card.get_by_role("button",name="查看版本历史").click()
            expect(card.get_by_role("heading",name="不可变规则版本历史")).to_be_visible()
            # Explicit exact requirement link is carried into the real case.
            card.get_by_role("button",name="创建关联用例草稿").click()
            dialog=page.get_by_role("dialog",name="创建用例草稿")
            expect(dialog.get_by_label(re.compile("需求引用"))).to_have_value(req["reference"])
            expect(dialog.get_by_label("关联已批准的需求版本")).to_have_value("")
            dialog.get_by_label(re.compile("独立预期来源")).fill("合成规格：3×1250 + 2×875 = 5500 分")
            dialog.get_by_label("断言类型").select_option("money_cents")
            dialog.get_by_label("断言目标 test_id").fill("dashboard-total")
            dialog.get_by_label(re.compile("预期值")).fill("5500")
            with page.expect_response(lambda r:r.url.endswith("/api/v2/cases") and r.request.method=="POST") as result:
                dialog.get_by_role("button",name="保存草稿").click()
            case=result.value.json()
            assert result.value.status==201 and case["requirement_refs"]==[req["reference"]],case
            page.get_by_role("button",name="人工批准",exact=True).click()
            dialog=page.get_by_role("dialog",name="人工审核用例")
            dialog.get_by_role("checkbox").check()
            with page.expect_response(lambda r:r.url.endswith("/approve") and r.request.method=="POST") as result:
                dialog.get_by_role("button",name="确认批准").click()
            assert result.value.status==200,result.value.text()
            run=execute(page,base,"PASS")
            run_id=run["run_id"]
            # Timeline is obtained from the backend, not rendered mock data.
            page.get_by_role("button",name="加载运行时证据",exact=True).click()
            trace=page.request.get(base+"/api/v2/runs/"+run_id+"/trace").json()
            links=page.request.get(base+"/api/v2/runs/"+run_id+"/trace-links").json()
            assert trace["events"] and trace["revision"]==revision,trace
            expect(page.get_by_text(re.compile(rf"^{len(trace['events'])} 条已核验事件"))).to_be_visible()
            trace_region=page.get_by_role("region",name="真实运行时追踪")
            expect(trace_region.get_by_text("实际执行",exact=False)).to_be_visible()
            assert trace["events"]==sorted(trace["events"],key=lambda e:e["seq"])
            event=next((e for e in trace["events"] if any(l["event_id"]==e["event_id"] for l in links["links"])),trace["events"][0])
            trace_region.get_by_label("按用例筛选追踪").select_option(event["case_id"])
            trace_region.get_by_label("按事件类型筛选").select_option(event["kind"])
            trace_region.get_by_role("button",name=re.compile(rf"^#{event['seq']} ·")).click()
            expect(trace_region.get_by_role("link",name="查看本轮原始可核验证据")).to_be_visible()
            selected=next((l for l in links["links"] if l["event_id"]==event["event_id"]),None)
            if selected:
                trace_region.locator("button.v2-link-button").filter(has_text=selected["path"]).first.click()
                expect(trace_region.locator(".v2-code-view code").first).to_be_visible()
            page.set_viewport_size({"width":390,"height":844})
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth"),"trace narrow screen overflow"
            screenshot(page,"runtime-trace")
            page.set_viewport_size({"width":1440,"height":900})
            page.get_by_role("button",name="05 业务规则与覆盖").click()
            coverage=page.request.get(root+"/coverage",params={"revision":revision,"run_id":run_id}).json()
            assert coverage["counts"]=={"approved_total":1,"mapped_total":1,"PASS":1,"FAIL":0,"NOT_TESTED":0,"UNKNOWN":0},coverage
            region=page.get_by_role("region",name="需求覆盖率")
            expect(region.get_by_text("已映射用例均有可核验通过证据",exact=False)).to_be_visible()
            expect(region.get_by_role("link",name=re.compile("核验证据")).first).to_be_visible()
            region.get_by_label("选择覆盖证据运行").select_option("")
            expect(region.get_by_text("尚未选择运行",exact=False).first).to_be_visible()
            region.get_by_label("选择覆盖证据运行").select_option(run_id)
            # Editing a fixed rule preserves the approved earlier version;
            # unresolved conflict may never silently become approved.
            card=page.locator("article").filter(has=page.get_by_role("heading",name="独立订单金额规则"))
            card.get_by_role("button",name="创建新规则版本").click()
            page.get_by_label("未决冲突（每行一项）").fill("新折扣流程未确认")
            with page.expect_response(lambda r:r.url.endswith("/revisions") and r.request.method=="POST") as result:
                page.get_by_role("button",name="保存需求草稿").click()
            assert result.value.status==201 and result.value.json()["requirement_version"]==2,result.value.text()
            expect(card.get_by_text("未决冲突与未知（禁止批准）")).to_be_visible()
            expect(card.get_by_role("button",name="审核此固定版本")).to_be_disabled()
            expect(card.get_by_text("仍在使用已批准旧版本",exact=False)).to_be_visible()
            page.set_viewport_size({"width":390,"height":844})
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth"),"knowledge narrow screen overflow"
            screenshot(page,"runtime-knowledge")
            page.set_viewport_size({"width":1440,"height":900})
            # Agent UI intentionally creates no unclaimable job.
            page.get_by_role("button",name="04 AI",exact=True).click()
            page.get_by_role("button",name="独立子智能体工单（人工调度）").click()
            expect(page.get_by_role("heading",name="GPT-6.2 Sol 子智能体工单")).to_be_visible()
            expect(page.get_by_text("授权本项目",exact=True)).to_be_visible()
            page.get_by_role("checkbox",name=re.compile("我允许本项目")).check()
            page.get_by_role("button",name="授权本项目").click()
            expect(page.get_by_role("button",name="撤销本项目分析授权")).to_be_visible()
            page.get_by_label("分析任务").select_option("T1")
            page.get_by_label(re.compile("需求原文")).fill("独立合成需求：订单金额按数量乘单价求和。")
            with page.expect_response(lambda r:r.url.endswith("/analysis/agent/preview") and r.request.method=="POST") as reply:
                page.get_by_role("button",name="预览将发送的输入").click()
            assert reply.value.status==200,reply.value.text()
            first=reply.value.json()
            assert first["status"]=="consent_required" and first["automatic_cloud_call"] is False,first
            verify=page.get_by_role("button",name="核验本次同意与工单预览")
            expect(verify).to_be_disabled()
            page.get_by_role("checkbox",name=re.compile("我已查看上述输入")).check()
            with page.expect_response(lambda r:r.url.endswith("/analysis/agent/preview") and r.request.method=="POST") as reply:
                verify.click()
            assert reply.value.json()["status"]=="ready"
            expect(page.get_by_text("本次预览已核验；尚未创建工单，未调用模型。")).to_be_visible()
            with page.expect_download() as downloaded:
                page.get_by_role("button",name="下载本次工单请求 JSON").click()
            task=json.loads(Path(downloaded.value.path()).read_text())
            assert task["project_id"]==project_id and task["preview_digest"]==first["preview_digest"] and task["cloud_consent"] is True and task["provider"]=="sol_agent"
            assert not {"claim_capability","lease_capability"}&task.keys()
            jobs_url=base+"/api/v2/analysis/agent/jobs"
            assert page.request.get(jobs_url,params={"project_id":project_id}).json()==[]
            # Simulate trusted local API operator creating (not executing)
            # the actual exported consent request; no token leaves this test.
            create=page.request.post(jobs_url,data=task)
            assert create.status==202,create.text()
            job=create.json()
            assert job["status"]=="queued" and job["platform_model_calls"]==0
            page.get_by_role("button",name="刷新分析任务").click()
            expect(page.get_by_text("子智能体工单 · 平台未调用模型",exact=False)).to_be_visible()
            expect(page.get_by_text("尚无已接收的外部结果",exact=False)).to_be_visible()
            assert not page.get_by_text(job["claim_capability"],exact=False).count()
            page.get_by_role("button",name="取消分析").click()
            expect(page.get_by_text("已取消",exact=False).first).to_be_visible()
            stored=page.request.get(jobs_url+"/"+job["job_id"]).json()
            assert stored["status"]=="cancelled" and stored["platform_model_calls"]==0 and "claim_capability" not in stored
            page.get_by_label("分析任务").select_option("T5")
            trace_opt=page.get_by_role("checkbox",name=re.compile("附带最小已核验运行时摘要"))
            expect(trace_opt).not_to_be_checked()
            trace_opt.check()
            with page.expect_response(lambda r:r.url.endswith("/analysis/agent/preview") and r.request.method=="POST") as reply:
                page.get_by_role("button",name="预览将发送的输入").click()
            assert reply.value.status==200,reply.value.text()
            assert reply.value.request.post_data_json["include_runtime_trace"] is True
            trace_preview=reply.value.json()
            assert "trace_status" in trace_preview,trace_preview
            expect(page.get_by_role("heading",name="运行时摘要的实际预览状态")).to_be_visible()
            assert page.request.get(jobs_url,params={"project_id":project_id}).json()[0]["status"]=="cancelled"
            page.get_by_role("button",name="返回本地 / CLI 分析").click()
            expect(page.get_by_role("heading",name="本地 AI 分析")).to_be_visible()
            assert not errors,errors
        except BaseException:
            screenshot(page,"runtime-ui-failure")
            print("Page errors:",errors)
            raise
        finally:
            browser.close()


def main():
    with tempfile.TemporaryDirectory(prefix="shipready-runtime-ui-") as data:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            port=sock.getsockname()[1]
        base=f"http://127.0.0.1:{port}"
        env={**os.environ,"SHIPREADY_DATA_DIR":data,"SHIPREADY_REQUIRE_BROWSER":"1","PYTHONDONTWRITEBYTECODE":"1","SHIPREADY_SOL_AGENT_ENABLED":"1","SHIPREADY_API_BASE_URL":"","SHIPREADY_API_KEY":"","SHIPREADY_MODEL":""}
        with (Path(data)/"server.log").open("wb") as log:
            server=subprocess.Popen([sys.executable,"-m","uvicorn","shipready.api:app","--host","127.0.0.1","--port",str(port)],cwd=ROOT,env=env,stdout=log,stderr=subprocess.STDOUT)
            try:
                for _ in range(200):
                    try:
                        with urlopen(base+"/api/health",timeout=1) as response:
                            if response.status==200:break
                    except (URLError,TimeoutError):time.sleep(.1)
                else:raise RuntimeError("Server not ready")
                exercise(base)
            finally:
                server.terminate()
                try:server.wait(timeout=10)
                except subprocess.TimeoutExpired:server.kill();server.wait()
    print("Runtime UI smoke passed: versioned oracle, exact case reference, real trace/filter/evidence, coverage, stale conflict, explicit consent/download, truthful queued/cancelled job, mobile, no JS errors, zero cloud model calls.")


if __name__=="__main__":
    main()
