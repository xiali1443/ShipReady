# 功能验收执行器

v0.1 支持内置的两个 **Dispatch Desk** 合成订单工作台版本：`good` 与
`faulty`。两者由同一份 HTML fixture 提供，不连接真实系统、账户、数据或任意 URL。
测试通过 Playwright 驱动真实 Chromium 浏览器，填写表单、刷新页面、读取浏览器可见
数据、下载并解析 CSV，并保留截图与观察值。它不是渗透扫描器、通用网页机器人或
任意工程执行器。

## 启动与复跑

Python 环境安装项目依赖后运行 `python -m playwright install chromium`。
若浏览器由开发者自行安装，也可令本机进程的
`SHIPREADY_CHROMIUM_EXECUTABLE` 指向可信 Chromium/Chrome 可执行文件的**绝对路径**。
这个选项不出现在运行 API 或模型工具中。无可用浏览器时各用例显示 `BLOCKED`。

运行独立浏览器验收：

```sh
SHIPREADY_REQUIRE_BROWSER=1 python -m unittest discover -s tests -p 'test_runner*.py'
```

Windows PowerShell：

```powershell
$env:SHIPREADY_REQUIRE_BROWSER = "1"
python -m unittest discover -s tests -p 'test_runner*.py'
```

未设置 `SHIPREADY_REQUIRE_BROWSER=1` 时，如果没有浏览器，真实浏览器用例会明确跳过，
不会形成发布验收结论。

## 验收标准

| ID | 验收动作 |
|---|---|
| `dashboard_load` | 打开工作台，订单标题、两条基线记录及保存按钮可见 |
| `save_after_reload` | 保存 QA-003，刷新后同一订单仍恰好一条 |
| `duplicate_guard` | 连续提交相同编号，检查只有一条并收到明确反馈 |
| `search_filter` | 搜索 Notebook，实际结果只返回 QA-002 |
| `order_total` | 对照数量 × 单价合计，显示 ¥55.00 |
| `export_csv` | 收到命名为 dispatch.csv 的下载，解析并核对表头及两行数据 |
| `mobile_layout` | 390×844 触屏视口下，无横向溢出且导出按钮完整显示 |

每项使用新的临时 Chromium context。路由仅由 Playwright 在本地满足一个
固定的 `https://dispatch.shipready.invalid/` 主文档请求；所有其他请求主动中止，并
且屏蔽 Service Worker 和外部连接。这个隔离仅为可信、内置 fixture 的浏览器会话
服务，不等价于操作系统级沙箱。运行时没有任意网络、Shell、自动探索或模型执行工具。

每个结论关联 `<case>.png` 截图和 `<case>.observation.json`（可用 DOM/下载结果、期望、
实际、视口）。成功导出时另存实际 CSV；对于空下载，观察文件记录零字节而不是伪造
文件内容。无可用运行环境为 `BLOCKED`，证据不足为 `UNVERIFIED`，不作为通过结论。
两个示例的独立预期标签由 `test_runner_fixture.py` 复核；报告只读取实际浏览器返回。

v0.2 将每次观察关联到本次实际加载的 `fixture_revision`。它是 fixture 变体名称及
内置模板（换行统一为 LF）的 SHA-256 十六进制摘要。同一套模板在 Windows/Linux
格式差异下仍可比较；模板或变体变化则是不同基线。截图的字节可因浏览器版本与
渲染环境变化而不同，其摘要用于校验那份证据文件，并不单独决定功能是否通过。
