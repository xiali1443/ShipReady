# ShipReady v2 独立 QA 验收

`BASELINE.md` 是开发前原版实测（旧 fixture 金额修正副本未修改原文件）。原始观察和截图保留在独立私有证据中，不随公开源码发布。`RESULTS.md` 是本次升级后的实测汇总。`public_oracle.json` 是手工独立预期；`examples/upgrade/A|B|C` 是公开合成静态样例。A/B/C 样例在 sandbox Chromium 上独立实测合计、CSV、刷新、重复提交及窄屏均符合其预期；此项只验证 fixture 本身，不代表升级产品通过。

`scenarios.py` 生成独立规则与匿名盲测。盲测在执行时才随机决定金额、文件名、DOM ID 与函数名，不预先告知开发角色。生产代码不得引用 QA 预期。`tests/test_upgrade_e2e.py` 的集成试验默认明确跳过，须等各路由挂载完毕后显式运行。不得把跳过计为验收通过。

PowerShell（不要运行启动器，以免触发联网安装）：

```powershell
$env:SHIPREADY_DATA_DIR = Join-Path ([IO.Path]::GetTempPath()) ("shipready-qa-" + [guid]::NewGuid().ToString("N"))
$env:PYTHONDONTWRITEBYTECODE = "1"
$env:SHIPREADY_REQUIRE_BROWSER = "1"
$env:SHIPREADY_UPGRADE_QA = "1"
.\.venv\Scripts\python.exe -m unittest discover -s tests -p 'test_upgrade_e2e.py' -v
```

每个集成用例另建随机临时数据目录，模型显式禁用，保留失败证据。测试结束后记录实际命令、计数、运行 ID、局限；下面是验收设计；实际通过、阻塞及未测的结果以 `RESULTS.md` 为准。

|验收编号|自动化 scaffold / 后续实际验收|
|---|---|
|G01|旧 good/faulty、旧单页及 JSON/HTML/PDF 报告实跑；mock 零模型请求|
|G02|目录 ZIP 一致、排除、旧快照、过期父版本、遍历路径拒绝|
|G03|仅源码不可执行、未验证服务绑定，候选源码显示限制|
|G04|冲突引用和独立预期缺失拒绝审批，草稿拒绝执行；本地 T1/T2 模拟草拟|
|G05|全链 A/B/C 六类独立用例，55.00/21.25，前后回归/修复，证据绑定|
|G06|变更规则不可比，从隔离测试副本移除截图后重查|
|G07|前三候选，真实符号、文件、行区间、片段摘要、只读行详情|
|G08|真实看板/预览路径、推荐 case 和独立复测新 ID，不把导出当必然受损|
|G09|关授权零请求、伪造引用、破损 JSON、超时、撤销、模型报告独立；真实千问另列|
|G10|取消、切换、重连、历史恢复，旧 API 取消与恢复用例|
|G11|隔离回环本地服务的 UI/API 差异、各自独立证据、字段脱敏、未登记目标拒绝|
|G12|随机名称、路径、函数与数值盲测 A/B/C，验证定位/影响|
|G13|运行时网络边界、离线依赖、只使用已配置本机千问，不更换模型|
