# 本轮迁云旧版基线验收

基线：D2 已发布提交 `b7f5d18f512eb65f774e85534f72fb76073f76be` 加用户本机 SOL 接入源码；迁移包 191 源文件逐哈希核验。原始 SOL 开关、账号或认证资料未迁移；全部测试以合成数据、独立数据目录、真实 sandbox Chromium、模拟模型或合成回环 HTTP 运行。**没有调用真实 SOL/GPT、千问或账号 CLI。**

## 工具链

- Python 3.12.16，官方 PyPI 安装确切 `requirements.lock`，FastAPI 0.168.3、Pydantic 2.14.4、Playwright 1.66.1、pytest 9.2.0。
- npm 锁定依赖 49 个；TypeScript 检查和 Vite 6.4.1 生产构建正常。迁移源重建的前端 JS bundle 名称与原机相同。
- Playwright 锁定 Chromium 161.0.8219.4。系统 Chromium wrapper 无实际二进制；使用官方 Google Chrome for Testing 161.0.8219.4 headless shell，明确 `chromium_sandbox=True`，真实页面 smoke PASS，不降低沙箱约束。

## 独立基线实测

- 完整 `python -B -m pytest -q -p no:cacheprovider tests`：**151 passed，128 subtests passed，0 fail/error/skip，96.83s**。含旧项目导入、经典及 v2 功能运行、报表、证据校验、D2 确定性安全、真实浏览器及 SOL 模拟协议/授权。
- Node 既有失败分析测试：**6/6 PASS**。
- 经典真实 UI browser smoke：PASS，0 JS page errors。
- 既有 v2 UI smoke：FAIL（旧 exact locator `本地 AI 分析` 找不到，点击前超时）。
- 既有授权竞态 UI smoke：FAIL（旧 exact locator `04 本地 AI` 找不到，点击前超时）。

后两项的回归调查已移交 UI 负责人：SOL 接入后现有 UI 文案发生变化，须以实际 UI 重新定位，保留授权、实际运行、预览和竞态业务断言，独立验收确认。不能仅凭后端通过把旧 v2 界面或授权竞态标为通过。

复现时设置独立 `SHIPREADY_DATA_DIR`、`SHIPREADY_REQUIRE_BROWSER=1`、`SHIPREADY_REQUIRE_LOOPBACK=1`、`SHIPREADY_D_REAL_BROWSER=1`、`SHIPREADY_AI04_INTEGRATION=1`、`SHIPREADY_UPGRADE_QA=1`，指定可信 `SHIPREADY_CHROMIUM_EXECUTABLE`；保持 `SHIPREADY_ENABLE_SOL=0`、`SHIPREADY_LIVE_ENABLED=0`，模拟测试自行注入其合成循环回环配置。不得把真实账号凭据用于基线或自动回归。
