"""Real HTTP inventory + service-reported trace UI smoke, no external models.

Both servers are local synthetic test services with random loopback ports and
independent store. Chromium is sandboxed. SDK on the fixture is explicit.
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
from v2_browser_smoke import ROOT, screenshot


def fixture(port):
    # Import from repo without importing or executing an uploaded application.
    sys.path.insert(0,str(ROOT))
    from fastapi import FastAPI, Request, Response
    from shipready.backend_trace_sdk import BackendTraceMiddleware, DEFAULT_GENERIC_SPANS, span
    import uvicorn
    app=FastAPI()
    app.add_middleware(BackendTraceMiddleware,allowed_spans={**DEFAULT_GENERIC_SPANS,"orders.lookup":"service"})
    @app.get("/items/42")
    async def items():
        with span("http.handler",kind="handler"):
            with span("orders.lookup"):
                return {"ok":True}
    @app.get("/error")
    async def bad_status():
        with span("http.handler",kind="handler"):
            return Response(status_code=503)
    @app.get("/many")
    async def many():
        with span("http.handler",kind="handler"):
            for _ in range(40):
                with span("orders.lookup"):
                    pass
        return {"ok":True}
    plain=FastAPI()
    audit=[]
    @plain.get("/missing")
    async def missing():
        return {"ok":True}
    @plain.get("/bad")
    async def bad(request:Request):
        return Response(content="synthetic",headers={"X-ShipReady-Trace":"invalid!"} if request.headers.get("X-ShipReady-Trace-Request") else {})
    @plain.get("/audit")
    async def get_audit():
        return {"records":audit}
    async def router(scope,receive,send):
        if scope["type"]=="http":
            path=scope["path"]
            if path!="/audit":
                audit.append({"path":path,"correlation_present":any(k.lower()==b"x-shipready-trace-request" for k,_ in scope.get("headers",[]))})
            target=plain if path in ("/missing","/bad","/audit") else app
        else:
            target=app
        await target(scope,receive,send)
    uvicorn.run(router,host="127.0.0.1",port=port,log_level="warning")


def import_service(page,host,name,enabled):
    page.get_by_role("button",name="导入多文件项目",exact=True).click()
    dlg=page.get_by_role("dialog",name="导入多文件项目")
    dlg.get_by_label("项目名称").fill(name)
    dlg.get_by_label("项目模式").select_option("service")
    dlg.get_by_label("服务地址").fill(host)
    dlg.get_by_role("checkbox",name=re.compile("我有权测试此本地服务")).check()
    backend=dlg.get_by_role("checkbox",name=re.compile("我有权允许此回环服务使用后端追踪协议"))
    expect(backend).not_to_be_checked()
    if enabled:backend.check()
    dlg.get_by_role("checkbox",name=re.compile("确认本次选择")).check()
    with page.expect_response(lambda r:r.url.endswith("/projects/import") and r.request.method=="POST") as reply:
        dlg.get_by_role("button",name="导入项目",exact=True).click()
    assert reply.value.status==201,reply.value.text()
    result=reply.value.json()
    assert result["service"]["backend_trace_authorized"] is enabled
    expect(page.get_by_role("heading",name=name,exact=True)).to_be_visible()
    return result


def approve_case_ui(page):
    page.get_by_role("button",name="人工批准",exact=True).click()
    dlg=page.get_by_role("dialog",name="人工审核用例")
    dlg.get_by_role("checkbox").check()
    with page.expect_response(lambda r:r.url.endswith("/approve") and r.request.method=="POST") as reply:
        dlg.get_by_role("button",name="确认批准").click()
    assert reply.value.status==200,reply.value.text()


def create_case(page,base,p,paths,enabled=True):
    body={"project_id":p["project_id"],"title":"其他实际HTTP观测","preconditions":["合成测试"],
          "requirement_refs":["合成规格"],"steps":[{"step_id":"s"+str(i+1),"action":"api","method":"GET","path":path} for i,path in enumerate(paths)],
          "assertions":[{"assertion_id":"a1","kind":"api_status","step_id":"s"+str(len(paths)),"expected":200}],
          "oracle_source":"合成测试规格：最后一个接口响应 200。","cleanup":"隔离合成服务"}
    if enabled:body["trace_policy"]={"synthetic":True,"backend_trace":True,"backend_trace_names":["orders.lookup"]}
    result=page.request.post(base+"/api/v2/cases",data=body)
    assert result.status==201,result.text()
    case=result.json()
    approved=page.request.post(base+"/api/v2/cases/"+case["case_id"]+"/approve",data={"case_version":case["case_version"]})
    assert approved.status==200,approved.text()
    return case


def run_ui(page,base,count):
    page.get_by_role("button",name="03 执行与复核").click()
    page.get_by_role("button",name=re.compile("^全选已批准")).click()
    with page.expect_response(lambda r:r.url.endswith("/api/v2/runs") and r.request.method=="POST") as reply:
        page.get_by_role("button",name=f"运行 {count} 个用例",exact=True).click()
    assert reply.value.status==202,reply.value.text()
    rid=reply.value.json()["run_id"]
    expect(page.get_by_role("link",name="HTML 报告",exact=True)).to_be_visible(timeout=90000)
    return rid


def exercise(base,host):
    errors=[]
    with sync_playwright() as pw:
        browser=pw.chromium.launch(executable_path=os.environ["SHIPREADY_CHROMIUM_EXECUTABLE"],chromium_sandbox=True,args=["--disable-dev-shm-usage"])
        page=browser.new_page(viewport={"width":1440,"height":900})
        page.on("pageerror",lambda e:errors.append(str(e)))
        try:
            page.goto(base)
            page.get_by_role("button",name="升级工作台").click()
            p=import_service(page,host,"后端观测与接口覆盖合成",True)
            pid,rev=p["project_id"],p["revision"]
            knowledge=base+"/api/v2/knowledge/projects/"+pid
            page.get_by_role("button",name="登记接口目录与覆盖",exact=True).click()
            # Local OpenAPI document, not a URL fetch; independent untested endpoint.
            page.get_by_role("button",name="登记接口目录",exact=True).click()
            page.get_by_label("接口文档出处").fill("本地OpenAPI合成目录")
            page.get_by_label("登记接口方式").select_option("openapi")
            document={"openapi":"3.0.0","info":{"title":"Synthetic","version":"1"},"paths":{"/unused":{"get":{"operationId":"unused"}}}}
            page.get_by_label("OpenAPI JSON 原文").fill(json.dumps(document))
            with page.expect_response(lambda r:r.url.endswith("/api-inventory/import") and r.request.method=="POST") as reply:
                page.get_by_role("button",name="保存接口目录草稿").click()
            assert reply.value.status==201,reply.value.text()
            imported=reply.value.json()
            assert imported["review_state"]=="draft" and imported["entries"][0]["path_template"]=="/unused"
            card=page.locator("article").filter(has=page.get_by_role("heading",name="本地OpenAPI合成目录",exact=True))
            card.get_by_role("button",name="审核接口目录固定版本").click()
            expect(card.get_by_role("button",name="确认批准接口目录")).to_be_disabled()
            card.get_by_role("checkbox").check()
            with page.expect_response(lambda r:r.url.endswith("/approve") and r.request.method=="POST") as reply:
                card.get_by_role("button",name="确认批准接口目录").click()
            assert reply.value.status==200,reply.value.text()
            # Manual inventory uses explicit methods and templates, not real requests.
            page.get_by_role("button",name="登记接口目录",exact=True).click()
            page.get_by_label("接口文档出处").fill("合成手工接口清单")
            paths=["/items/{item}","/error","/missing","/bad","/many"]
            for i,path in enumerate(paths):
                if i:page.get_by_role("button",name="添加接口",exact=True).click()
                page.get_by_label("接口路径模板").nth(i).fill(path)
            with page.expect_response(lambda r:r.url.endswith("/api-inventory") and r.request.method=="POST") as reply:
                page.get_by_role("button",name="保存接口目录草稿").click()
            assert reply.value.status==201,reply.value.text()
            draft=reply.value.json()
            assert len(draft["entries"])==5
            card=page.locator("article").filter(has=page.get_by_role("heading",name="合成手工接口清单",exact=True))
            card.get_by_role("button",name="审核接口目录固定版本").click()
            card.get_by_role("checkbox").check()
            card.get_by_role("button",name="确认批准接口目录").click()
            expect(card.get_by_text("已批准",exact=True)).to_be_visible()
            card.get_by_role("button",name="查看目录历史").click()
            expect(card.get_by_role("heading",name="目录版本历史")).to_be_visible()
            before=page.request.get(knowledge+"/api-coverage",params={"revision":rev}).json()
            assert before["counts"]["approved_total"]==6 and before["counts"]["UNKNOWN"]==6,before
            # No test request can be caused by catalog registration or approval.
            assert page.request.get(host+"/audit").json()["records"]==[]
            page.get_by_role("button",name="02 用例与审核").click()
            page.get_by_role("button",name="创建用例草稿",exact=True).click()
            dlg=page.get_by_role("dialog",name="创建用例草稿")
            dlg.get_by_label("用例标题").fill("服务自报批准用例")
            dlg.get_by_label(re.compile("需求引用")).fill("合成规格")
            dlg.get_by_label(re.compile("独立预期来源")).fill("合成规格：接口响应状态应为 200。")
            toggle=dlg.get_by_role("checkbox",name="允许此用例接收后端服务自报标签")
            expect(toggle).not_to_be_checked()
            toggle.check()
            dlg.get_by_label(re.compile("额外已授权后端标签")).fill("orders.lookup")
            dlg.get_by_label("步骤动作").select_option("api")
            dlg.get_by_label("登记目标内路径").fill("/items/42")
            dlg.get_by_label("断言类型").select_option("api_status")
            dlg.get_by_label(re.compile("预期值")).fill("200")
            with page.expect_response(lambda r:r.url.endswith("/api/v2/cases") and r.request.method=="POST") as reply:
                dlg.get_by_role("button",name="保存草稿").click()
            assert reply.value.status==201,reply.value.text()
            case=reply.value.json()
            assert case["trace_policy"]["backend_trace"] is True and case["trace_policy"]["backend_trace_names"]==["orders.lookup"]
            approve_case_ui(page)
            second=create_case(page,base,p,["/error","/missing","/bad","/many"])
            page.reload()
            expect(page.get_by_role("heading",name="后端观测与接口覆盖合成",exact=True)).to_be_visible()
            rid=run_ui(page,base,2)
            trace=page.request.get(base+"/api/v2/runs/"+rid+"/trace").json()
            rows=[e for e in trace["events"] if e["kind"]=="backend_span"]
            assert rows and all(r["basis"]=="service_reported" for r in rows)
            child=next(r for r in rows if r["name"]=="orders.lookup" and r.get("parent_id"))
            assert child["request_id"] and child["start_offset_ms"]<=child["end_offset_ms"]
            assert any(e["kind"]=="backend_trace_invalid" for e in trace["events"])
            assert any(e["kind"]=="backend_trace_missing" for e in trace["events"])
            assert any(e.get("service_truncated") for e in trace["events"])
            page.get_by_role("button",name="加载运行时证据",exact=True).click()
            trace_ui=page.get_by_role("region",name="真实运行时追踪")
            expect(trace_ui.get_by_role("region",name="后端服务自报观测状态")).to_be_visible()
            expect(trace_ui.get_by_text("被测服务报告片段已截断",exact=False)).to_be_visible()
            trace_ui.get_by_label("按事件类型筛选").select_option("backend_span")
            trace_ui.get_by_role("button",name=re.compile(rf"^#{child['seq']} ·")).click()
            expect(trace_ui.get_by_role("heading",name="服务自报片段详情")).to_be_visible()
            expect(trace_ui.get_by_text("服务自报（service_reported），不证明源码实际执行或独立数据库事务。")).to_be_visible()
            expect(trace_ui.get_by_text(child["parent_id"],exact=False).first).to_be_visible()
            expect(trace_ui.get_by_role("heading",name="同一真实请求的已记录事件")).to_be_visible()
            page.set_viewport_size({"width":390,"height":844})
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth"),"backend trace mobile overflow"
            screenshot(page,"backend-trace-real")
            page.set_viewport_size({"width":1440,"height":900})
            page.get_by_role("button",name="06 接口目录与覆盖").click()
            observed=page.request.get(knowledge+"/api-coverage",params={"revision":rev,"run_id":rid}).json()
            assert observed["counts"]["approved_total"]==6,observed
            statuses={e["path_template"]:e["status"] for e in observed["rows"]}
            assert statuses["/items/{item}"]=="OBSERVED_HTTP_SUCCESS" and statuses["/error"]=="OBSERVED_HTTP_ERROR",observed
            assert statuses["/unused"] in {"NOT_TESTED","UNKNOWN"},observed
            coverage_ui=page.get_by_role("region",name="API HTTP 观测覆盖")
            expect(coverage_ui.get_by_text("已核验实际 HTTP 2xx 响应完成",exact=False).first).to_be_visible()
            expect(coverage_ui.get_by_text("已核验实际 HTTP 非 2xx 响应完成",exact=False)).to_be_visible()
            expect(coverage_ui.get_by_role("link",name=re.compile("追踪证据")).first).to_be_visible()
            coverage_ui.get_by_label("选择接口覆盖证据运行").select_option("")
            expect(coverage_ui.get_by_text("尚未选择运行",exact=False).first).to_be_visible()
            coverage_ui.get_by_label("选择接口覆盖证据运行").select_option(rid)
            page.set_viewport_size({"width":390,"height":844})
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth"),"API coverage mobile overflow"
            screenshot(page,"backend-api-coverage-real")
            page.set_viewport_size({"width":1440,"height":900})
            # A new catalog draft must not replace the approved denominator.
            card=page.locator("article").filter(has=page.get_by_role("heading",name="合成手工接口清单",exact=True))
            card.get_by_role("button",name="创建目录新版本").click()
            page.get_by_label("接口文档出处").fill("合成手工接口清单修订草稿")
            page.get_by_role("button",name="添加接口",exact=True).click()
            page.get_by_label("接口路径模板").nth(5).fill("/new")
            with page.expect_response(lambda r:r.url.endswith("/api-inventory") and r.request.method=="POST") as reply:
                page.get_by_role("button",name="保存接口目录草稿").click()
            assert reply.value.status==201 and reply.value.json()["version"]==2,reply.value.text()
            expect(page.get_by_text("仍以人工批准旧版本 v1 为分母。",exact=True)).to_be_visible()
            assert page.request.get(knowledge+"/api-coverage",params={"revision":rev,"run_id":rid}).json()["counts"]["approved_total"]==6
            # Same service, different project and default false registration. A
            # case opt-in alone must not send the correlation protocol header.
            q=import_service(page,host,"默认后端协议关闭",False)
            create_case(page,base,q,["/items/42"],True)
            page.reload()
            # Explicit project selection after reload prevents cross-project evidence.
            page.get_by_role("navigation",name="选择升级版项目").get_by_role("button",name=re.compile("默认后端协议关闭")).click()
            expect(page.get_by_role("heading",name="默认后端协议关闭",exact=True)).to_be_visible()
            rid2=run_ui(page,base,1)
            tr2=page.request.get(base+"/api/v2/runs/"+rid2+"/trace").json()
            assert not any(e["kind"].startswith("backend_") for e in tr2["events"]),tr2
            audit=page.request.get(host+"/audit").json()["records"]
            items=[a for a in audit if a["path"]=="/items/42"]
            assert items and items[0]["correlation_present"] is True and items[-1]["correlation_present"] is False,audit
            page.get_by_role("button",name="06 接口目录与覆盖").click()
            expect(page.get_by_text("尚无登记接口目录。",exact=True)).to_be_visible()
            assert not page.get_by_text("合成手工接口清单",exact=True).count()
            assert not errors,errors
        except BaseException:
            screenshot(page,"backend-ui-failure")
            print("Page errors:",errors)
            raise
        finally:
            browser.close()


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        return sock.getsockname()[1]


def wait_ready(url):
    for _ in range(200):
        try:
            with urlopen(url,timeout=1) as res:
                if res.status==200:return
        except (URLError,TimeoutError):
            time.sleep(.1)
    raise RuntimeError("local service not ready")


def main():
    with tempfile.TemporaryDirectory(prefix="shipready-backend-ui-") as data:
        server_port,fixture_port=port(),port()
        base,host=f"http://127.0.0.1:{server_port}",f"http://127.0.0.1:{fixture_port}"
        env={**os.environ,"SHIPREADY_DATA_DIR":data,"SHIPREADY_REQUIRE_BROWSER":"1","PYTHONDONTWRITEBYTECODE":"1","SHIPREADY_API_BASE_URL":"","SHIPREADY_API_KEY":"","SHIPREADY_MODEL":"","SHIPREADY_SOL_AGENT_ENABLED":"0"}
        processes=[]
        with (Path(data)/"servers.log").open("wb") as log:
            try:
                processes.append(subprocess.Popen([sys.executable,__file__,"--fixture",str(fixture_port)],cwd=ROOT,env=env,stdout=log,stderr=subprocess.STDOUT))
                processes.append(subprocess.Popen([sys.executable,"-m","uvicorn","shipready.api:app","--host","127.0.0.1","--port",str(server_port)],cwd=ROOT,env=env,stdout=log,stderr=subprocess.STDOUT))
                wait_ready(base+"/api/health");wait_ready(host+"/audit")
                exercise(base,host)
            finally:
                for process in processes:
                    process.terminate()
                    try:process.wait(timeout=8)
                    except subprocess.TimeoutExpired:process.kill();process.wait()
    print("Backend coverage UI smoke passed: approved manual+OpenAPI inventory, actual HTTP success/error evidence, service SDK spans/parent/request association, missing/invalid/truncated, dual opt-in, project isolation, narrow screen, no JS errors, zero model calls.")


if __name__=="__main__":
    if len(sys.argv)>2 and sys.argv[1]=="--fixture":
        fixture(int(sys.argv[2]))
    else:
        main()
