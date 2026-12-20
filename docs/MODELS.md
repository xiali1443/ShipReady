# 模型接入与运行边界

ShipReady 对仓库内的两个合成项目和用户登记的离线单页执行**真实功能验收**。计划来自预定义用例，依据是真实 Playwright 截图与实际观察，不是模型的说法。

- **Mock（默认）**：不连接任何模型、不消耗模型额度。固定测试内核会实测、复核截图并生成结论。
- **Live**：确定性浏览器功能验收结束后，可选用兼容 OpenAI Chat Completions 的模型做缺陷优先级和类别标注。模型只收到预定义用例 ID 和验收结论，不接收截图、日志、源码、URL 或报告中的真实业务数据。模型没有工具调用权限，不能选择目标、写代码、修改需求或覆盖功能结论。未配置／请求失败／返回格式不符时，模型阶段明确阻塞，不降级为 Mock；已取得的浏览器证据保留。
- 六个开发子智能体的协作与产品内的模型配置是两回事。本版只有一个可选、受限的模型阶段，用**同一个**地址、模型、密钥；不需要六把密钥。
- 安装 LangGraph 后使用可审计的有界工作流：规划 → 查找需求出处 → 执行 → 检查移动端证据 → 确定性复核；只有发现真实失败才进入诊断，只有开启 Live 且有可靠结果才进入模型标注。未安装 LangGraph 的最小环境会显式标注使用本地有限工作流。LangSmith 远程跟踪关闭。
- 当前版本不做自由工具代理、任意项目 URL、宿主机命令、通用代码上传执行、视觉模型、流式模型回复、长期记忆或多供应商自动切换。

## 在哪里填密钥

密钥不要发到聊天，不要放进前端代码、Git 或验收报告。以 **进程环境变量** 或本机被忽略的 **`.env`** 配置（如使用 Windows PowerShell）：

```powershell
$env:SHIPREADY_LIVE_ENABLED = "1"
$env:SHIPREADY_API_BASE_URL = "https://api.openai.com/v1"
$env:SHIPREADY_MODEL = "<替换为供应商提供的模型名>"
# 只在本机赋值 SHIPREADY_API_KEY，或由系统凭据管理工具注入。
```

重启服务后，在工作台为内置样例创建验收任务并选择 Live。导入的单文件项目始终走本地确定性验收，不发给模型。只给自己信任的模型服务商填地址。默认要求 HTTPS；本机离线模型可显式设置 `SHIPREADY_MODEL_ALLOW_LOOPBACK_HTTP=1`，仅接受字面回环 IP（如 `http://127.0.0.1:1234/v1`），不接受任意明文地址、凭据嵌入 URL 或重定向。本版没有向模型接口上传文件的功能。

| 可选项 | 默认 | 用途 |
| --- | --- | --- |
| `SHIPREADY_MODEL_TIMEOUT_S` | 20 | 每次请求的总超时（含读取响应），1–90 秒 |
| `SHIPREADY_MODEL_MAX_TOKENS` | 320 | 请求的输出 token 上限，64–2048 |
| `SHIPREADY_MODEL_MAX_RETRIES` | 1 | 只重试临时网络或服务失败，0–3 |
| `SHIPREADY_MODEL_CALL_BUDGET` | 2 | 单次验收的模型请求尝试总数，1–4 |
| `SHIPREADY_MODEL_TOKEN_FIELD` | `max_tokens` | 可选 `max_completion_tokens` 以匹配供应商 |

模型接口需支持 `response_format: {"type":"json_object"}`。ShipReady 会再次验证返回，只接受属于已证实失败项的 ID 和预先定义的类别、优先级。测试覆盖请求格式、越权输出、不安全重定向与失败边界；通过模拟 HTTP 响应的测试不等于已使用真实 API 验证。
