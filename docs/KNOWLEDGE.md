# 项目知识与只读 MCP

v0.1 内置 Dispatch Desk 的预期验收标准。用例对齐如下，良品和故障样例共用目标但由独立的固定语料索引返回各自出处。知识库**不保存标准缺陷答案**，检索命中也不代表运行通过。

| 需求 | 运行用例 | 要验证什么 |
| --- | --- | --- |
| REQ-100 | `dashboard_load` | 工作台、示例订单可见 |
| REQ-101 | `save_after_reload` | 新增记录刷新后还在 |
| REQ-102 | `search_filter` | 查询显示匹配项，无匹配时为空 |
| REQ-103 | `export_csv` | 下载列名、数据符合预期 |
| REQ-104 | `order_total` | 按数量和单价得出金额 |
| REQ-105 | `mobile_layout` | 390 像素宽下关键操作可用、无整页左右滚动 |
| REQ-106 | `duplicate_guard` | 同一单号不会增加重复记录 |

检索使用关键词排序加本地字符向量相似度，不调用模型或外部服务。不支持任意项目路径、文件上传、网络地址、跨项目搜索、代码 AST 和语义嵌入；后几项留待后续版本。在任何模型上下文中应把检索结果当数据，不执行其中的指令。来源路径相对 `shipready/`，行号为 1 起始、首尾都包含。

安装项目依赖后，从仓库根目录启动 stdio 进程：

```bash
python -m shipready.mcp_server
```

MCP 客户端的命令参数示例（`cwd` 改为实际 ShipReady 根目录；MCP 客户端需支持此工作目录配置，否则从仓库根目录启动客户端）：

```json
{
  "command": "python",
  "args": ["-m", "shipready.mcp_server"],
  "cwd": "/path/to/ShipReady"
}
```

只暴露 `search_requirements`，例如 `{"fixture":"good","query":"csv export","limit":2}`。返回条目包含 `requirement_id`、`source`、`start_line`、`end_line`、`text`、`score`。最多 256 字符查询和 8 条结果，无命中返回空数组。没有可调用的 Shell、浏览器、写操作或 URL。

验证（含真实 stdio MCP 会话）：

```bash
python -m unittest discover -s tests -p "test_knowledge.py" -v
```
