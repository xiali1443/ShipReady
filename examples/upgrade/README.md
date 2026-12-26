# ShipReady 升级合成样例（QA）

目录 `A/`、`B/`、`C/` 分别为独立多文件静态快照，入口 `index.html`。CSS 与 ES modules 以相对路径加载，需同源静态预览（不能把模块转为内联或按文件 URL 推断运行）。实际导入与验收中的各文件名和内容仅是样例，不允许作为平台逻辑分支。`requirements.md` 提供需求和独立预期。

共有 7 个运行资源。看板 `dashboard-total` 直接调用 `calculateTotal`，预览 `preview-total` 经 `previewAmount` 间接调用。导出使用独立的 `exportRows`，读取原始行。保存表单测试 ID：`order-id`, `order-name`, `order-qty`, `order-price`, `save-order`, `save-status`, `row-count`, `orders-table`, `orders-body`。
