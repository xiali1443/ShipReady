# ShipReady
**AI 原生软件交付验收工作台 · Functional verification with runtime evidence**

ShipReady把七条可复现的业务验收跑成一条闭环：选择样例 → 运行 Playwright → 复核证据 → 导出报告。它检查的不只是“按钮能点”，还包括刷新后数据是否真的还在、导出的 CSV 是否真的有数据、看板金额是否正确。

![缺陷样例实测：测试结果、证据截图与执行记录](docs/images/workbench.png)

## 运行

需要 Python 3.12、Node.js 22.12+ 和 npm。首次启动会下载依赖和 Playwright Chromium。

- **Windows：** 解压源码后双击 `Start-ShipReady.cmd`，然后打开 [http://127.0.0.1:7860](http://127.0.0.1:7860)。终端保留，按 Ctrl+C 停止。
- **macOS / Linux：** 在仓库根目录运行 `./start.sh`，访问同一地址。Linux 若缺少 Chromium 系统依赖，参见 [Playwright 官方安装说明](https://playwright.dev/python/docs/intro)。
- **Docker（配置已提供）：** `docker compose up --build`；停止用 `docker compose down`。端口只绑定本机，不将内部验收工作台暴露到公网。

先选 **健康样例**，再跑 **故障样例**。每条测试能看到预期、实测、截图与相关文件；运行结束后可导出证据报告。刷新不丢失历史（本地 SQLite），样例数据则每次用隔离的浏览器上下文启动。打开「回归对比」，可以选择一次完成的运行为基线，查看真实回归、已修复项及不可比项。

## 模型不是裁判

默认 **Mock / 零模型调用**。浏览器和断言真实运行；只有模型分析走本地非模型路径。启用 Live 需复制 `.env.example` 为本机 `.env`，填写 OpenAI 兼容服务的 Base URL、模型名、密钥，并显式启用。密钥不需要提交到仓库或发给协作者。v0.1 中模型只给失败用例做分类和排序，不决定 PASS/FAIL、不可调度浏览器或执行代码。参考 [模型说明](docs/MODELS.md)。

## 验收标准和边界

- 支持内置合成样例，以及你自己拥有的单文件 HTML。导入时需同时提供只含有限功能断言的 JSON 清单，不接受站点 URL、服务器工程、构建命令或在线依赖。[项目导入说明](docs/PROJECTS.md)。
- 有真实观察和运行截图才能给出确定结论；环境故障或证据缺失分别是 `BLOCKED` / `UNVERIFIED`。
- 样例覆盖看板、持久化、幂等、搜索、金额、导出和移动端布局。独立基准 `qa/truth.json` 不提供给运行时。
- 默认本机使用，别把无登录保护的工作台直接暴露到公网。本版不宣称支持任意代码仓库、在线站点、自主浏览、视觉模型、PostgreSQL、生产认证或已完成真实模型验收。容器和 Windows 需在对应环境另行验证。
- GitHub 发布指源码及版本标签，不代表工作台上线为公共 Web 服务。

## 验证与结构

```sh
python -m pip install -r requirements-dev.txt
python -m playwright install chromium
npm --prefix frontend ci
npm --prefix frontend run build
python -m pytest -q
```

- [架构](docs/ARCHITECTURE.md) · [接口](docs/API.md) · [执行器](docs/RUNNER.md)
- [知识检索与 MCP](docs/KNOWLEDGE.md) · [独立 QA](qa/README.md) · [v0.3.0 实测报告](qa/V0.3.0.md) · [回归说明](docs/REGRESSION.md) · [路线图](ROADMAP.md)

> 本次发布未启用 GitHub Actions。已运行的独立验收记录在上方 QA 报告；[CI 模板](docs/github-actions-ci.example.yml)仅作为文档提供。
