# 原版基线（独立 QA：2026-12-26）

- 工作目录：用户原始 ShipReady-v1.0.0，未发现 Git 工作树。
- Python 3.12.8 / FastAPI 0.168.3 / Pydantic 2.14.4 / SQLite 3.45.3 / Node.js 24.20.0。
- QA 使用独立临时 SHIPREADY_DATA_DIR；未写正式 var。
- 原版 84 项：78 OK，4 ERROR（Windows 符号链接权限、pytest 未安装、2 次 migration WinError32），2 SKIP。
- 实际 Chromium runner：8/8。good 7 PASS；faulty 1 PASS、6 FAIL，预期缺陷不是框架错误。
- 独立复制修正合计缺陷后实际复测通过，故意错误的原始样例保留。
- 这些真实记录作为升级前后对照。模型关闭和真实模型验证区分，不把未执行当通过。

## 同环境云端原版基线

- 使用公开远端 main 基准 f89503285a4f888b6747058d4fa9206cddb310e1 的独立只读克隆；与本机原版 Windows 基线分开。
- Python 3.12.16、FastAPI 0.141.1、Pydantic 2.13.4、Playwright 1.62.0、pytest 9.2.0、pytest-asyncio 1.5.0、官方 Chrome for Testing 151.0.7922.34。
- 真实沙箱 Chromium 曾由项目既有沙箱启动函数启动，读取合成 DOM 成功；未禁用沙箱。
- 使用独立临时数据目录，SHIPREADY_REQUIRE_BROWSER=1、SHIPREADY_LIVE_ENABLED=0、SHIPREADY_CHROMIUM_EXECUTABLE 指定可信绝对路径，执行 `python -B -m pytest -q -p no:cacheprovider`。原版 92 passed、99 subtests passed、2 warnings，45.36秒。无失败。
- 云默认环境与锁文件的当前平台条目存在差异：13完全匹配、23缺失、27版本不同；原版无 LangGraph 时已有确定性有限流程 fallback。只在独立测试环境补充 pytest / pytest-asyncio，不改依赖锁、模型或全局安装。
