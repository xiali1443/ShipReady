# 第二轮旧功能基线复验

从前一轮最终经 QA 冻结的 runtime/knowledge/SOL Agent 私有源包独立解包（223 个源码、生产产物逐 SHA-256 核验）。未修改前一轮源码，也没有读取/迁移实际用户配置、历史运行数据或凭据。

- Python 3.12.16；项目完整锁定依赖按官方 PyPI 安装，63 个 Linux 适用包版本逐项匹配，平台条件项正常排除。Playwright 1.66.1，Chrome for Testing 161.0.8219.4 官方 headless shell，下载包 SHA 与前一轮一致；`chromium_sandbox=True` 真页面 smoke PASS。
- 前端依赖锁逐字节相同，复用前轮已验依赖副本，新目录独立生产构建成功，bundle SHA 与上一轮一致。
- 上轮最终冻结源独立完整回归：**176 passed / 128 subtests passed，0 失败、0 跳过，144.33 s**。真实沙箱 Chromium，启用了所有既有显式合成浏览器与 runtime QA；所有测试数据独立，真实 SOL CLI、SOL Agent 外部 worker、千问及实际账号/model API 一律禁用。测试内部仅合成回环/mock 模型响应。

此结果确立第二轮起点的旧路径兼容性，仍须在新增后端服务自报 span/API inventory 后独立复验；不能把旧基线当成第二轮新增功能通过证据。
