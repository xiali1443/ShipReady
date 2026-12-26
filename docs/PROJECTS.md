# 验收本地单页项目

以下是保留的原单页 HTML 流程。目录或 ZIP、多资源快照、只读源码及已授权的本地服务请看 [新增多文件工作区指南](upgrade/USER.md)。

ShipReady 可以验收你自己的**单个、自包含的 HTML 文件**。例如，把静态小工具的 CSS 和 JS 都内联到 `index.html`，再给想检查的元素加上 `data-testid="…"`。不接入大模型也能实际点击、刷新、读页面文字和取截图。

![自有离线项目验收：保存后刷新，记录仍存在](images/registered-project.png)

## 工作台操作

1. 启动 ShipReady，打开 [本机工作台](http://127.0.0.1:7860)。
2. 点 **导入项目**，填写名称，再选择本地 `.html` 文件和验收清单 `.json`。也可点 **填入离线笔记示例** 一次填好两项。
3. 在弹窗点 **导入项目** 保存，选中项目后点 **运行项目**。每次执行会生成一条新运行，不改动原 HTML。
4. 跑完后打开运行详情，按用例核对预期、真实观测和截图。有一项功能失败时，先验证该项的预期是否正确，再查看修复清单。阻塞或未验证不等于通过。

## 对比同一项目的两个版本

1. 先运行第一版并保留该运行作为基准。不要另建一个项目来导入新版。
2. 在同一项目的「版本历史」中点「添加新版本」，选更新后的 HTML 和相应的 JSON 清单，保存后点「运行项目」。
3. 新运行完成后打开「版本对比」，在「选择基准运行」里选择第一版的运行，再点击「开始比较」。
4. 如果需要重做基准，在「选择项目版本」中选旧版本，再点「运行项目」。重跑会追加运行，不会覆盖原来的报告或截图。

规则保持不变时，真实浏览器的 PASS → FAIL 是回归，FAIL → PASS 是已验证修复。若改了检查类型、目标、输入内容或预期文字，或删了旧用例，会标为不可比，而不是修复。v0.3 保存的旧报告可继续查看；跨版本比较缺少规则记录的历史运行时，要先选它的原版本重跑。

可用 [正常 index.html](../examples/offline-project/index.html) 测第一版，把 [index-regression.html](../examples/offline-project/index-regression.html) 加为新版，**两版都用同一份 [checks.json](../examples/offline-project/checks.json)**。新版故意少了保存到本地存储的步骤：点击后文字看起来更新了，但刷新会丢失。预期对比结果为一项回归（保存后刷新）、四项持续通过。

也可在新版工作台启动后运行 `python examples/offline-project/run_revision_example.py`。它只连接本机，新建一个示例项目，在该项目下跑两版并输出对比地址。

## 下载示例

从同一仓库下载这三个文件：

- [index.html](../examples/offline-project/index.html)：可以用浏览器打开的离线集合点备忘。
- [checks.json](../examples/offline-project/checks.json)：包含五项正常验收；“保存新集合点”实际填表、点保存、刷新并读回文本。
- [checks-negative.json](../examples/offline-project/checks-negative.json)：同一个 HTML，故意期待另一个地点。用于体验失败证据，**不是页面本身有这个缺陷**。

也可在工作台启动后从仓库根目录执行；命令只连接本机 ShipReady，每次提交独立示例项目，不修改原始文件：

```bash
python examples/offline-project/run_example.py
python examples/offline-project/run_example.py --negative
```

前者应得到整体 PASS（5 项通过），后者应得到整体 FAIL（1 项通过、1 项故意不匹配）。终端会显示真实运行 ID 和报告地址；如果浏览器缺失或用例结果不同，命令不会把它当通过。

## 验收项说明

每项始终包含 `id`、`title`、`type`。同一项目里的用例 ID 必须唯一（忽略大小写）；需要定位的元素在该页面里也应只有一个匹配的 `data-testid`。

| 类型 | 还需提供 | 执行行为 |
| --- | --- | --- |
| `visible` | `test_id` | 检查元素实际可见 |
| `text_contains` | `test_id`、`expected` | 检查目标文字包含预期内容，区分大小写 |
| `click_then_text` | `action_test_id`、`test_id`、`expected` | 点击一个元素，然后读另一个目标元素 |
| `fill_click_reload_text` | `input_test_id`、`value`、`action_test_id`、`test_id`、`expected` | 填值、点击、重载页面，然后验证文字 |
| `no_overflow` | 无 | 检查 390 × 844 像素视口下整页没有横向溢出 |

例如，验收刷新后是否保留集合点：

```json
[
  {
    "id": "persist-meeting",
    "title": "保存后刷新仍显示新集合点",
    "type": "fill_click_reload_text",
    "input_test_id": "meeting-input",
    "action_test_id": "save-note",
    "test_id": "meeting-display",
    "value": "09:20 河边咖啡馆",
    "expected": "09:20 河边咖啡馆"
  }
]
```

API 输入上限：HTML 为 UTF-8 编码且不超过 256 KiB，每个版本 1–12 项验收，每个项目最多保存 20 个版本（包含首版）。名称最多 100 字符，标题最多 160，预期文字和输入值各最多 400。用例和元素 ID 以 ASCII 字母或数字开头，最长 64 字符；用例 ID 后续仅用字母、数字、下划线或连字符，并避开 `CON`、`NUL` 等 Windows 保留名。不要填写该检查类型不接受的字段。

## 本地 API

- `POST /api/projects`：提交 JSON 对象 `{"name":"示例","html":"<!doctype html>…","checks":[…]}`，返回新项目元数据。
- `GET /api/projects`：列出已导入项目的元数据，不返回 HTML 原文。
- `GET /api/projects/{id}/revisions`：列出同一项目的版本，最新的在前。
- `POST /api/projects/{id}/revisions`：传入 `html`、`checks` 和当前最新版的 `base_revision` 添加新版。
- `POST /api/projects/{id}/runs`：用 `{}` 验收最新版，或用 `{"revision":"版本摘要"}` 验收指定版本。
- `GET /api/runs/{run_id}`：查看运行、逐项结果和截图文件名；`GET /api/runs/{run_id}/report.html` 查看报告。

## 边界与隐私

此方式只用于**你有权验收的本地页面**。浏览器按明确选择的控件执行有限动作；外网请求被阻止。每个用例有独立的浏览器上下文，所以案例之间不共享登录、Cookie 或本地存储；“刷新后保留”检查在该用例自己的上下文中完成。

导入页面不调用模型，也不发送模型密钥或页面原文；运行记录里的 `mock` 是兼容字段，不代表导入页跑过模拟推理。项目快照保存在本地 `SHIPREADY_DATA_DIR/projects`（默认 `var/shipready/projects`），运行记录与证据也留在本地。重新「导入项目」会创建不同的项目，不能与旧项目对比；要区分前后版本，请用原项目的「添加新版本」。

该功能要求可启用沙箱的 Chromium。浏览器不可用或沙箱无法启用时，项目验收会记录阻塞，不会关闭沙箱继续。这不是外网巡检、任意仓库执行、后端 API 验收或对不可信脚本的完整安全沙箱。外部 CSS/JS、图片、字体、网络服务、登录和打包构建不属于本功能。浏览器也不允许原生表单提交；离线页面可像示例一样用按钮的本地事件处理输入和保存。不要导入含个人信息、密钥或生产数据的页面；本机项目和截图都是实质性记录，导出时检查所包含的内容。
