# ShipReady v2 独立验收结果

**2026-12-26 · 06 独立 QA**。升级项目的 Windows 原版基线先实测，后经用户授权迁至云开发机继续验收。所有增量测试使用独立临时数据目录、合成项目和回环模拟服务，没有读取或改写正式 `var`、`.env`、用户历史记录或原始测试工程。未调用真实千问、未下载或替换任何模型。Chromium 使用真实沙箱（`chromium_sandbox=True`），不以关闭沙箱换取通过。

## 最终后端与独立浏览器总验收

完整 pytest：**138 passed，107 subtests passed，0 failed / error / skipped，125.30 秒**。2 条上游依赖弃用提示非功能失败。实测环境 Python 3.12.16；隔离 QA 依赖中 pytest 9.2.0；Chrome for Testing 151.0.7922.34。系统最初缺浏览器，所有对应路由正确记录 BLOCKED；后从官方渠道补齐浏览器及 QA 依赖，不更改项目模型。真实 Qwen 与 Windows 升级后的实际启动仍待回本机验证。

Linux/云端（将路径变量指向本机实际已安装浏览器；独立工作区和数据目录）：

```bash
export PYTHONDONTWRITEBYTECODE=1 SHIPREADY_REQUIRE_BROWSER=1
export SHIPREADY_UPGRADE_QA=1 SHIPREADY_AI04_INTEGRATION=1
export SHIPREADY_CHROMIUM_EXECUTABLE=/path/to/sandbox-capable/chromium
export SHIPREADY_DATA_DIR=$(mktemp -d)
python -B -m pytest -q -p no:cacheprovider
```

Windows 使用 `.\.venv\Scripts\python.exe`、随机 `%TEMP%` 目录及本机实际 Chromium 路径；安装开发依赖后同样使用 pytest。单独独立集成测试可加 `tests/test_upgrade_e2e.py`。真实 UI 操作脚本为 `python -B -m qa.upgrade.ui_smoke --artifacts <new-private-output-directory>`，应先在 frontend 执行构建。

|验收项|独立实测结果|判断依据|
|---|---|---|
|G01|通过|旧 good 7 PASS；faulty 1 PASS、6 FAIL（预置缺陷）；旧单 HTML 通过，旧 JSON/HTML/PDF 报告可取，mock 流程零模型调用。|
|G02|通过|真实目录格式与 ZIP 文件清单一致；敏感路径排除，版本不可变；过期父版本和路径遍历被拒绝。|
|G03|通过|仅源码项目功能运行 BLOCKED；源码/未核实服务绑定标注 unverified，不能冒充真实结论。|
|G04|通过（模拟 AI）|冲突需求引用保留；缺独立预期不能批准，草稿不能运行；模拟回环模型 T1/T2 输出可供核对，人工审批方执行，非法动作拒绝。|
|G05|通过|真实 sandbox Chromium 多文件订单 A→B→C：看板/预览 5500→2125→5500 分；A/C 6 个用例均 PASS，B 2 FAIL、4 PASS。截图和观察绑定，A/B 回归及 B/C 修复。|
|G06|通过|改变预期重新批准后同 case_id 仍不可比；仅在隔离 QA 数据副本移除截图，证据访问 409、结论 UNVERIFIED 和对比 INCOMPARABLE，未覆写历史。|
|G07|通过|B 的候选前三含 `src/math.js` 中实际 `calculateTotal`；校验真实快照、1-based 行号、显示原文以及 SHA-256 片段摘要。|
|G08|通过|看板与预览真实源调用路径，导出独立关系不被误称必然损坏；推荐复测生成新 run ID、真实通过；后续 draft 不污染旧运行推荐，仍固定已批准 case_version。|
|G09|通过（模拟 AI）|零授权零 HTTP、脱敏预览、合法诊断和修改建议、无效 JSON/虚构引用/超时拒绝、撤销后不发送、非回环配置不请求网络；本地合成 HTTP 与真实 B 浏览器证据相连，实际 FAIL、源码未改变。**真实千问未测**。|
|G10|通过（生命周期）|控制不结束的执行器测试真实取消路由、SSE Last-Event-ID 去重、项目查询隔离、服务重启历史与 CANCELLED 不复活；控制执行器未伪造功能通过。|
|G11|通过|真实回环服务 UI 显示 999 分、API 实际 700 分分别取证；页面 FAIL/API PASS，敏感字段不泄露；纯 API 不依赖浏览器、未登记路径/未授权服务/非回环地址拒绝。|
|G12|通过|运行时随机名称、DOM id、函数名、文件名及数值盲测真实 A→B→C、定位与影响，独立预期不从页面反推。|
|G13|通过（本地功能）|真实 Chromium 静态快照针对未登记回环监听器的访问被拦截，实际 0 次请求；功能判定无模型依赖，未要求联网下载。真实 Qwen 于 Windows 待验证。|

## 真实订单验收复现

公开样例使用 `examples/upgrade/A`、`B`、`C` 和 `requirements.md`；`public_oracle.json` 仅供 QA 使用。A/B/C 独立预期 5500 分，B 实际 2125 分，少计 3375 分；修复后的 C 实际 5500 分。

已留存一组完整合成公开验收运行（运行 ID：`run_646f602c29394e7b9d414632794aa8ee` → `run_adf72c9332ee424ba49ea464359bac7f` → `run_5778dcc08c474c878be656871cd6b354`）。另一组盲测独立预期 28119 分，B 实际 4417 分，C 28119 分；真实浏览器识别两条金额缺陷并在 C 验证修复，没有按样例文件名或数值分支。执行时才生成随机数据及命名。

原版旧基线及升级真实 QA 的精选原始截图、证据 JSON、比较、定位/影响与模拟建议结果已保存在单独私有验收材料，不随公开源码发布。此报告不链接仓库中未公开的原始材料。

## 前端真实 UI 复测

最新版生产构建的独立真实 sandbox Chromium UI smoke **14 项通过，退出码 0，0 JavaScript page error**，不将静态浏览截图或模拟 API 当成 UI 通过。

1. 从经典工作台入口切换升级工作台；真实本地目录选择 7 个静态资源。
2. 批量创建两条草稿，明确确认需求和独立预期后逐一人工批准；A 真执行通过。
3. ZIP B 导入同项目新快照，保留父版本；B 真失败，UI 展示 ¥55.00 / ¥21.25 / 差额 ¥-33.75。
4. 真实实测截图放大，点击候选源码读取该快照真实行，展示影响关系；版本比较显示两项回归。
5. 本地模型离线时仍可预览最小输入，默认关闭授权、提交按钮不可用、无分析请求。
6. ZIP C 新版本，选 B 历史运行并按关联推荐创建新运行，实测通过，比较显示两项已修复。
7. 导入另一独立单 HTML 项目，手工创建用例草稿，未批准禁止执行；快速切换两个项目未串项，历史运行快速切换正常。
8. 390 px 窄屏无横向溢出，键盘焦点正常；刷新后保留项目，经典工作台仍可使用。

浏览器 UI 的实际输出已另外保存至私有合成验收材料，包括桌面项目页、批准用例、失败截图放大、源码与影响、离线模型和 390 px 移动端截图，以及 14 项实测记录。公开源码不包含原始 QA 材料。

## 发布边界

云端代码与全量自动化/独立 UI 验收完成。新版本需回到原 Windows 机器后，确认使用已有依赖、保留原 `var` 和 `.env`，在隔离数据目录再次启动并使用已配置本机千问完成真实模型联调；当前模拟模型证据不代表真千问已验收。未修改正式版本号。
