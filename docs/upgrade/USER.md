# ShipReady 多文件本地验收工作区

## 第一次使用

1. 保留原工作区的数据目录。先完整停止旧服务并备份其数据目录，再更新**源码**，不要把示例/测试数据覆盖进正式数据。
2. 使用原启动入口（Windows 安装版的 `Start-ShipReady.cmd`，或已配置本机千问的 `Start-ShipReady-Qwen.cmd`）。依赖准备好后，可从项目根目录启动 `python -m uvicorn shipready.api:app --host 127.0.0.1 --port 7860` 并访问 `http://127.0.0.1:7860`。旧版样例与单页工作流仍可使用。
3. 在经典首页点击 **升级工作台**，或打开 `http://127.0.0.1:7860/?workspace=v2`。右上角 **经典工作台** 随时返回。多文件工作区允许挑选本机文件夹或者 ZIP 上传，选择静态构建产物、只读源码、登记已启动的本地测试服务或组合模式。目录上传保存了一份不可变的相对路径快照，不是持续同步，也不会替用户安装、构建或启动被测工程。
4. 查看入口、框架识别、排除项与能否实际执行。没有运行入口的源码可以索引，不能算作已验收。
5. 新建人工用例，保留需求出处、前置条件、步骤及独立验收标准；可以使用选择元素 test ID 或精确 role／可访问名称。金额标准必须填写整数分，例如 55 元为 5500。审核后才能执行，修改规则必生成新草稿。
6. 选择当前项目的固定版本和已批准用例，启动真实浏览器。查看截图、观测记录与预期、实际的差额。没有完整实测证据时显示未核验而非通过。
7. 追加修正版本：应针对同一个项目追加，不能覆盖旧快照。使用相同的已批准规则复测，独立保存运行 ID，并可与先前运行比较。规则变化、证据失效时不可标为确定修复。
8. 在失败运行查看只读源码候选、源码版本和行区间。定位并非已证实的根因；影响路径分清直接、间接与未知项。可按推荐用例或全量重新执行，复测创建新的运行。
9. JSON、HTML、PDF、FIX_TASKS.md 可直接导出，即使本机模型拒绝、离线或尚未完成。本地 AI 建议不改变功能结果。

## 本机 Qwen（选择性）

- 每个 v2 项目的本地分析授权默认关闭。只有在操作者明确开启后展示将传给本机的脱敏字段、预览内容与摘要，再手动提交任务。
- 继续使用现有 `qwen3.5:9b-q4_K_M`；不需要模型替换或下载。保持已经配置的本机回环 Ollama 端点。非本地模型服务不会用于 v2 任务。
- T1 需求提取、T2 用例草拟、T3 缺陷诊断、T4 修改建议、T5 影响说明为独立任务；只按明确请求执行。草案需人工批准；模型不得驱动浏览器、写入代码或覆盖判定。报告将建议与实际观察分开。
- 可撤销项目授权并取消待运行分析任务。功能运行历史仍保留。模型输出失效、引用虚构或本机不可达都不影响实测功能报告。

## API 快速体验（合成数据）

`contract-samples.json` 是可手动提交的合成请求示例，替换其中项目/版本/用例 ID 为服务返回的真实 ID；不包含实际用户工程。
详见 [API 契约](contracts.md)。
一个正常／有缺陷／恢复版本的合成工程在 `examples/upgrade/A|B|C`。其独立需求与预期由 QA 提供，不用于生产判定。

## 独立验证

完成依赖准备后，使用全新的临时数据目录，不要指向正式数据。Windows PowerShell：

```powershell
$env:SHIPREADY_DATA_DIR = Join-Path ([IO.Path]::GetTempPath()) ("shipready-check-" + [guid]::NewGuid().ToString("N"))
$env:PYTHONDONTWRITEBYTECODE = "1"
$env:SHIPREADY_REQUIRE_BROWSER = "1"
$env:SHIPREADY_UPGRADE_QA = "1"
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider
npm --prefix frontend run build
```

Linux/macOS：

```sh
export SHIPREADY_DATA_DIR="$(mktemp -d)"
export PYTHONDONTWRITEBYTECODE=1 SHIPREADY_REQUIRE_BROWSER=1 SHIPREADY_UPGRADE_QA=1
python -m pytest -q -p no:cacheprovider
npm --prefix frontend run build
```

如需使用已准备好的本机 Chromium，可将 `SHIPREADY_CHROMIUM_EXECUTABLE` 设置为可信的**绝对可执行文件路径**。必须启用 Chromium 沙箱；启动失败时记录 BLOCKED，不关闭沙箱绕过。未装 pytest 时可运行 unittest discover，明确记录覆盖差异。

## 本地数据与恢复

旧 `runs.sqlite3`、`projects/`、`evidence/` 按原方式继续读写。新领域数据独立保存在同一配置根目录下 `upgrade.sqlite3`、`v2_projects/`、`v2-evidence/`。应用还使用数据目录进程锁，不能在同一个目录并发启动两个后端。
更换源码前，先关闭服务，复制完整的 `SHIPREADY_DATA_DIR`（含 SQLite sidecar 和快照证据）到独立备份；不要只复制一个 DB。退出后再复制，保留原始副本。旧版回退只能读取旧数据，并不显示 v2 历史；回退时不要删除 v2 文件。恢复时用完整备份目录启动，先在副本确认旧和新运行都可读。
