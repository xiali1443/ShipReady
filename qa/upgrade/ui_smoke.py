"""Independent actual upgraded workbench UI smoke. No model calls or public sites."""
from __future__ import annotations
import asyncio, argparse, json, os, re, socket, tempfile, zipfile
from pathlib import Path
from urllib.parse import urlsplit
import uvicorn
from playwright.async_api import async_playwright, expect
from shipready.api import create_app
from qa.upgrade.scenarios import PUBLIC, files, case_definitions

async def validate(out: Path):
    data=Path(tempfile.mkdtemp(prefix="shipready-qa-ui-data-"))
    os.environ["SHIPREADY_DATA_DIR"]=str(data); os.environ["SHIPREADY_LIVE_ENABLED"]="0"
    out.mkdir(parents=True,exist_ok=False)
    sock=socket.socket(socket.AF_INET,socket.SOCK_STREAM); sock.bind(("127.0.0.1",0)); sock.listen(128)
    port=sock.getsockname()[1]; origin=f"http://127.0.0.1:{port}"
    server=uvicorn.Server(uvicorn.Config(create_app(data_dir=data),log_level="error",access_log=False))
    server_task=asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        if server_task.done(): await server_task; raise RuntimeError("Isolated HTTP backend did not start")
        await asyncio.sleep(.05)
    results=[]; calls=[]; errors=[]; viewport={"width":1440,"height":960}
    def result(name,**fields):
        results.append({"step":name,"status":"PASS",**fields}); print(name,fields,flush=True)
    try:
        async with async_playwright() as pw:
            browser=await pw.chromium.launch(executable_path=os.environ["SHIPREADY_CHROMIUM_EXECUTABLE"],chromium_sandbox=True)
            ctx=await browser.new_context(viewport=viewport,accept_downloads=True)
            async def route(r):
                u=urlsplit(r.request.url)
                if u.scheme=="http" and u.netloc==urlsplit(origin).netloc: await r.continue_()
                else: await r.abort()
            await ctx.route("**/*",route)
            page=await ctx.new_page(); page.set_default_timeout(10000); page.on("pageerror",lambda error:errors.append(str(error)))
            page.on("request",lambda request:calls.append({"method":request.method,"path":urlsplit(request.url).path}))
            try:
                await page.goto(origin+"/",wait_until="domcontentloaded")
                await expect(page.get_by_role("button",name="升级工作台",exact=True)).to_be_visible()
                await page.get_by_role("button",name="升级工作台",exact=True).click()
                await expect(page.get_by_role("button",name="经典工作台",exact=True)).to_be_visible()
                result("classic entry -> upgrade")
                async def import_dir():
                    await page.get_by_role("button",name="导入多文件项目",exact=True).click()
                    dialog=page.locator("dialog[open]")
                    await dialog.get_by_test_id("v2-directory").set_input_files(str(PUBLIC/"A"))
                    await dialog.get_by_label("项目名称").fill("QA synthetic order directory")
                    await dialog.get_by_role("checkbox").check()
                    async with page.expect_response(lambda r:r.request.method=="POST" and r.url.endswith("/api/v2/projects/import")) as event:
                        await dialog.get_by_role("button",name="导入项目",exact=True).click()
                    response=await event.value; assert response.status==201,await response.text(); d=await response.json()
                    await expect(page.get_by_role("heading",name="QA synthetic order directory",exact=True)).to_be_visible(timeout=10000)
                    result("directory import",files=len(d["files"]),revision=d["revision"]); assert len(d["files"])==7
                    return d
                a=await import_dir(); pid=a["project_id"]
                await page.screenshot(path=out/"01-project.png",full_page=True)
                await page.get_by_role("button",name="下一步：用例与审核").click()
                await page.get_by_role("button",name="批量导入 JSON",exact=True).click()
                dialog=page.locator("dialog[open]")
                defs=case_definitions(pid)
                await dialog.get_by_label("批量用例 JSON").fill(json.dumps([defs["dashboard"],defs["preview"]],ensure_ascii=False))
                async with page.expect_response(lambda r:r.request.method=="POST" and r.url.endswith("/api/v2/cases/import")) as event:
                    await dialog.get_by_role("button",name="保存批量草稿").click()
                response=await event.value; assert response.status==201,await response.text()
                await expect(page.get_by_role("button",name="人工批准",exact=True)).to_have_count(2)
                for i in range(2):
                    await page.get_by_role("button",name="人工批准",exact=True).first.click()
                    dialog=page.locator("dialog[open]")
                    await expect(dialog.get_by_role("button",name="确认批准",exact=True)).to_be_disabled()
                    await dialog.get_by_role("checkbox").check()
                    await dialog.get_by_role("button",name="确认批准",exact=True).click()
                    await expect(dialog).to_have_count(0)
                    await expect(page.get_by_role("button",name="人工批准",exact=True)).to_have_count(1-i)
                result("bulk draft and explicit human approval",cases=2)
                await page.screenshot(path=out/"02-approved.png",full_page=True)
                async def run_selected(expected):
                    await page.get_by_role("button",name="03 执行与复核",exact=True).click()
                    await page.get_by_role("button",name="全选已批准（最多 30）").click()
                    async with page.expect_response(lambda r:r.request.method=="POST" and r.url.endswith("/api/v2/runs")) as event:
                        await page.get_by_role("button",name="运行 2 个用例",exact=True).click()
                    response=await event.value; assert response.status==202,await response.text(); payload=await response.json()
                    await expect(page.get_by_role("heading",name=re.compile("本轮功能验收.*"+expected))).to_be_visible(timeout=60000)
                    result("actual UI run",run_id=payload["run_id"],expected=expected)
                    return payload["run_id"]
                ra=await run_selected("通过")
                async def append_zip(variant):
                    archive=out/f"fixture-{variant}.zip"
                    with zipfile.ZipFile(archive,"w") as z:
                        for path,content in files(variant).items(): z.writestr(path,content)
                    await page.get_by_role("button",name="添加新版本",exact=True).click()
                    dialog=page.locator("dialog[open]")
                    await dialog.get_by_role("button",name="ZIP 压缩包",exact=True).click()
                    await dialog.get_by_test_id("v2-zip").set_input_files(str(archive))
                    await dialog.get_by_role("checkbox").check()
                    async with page.expect_response(lambda r:r.request.method=="POST" and r.url.endswith(f"/api/v2/projects/{pid}/revisions")) as event:
                        await dialog.get_by_role("button",name="保存新版本",exact=True).click()
                    response=await event.value; assert response.status==201,await response.text(); rev=await response.json()
                    await expect(page.get_by_role("heading",name="QA synthetic order directory",exact=True)).to_be_visible(timeout=10000)
                    result("ZIP append",variant=variant,revision=rev["revision"],parent=rev["parent_revision"])
                    return rev
                b=await append_zip("B"); assert b["parent_revision"]==a["revision"]
                await page.get_by_role("button",name="与父版本比较文件差异").click()
                await expect(page.get_by_text("src/math.js",exact=True)).to_be_visible(timeout=10000)
                rb=await run_selected("失败")
                await expect(page.get_by_text("¥55.00（5500 分）",exact=True)).to_be_visible()
                await expect(page.get_by_text("¥21.25（2125 分）",exact=True)).to_be_visible()
                await expect(page.get_by_text("¥-33.75（-3375 分）",exact=True)).to_be_visible()
                await expect(page.get_by_role("img",name="本轮验收浏览器实测截图")).to_be_visible(timeout=10000)
                await page.get_by_role("button",name="放大实测截图",exact=True).click()
                await expect(page.get_by_role("dialog",name="实测截图放大")).to_be_visible()
                await page.screenshot(path=out/"03-failure-lightbox.png")
                await page.get_by_role("dialog",name="实测截图放大").get_by_role("button",name="关闭").click()
                async def diagnostics():
                    await page.get_by_role("button",name="加载定位与影响").click()
                    ref=page.locator("button.v2-link-button").filter(has_text="calculateTotal · src/math.js:").first
                    await expect(ref).to_be_visible(timeout=10000); await ref.click()
                    await expect(page.locator(".v2-code-view").get_by_text("sum + order.cents",exact=False)).to_be_visible(timeout=10000)
                    await expect(page.get_by_role("heading",name="创建关联用例复测")).to_be_visible()
                await diagnostics()
                await page.screenshot(path=out/"04-code-impact.png",full_page=True)
                await page.get_by_label("基准运行").select_option(ra)
                await page.get_by_role("button",name="比较同一验收规则").click()
                await expect(page.get_by_text("回归：2",exact=True)).to_be_visible(timeout=10000)
                result("B evidence, source, impact and comparison",B=rb)
                # Model remains disabled. Reproduce the prior Windows timing race
                # using actual local HTTP, not a fabricated response: the initial
                # authorization GET is held while the operator opens analysis.
                auth_seen=asyncio.Event(); auth_release=asyncio.Event()
                async def slow_authorization(route):
                    if route.request.method=="GET":
                        auth_seen.set()
                        await auth_release.wait()
                    await route.fallback()
                await page.route("**/analysis-authorization",slow_authorization)
                try:
                    await page.get_by_role("button",name="本地 AI 分析",exact=True).click()
                    await asyncio.wait_for(auth_seen.wait(),timeout=10)
                    preview_button=page.locator("section.v2-subpanel").filter(has=page.get_by_role("heading",name="生成分析预览")).get_by_role("button").first
                    await expect(preview_button).to_be_disabled(timeout=5000)
                    assert not any(x["method"]=="POST" and x["path"]=="/api/v2/analysis/preview" for x in calls)
                finally:
                    auth_release.set()
                await expect(page.get_by_role("button",name="预览将发送的输入")).to_be_enabled(timeout=10000)
                await page.unroute("**/analysis-authorization",slow_authorization)
                await expect(page.get_by_role("button",name="授权本项目",exact=True)).to_be_disabled()
                await page.get_by_label("分析任务").select_option("T3")
                await page.get_by_label("已证实失败的用例").select_option(index=1)
                # Hold a genuine preview POST, change its case selection and let
                # the request finish. The old result must not cross selection
                # boundaries; a fresh preview must remain available.
                post_seen=asyncio.Event(); post_release=asyncio.Event()
                async def slow_preview(route):
                    if route.request.method=="POST":
                        post_seen.set()
                        await post_release.wait()
                    await route.fallback()
                await page.route("**/api/v2/analysis/preview",slow_preview)
                try:
                    await page.get_by_role("button",name="预览将发送的输入").click()
                    await asyncio.wait_for(post_seen.wait(),timeout=10)
                    await page.get_by_label("已证实失败的用例").select_option(index=2)
                    async with page.expect_response(lambda r:r.request.method=="POST" and r.url.endswith("/api/v2/analysis/preview")) as response:
                        post_release.set()
                    old_preview=await response.value
                    assert old_preview.status==200,await old_preview.text()
                    await expect(page.get_by_role("button",name="预览将发送的输入")).to_be_enabled(timeout=10000)
                    await expect(page.get_by_role("heading",name="真实请求预览")).to_have_count(0)
                finally:
                    post_release.set()
                await page.unroute("**/api/v2/analysis/preview",slow_preview)
                result("authorization load and stale preview race")
                await page.get_by_label("已证实失败的用例").select_option(index=1)
                await page.get_by_role("button",name="预览将发送的输入").click()
                await expect(page.get_by_role("heading",name="真实请求预览")).to_be_visible(timeout=10000)
                await expect(page.get_by_role("button",name="记录受阻分析",exact=True)).to_be_disabled()
                assert not any(x["method"]=="POST" and x["path"]=="/api/v2/analysis" for x in calls)
                await page.screenshot(path=out/"05-model-offline.png",full_page=True)
                result("model offline preview and default authorization")
                c=await append_zip("C"); assert c["parent_revision"]==b["revision"]
                # Choose earlier failing run but keep selected target C; create new recommended retest.
                nav=page.get_by_role("navigation",name="升级版运行记录")
                def short(x): return x[:12]+"…"+x[-5:] if len(x)>22 else x
                await nav.get_by_role("button",name=re.compile(re.escape(short(rb)))).click()
                await expect(page.get_by_role("heading",name=re.compile("本轮功能验收.*失败"))).to_be_visible()
                await diagnostics()
                async with page.expect_response(lambda r:r.request.method=="POST" and r.url.endswith("/api/v2/runs")) as event:
                    await page.get_by_role("button",name=re.compile("启动 [1-9] 个用例复测")).click()
                response=await event.value; assert response.status==202,await response.text(); rc=(await response.json())["run_id"]
                await expect(page.get_by_role("heading",name=re.compile("本轮功能验收.*通过"))).to_be_visible(timeout=60000)
                await page.get_by_label("基准运行").select_option(rb)
                await page.get_by_role("button",name="比较同一验收规则").click()
                await expect(page.get_by_text("已修复：2",exact=True)).to_be_visible(timeout=10000)
                assert rc not in {ra,rb}
                result("C recommended retest and fixed comparison",C=rc)
                # Import a second isolated project and rapidly switch scopes; no old run may leak.
                await page.get_by_role("button",name="导入多文件项目",exact=True).click()
                dialog=page.locator("dialog[open]")
                await dialog.get_by_role("button",name="单 HTML",exact=True).click()
                single=out/"second.html"; single.write_text("<!doctype html><h1>QA independent second project</h1>",encoding="utf8")
                await dialog.get_by_test_id("v2-html").set_input_files(str(single))
                await dialog.get_by_label("项目名称").fill("QA synthetic second project")
                await dialog.get_by_role("checkbox").check()
                async with page.expect_response(lambda r:r.request.method=="POST" and r.url.endswith("/api/v2/projects/import")) as event:
                    await dialog.get_by_role("button",name="导入项目",exact=True).click()
                response=await event.value; assert response.status==201,await response.text()
                await expect(page.get_by_role("heading",name="QA synthetic second project",exact=True)).to_be_visible(timeout=10000)
                await expect(nav.get_by_role("button")).to_have_count(0)
                # Exercise the manual editor and ensure the unapproved draft is excluded.
                await page.get_by_role("button",name="02 用例与审核",exact=True).click()
                await page.get_by_role("button",name="创建用例草稿",exact=True).click()
                editor=page.locator("dialog[open]")
                await editor.get_by_label("用例标题").fill("QA manual heading draft")
                await editor.get_by_label(re.compile("需求引用")).fill("R-QA-HEAD")
                await editor.get_by_label(re.compile("独立预期来源")).fill("合成需求：独立页应包含标题")
                await editor.get_by_label("断言类型").select_option("visible")
                await editor.get_by_label("定位方式").select_option("role")
                await editor.locator("select").filter(has=page.locator("option",has_text=re.compile("^heading$"))).select_option("heading")
                await editor.get_by_label("可访问名称").fill("QA independent second project")
                await editor.get_by_role("button",name="保存草稿",exact=True).click()
                await expect(page.get_by_role("heading",name=re.compile("QA manual heading draft"))).to_be_visible(timeout=10000)
                await page.get_by_role("button",name="03 执行与复核",exact=True).click()
                await expect(page.get_by_role("button",name="运行 0 个用例",exact=True)).to_be_disabled()
                result("manual case draft stays non-executable")
                project_nav=page.get_by_role("navigation",name="选择升级版项目")
                for name in ("QA synthetic order directory","QA synthetic second project","QA synthetic order directory"):
                    await project_nav.get_by_role("button",name=re.compile(name)).click()
                await expect(page.get_by_role("heading",name="QA synthetic order directory",exact=True)).to_be_visible(timeout=10000)
                await expect(nav.get_by_role("button")).to_have_count(3,timeout=10000)
                result("rapid project scope switching, no run leakage")
                # Fast run switching and render at mobile viewport; refresh retains project history.
                await nav.get_by_role("button",name=re.compile(re.escape(short(ra)))).click()
                await nav.get_by_role("button",name=re.compile(re.escape(short(rb)))).click()
                await nav.get_by_role("button",name=re.compile(re.escape(short(rc)))).click()
                await expect(page.get_by_role("heading",name=re.compile("本轮功能验收.*通过"))).to_be_visible(timeout=10000)
                await page.set_viewport_size({"width":390,"height":844})
                await page.wait_for_timeout(200)
                assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"),await page.evaluate("[document.documentElement.scrollWidth,window.innerWidth]")
                await page.screenshot(path=out/"06-mobile.png",full_page=True)
                await page.keyboard.press("Tab"); assert await page.evaluate("document.activeElement !== document.body")
                await page.reload(wait_until="domcontentloaded")
                await expect(page.get_by_role("button",name=re.compile("QA synthetic order directory"))).to_be_visible(timeout=10000)
                result("responsive mobile, keyboard focus and durable reload")
                await page.get_by_role("button",name="经典工作台",exact=True).click()
                await expect(page.get_by_role("button",name="升级工作台",exact=True)).to_be_visible()
                assert not errors,errors
                result("legacy workspace remains isolated",page_errors=len(errors))
            except BaseException:
                await page.screenshot(path=out/"failure.png",full_page=True)
                raise
            finally:
                (out/"result.json").write_text(json.dumps({"results":results,"page_errors":errors,"requests":calls},ensure_ascii=False,indent=2),encoding="utf8")
                await ctx.close(); await browser.close()
    finally:
        server.should_exit=True; await server_task; sock.close()

if __name__=="__main__":
    parser=argparse.ArgumentParser(); parser.add_argument("--artifacts",type=Path,required=True); args=parser.parse_args()
    asyncio.run(validate(args.artifacts))
