# 06 独立 QA：原版 Windows 基线（开发前）

日期：2026-12-26。目录：ShipReady-v1.0.0（未发现 Git 仓库）。Python 3.12.8（.venv），node 24.20.0，npm 11.19.0，frontend/node_modules 存在，无 pytest。全部数据及浏览器证据在随机临时目录；没有写入正式 `var` 或 `.env`，未安装依赖、未禁用 Chromium sandbox。原版 `dispatch.html` 未改（SHA256 `443b5cae5a82ea830a863328b0cc71aae2e64b241ed25838755edef329a2d19d`）。

| 命令/操作 | 实测 |
|---|---|
| `SHIPREADY_REQUIRE_BROWSER=1 .venv/Scripts/python.exe -m unittest discover -s tests -p 'test_*runner*.py' -v` | 8/8 PASS，8.620 秒；真实 Chromium。 |
| `SHIPREADY_REQUIRE_BROWSER=1 .venv/Scripts/python.exe -m unittest discover -s tests -p 'test_*.py' -v` | 84 tests / 78通过、4错误、2跳过，23.375 秒。 |
| 单独对原版 good、faulty 及金额公式修正副本执行 `shipready.runner.run_fixture` | good 7PASS；faulty 1PASS+6FAIL；金额修正副本 2PASS+5FAIL。三份金额实测为 ¥55.00 / ¥21.25 / ¥55.00。 |

全量基线四个错误：`test_flow.test_no_conclusive_verdict_without_valid_evidence`（Windows symlink WinError 1314）；`test_launcher_cache`（pytest 缺失，不能加载该测试模块）；`test_store_migration.test_newer_schema_is_not_modified` 与 `test_upgrade_keeps_snapshots_and_event_identity`（临时 SQLite 清理时 WinError 32）。两个跳过：`test_lock_path_must_not_follow_a_symlink`（symlink 权限）、`test_pdf_readable_text`（缺可选 PDF parser）。全部 API、比较、项目导入/旧浏览器和未配置 Live 的既有可运行断言通过，不将环境问题计为 PASS。

金额差额 ¥33.75。源码对应原版 `shipready/fixtures/dispatch.html:118`（实际查看，非运行时自动定位能力）：`row.cents*(faulty ? 1 : row.units)`。在独立副本只改成 `row.cents*row.units`，未覆盖原版故障 fixture。最小修复差异、全部三份逐案状态、金额截图及观察 JSON 均已保存为私有独立 QA 证据，不随公开源码发布。

此直接 runner 基线未调用模型、未接触网络。新版本真实模型尚未验收。
