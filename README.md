# ShipReady
**AI 原生软件交付验收工作台 · Functional verification with runtime evidence**

ShipReady 把软件功能验收跑成一条闭环：选择样例或导入自有项目 → 审核独立规则 → 运行 Playwright/登记的本地接口 → 复核证据与源码候选 → 变更影响、复测和报告。旧单页流程仍保留。它检查的不只是“按钮能点”，还包括刷新后数据是否真的还在、导出的 CSV 是否真的有数据、看板金额是否正确。

![v1.0 工作台实测：失败截图、实际结果和本地排查建议并排展示](docs/images/failure-review.png)

## 运行

从源码启动需要 Python 3.12、Node.js 22.12+ 和 npm，首次会下载依赖和 Playwright Chromium。使用 Compose 时，这些依赖由镜像提供。

- **Windows：** 解压源码后双击 `Start-ShipReady.cmd`，然后打开 [http://127.0.0.1:7860](http://127.0.0.1:7860)。终端保留，按 Ctrl+C 停止。
- **Linux / macOS：** 在仓库根目录运行 `bash ./start.sh`，访问同一地址。Linux 若缺少 Chromium 系统依赖，参见 [Playwright 官方安装说明](https://playwright.dev/python/docs/intro)。
- **Docker Compose（Linux 容器）：** `docker compose up --build --wait`；停止用 `docker compose down`（不加 `-v`）。宿主机端口只绑定本机。先确认运行环境满足 [Chromium 沙箱要求](docs/CONTAINER.md)。

换版本前先做完整数据备份；把 `SHIPREADY_DATA_DIR` 放在源码目录之外可避免换目录后找不到历史。[启动、升级与恢复指南](docs/DEPLOYMENT.md)。

先跑「标准样例」，再跑「缺陷样例」，保留默认 Mock，不需要 API Key。用「失败项」筛出异常，到「失败分析」看预期和实际结果，再放大同一用例的实测截图。运行结束后可导出报告或选择一次已完成的运行为基准。[工作台使用指南](docs/USER-GUIDE.md)。

### 多文件本地验收（v2 增量工作区）

在经典首页点击 **升级工作台**（或打开 `http://127.0.0.1:7860/?workspace=v2`），选择目录或 ZIP 创建不可变快照，登记运行入口或已授权的本地测试服务；先看识别结果与排除项，再创建和人工批准用例。运行后可查看新旧版本的实际证据、源码候选与影响路径，并选定关联用例复测。只读源码项目可索引但不运行；本地服务与源码版本未经核验时仅给出候选。旧样例与历史记录保持原样。

新工作流和隔离测试步骤见[多文件本地工作区指南](docs/upgrade/USER.md)，接口及字段见[增量 API 契约](docs/upgrade/contracts.md)。

**运行时追踪与需求覆盖：** 在升级工作台登记并人工批准需求版本，用例须引用固定版本。实际运行可查看请求/响应、操作、断言和证据时序；覆盖中心按当前项目、修订、用例版本及已核验证据显示 PASS／FAIL／未测试／未知。乱序响应不等于页面已错误更新，静态源码候选也不代表后台函数实际执行。无需模型即可运行。新增接口、隐私限制、实际自测及合成车辆竞态验收见[本轮契约](docs/upgrade/runtime-round-contracts.md)与[独立验收结果](qa/runtime/RESULTS.md)。

**后端自报 Trace 与 API 覆盖：** 在升级工作台登记已授权回环服务、人工批准含 `backend_trace` 的合成用例，两者显式授权后才请求自愿服务 SDK 的有限 Span。服务自报与客户端独立观察分开显示，不证明后台函数/数据库实际执行；缺失、无效或截断诚实标记。API 目录支持手工登记或本地 OpenAPI JSON 草稿，人工审批后按真实请求及证据显示 HTTP 成功/错误、未完成、未测或未知；HTTP 2xx 不代表业务验收通过。默认关闭后端 trace，无需模型。[第二轮接口及安全契约](docs/upgrade/backend-round-contracts.md)。

### 验收同一项目的两个版本

首次导入自己的单页 HTML 和 JSON 清单并完成一次运行。更新后，在原项目的「版本历史」里选「添加新版本」，不要重新导入成另一个项目。运行新版本后，在「版本对比」里选旧运行作基准。也可以选择旧版本重新跑，原报告不会被覆写。修改了用例规则或缺少证据时，工作台会标为不可比，而不是算成修复。[操作步骤与可复现示例](docs/PROJECTS.md#对比同一项目的两个版本)。

## 模型不是裁判

默认 **Mock / 零模型调用**，浏览器和断言仍然真实运行。启用 Live 需复制 `.env.example` 为本机 `.env`，填写 OpenAI 兼容服务的 Base URL、模型名、密钥，并显式启用。密钥只配置在后端，不放进前端、聊天或 Git。Live 只为内置样例中已经证实的失败项提供分类和优先级建议，不决定 PASS/FAIL，也不能调度浏览器或执行代码。旧版导入页面始终离线验收。v2 功能判定也始终独立于模型；按项目明确授权后才可单独请求已有本机 Ollama 千问的脱敏分析（不更换模型、不自动执行代码）。[模型说明](docs/MODELS.md)。

v2 保留现有本机千问和可选 SOL CLI，另提供独立 `sol_agent` 工单接口。工单需项目授权、每次云端同意与输入预览；可信操作者领单、另行执行其已授权 Agent，再提交严格结构化建议。平台不会自主登录、领取云端模型或执行代码；工单模型自报名称不代表平台已核实模型身份。默认不提供运行时摘要，用户可单次选择经过核验的有限时序证据。CLI 登录与配置只能保留在授权本机，不随源码包迁移。[接口契约与验收](docs/upgrade/runtime-round-contracts.md)。

## 验收标准和边界

- 支持内置合成样例、自有单文件 HTML 和 v2 多文件快照（静态、只读源码、已授权本机服务、组合）。不接受任意外网目标、自动构建安装或被测工程执行命令。[项目导入说明](docs/PROJECTS.md)。
- 有真实观察和运行截图才能给出确定结论；环境故障或证据缺失分别是 `BLOCKED` / `UNVERIFIED`。
- 样例覆盖看板、持久化、幂等、搜索、金额、导出和移动端布局。独立基准 `qa/truth.json` 不提供给运行时。
- 默认本机使用，别把无登录保护的工作台直接暴露到公网。本版不支持任意代码仓库、在线站点、自主浏览、视觉模型或生产多用户认证。Windows、容器和模型服务的验证范围，以对应版本的 QA 记录为准。
- GitHub 发布指源码及版本标签，不代表工作台上线为公共 Web 服务。

## 验证与结构

```sh
python -m pip install -r requirements-dev.txt
python -m playwright install chromium
npm --prefix frontend ci
npm --prefix frontend run build
python -m pytest -q
```

- [工作台使用指南](docs/USER-GUIDE.md) · [启动、备份与恢复](docs/DEPLOYMENT.md) · [容器](docs/CONTAINER.md)
- [架构](docs/ARCHITECTURE.md) · [接口](docs/API.md) · [执行器](docs/RUNNER.md) · [知识检索与 MCP](docs/KNOWLEDGE.md)
- [独立 QA](qa/README.md) · [v0.5.0 发布与平台验收](https://github.com/xiali1443/ShipReady/releases/tag/v0.5.0) · [v0.4.0 独立验收](qa/V0.4.0.md) · [版本对比](docs/REGRESSION.md) · [路线图](ROADMAP.md)

> [v0.5.0 平台矩阵](https://github.com/xiali1443/ShipReady/actions/runs/50675719226) 验证过 Windows 2025、Ubuntu 22.04 原生启动及 Linux Docker Compose。每个版本的实际验证范围以其发布记录为准；Mock 的真实浏览器结果不等于真实模型已接通。
