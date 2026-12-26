# 第二轮：服务自报 Span 与批准 API 实测覆盖契约

## 范围与生命周期

本轮为上一轮已验 runtime/knowledge/SOL Agent 工作区的持续增量。上一轮私有源码包 223 个源码/构建文件逐 SHA-256 核验；原前次源码与历史业务数据不变。现有本地千问、SOL CLI、SOL Agent 工单、需求覆盖、真实客户端 trace、证据复核和旧界面全部保留。本轮不连接真实外部模型、不执行任意导入代码、不自动部署目标、不将工作台暴露公网。

每个新增 v2 领域由 `api.py` 挂载 `/api/v2`，不修改 v1 路由。各领域使用独立前缀表和严格项目/修订/固定版本关联；默认关闭后端自报 trace，两份授权均要固定在实际运行的已批准配置中。不能根据模型建议、静态分析或服务自报日志更新功能 PASS/FAIL；历史证据保持原状态，报告的当前核验视图可降级未知。

## 文件所有权

| 角色 | 本轮领域 |
| --- | --- |
| 00 | `api.py`、`v2_common.py`、`v2_reports.py`、公共 DTO、依赖及文档、精确集成与发布 |
| 01 | `v2_projects.py` 服务登记授权、API inventory 独立模块与测试、固定版本人工审批、实际观察覆盖 |
| 02 | `v2_cases.py` 已批准 trace policy、`v2_execution.py`/`v2_runs.py`/runtime trace 采集和验证、独立测试 |
| 03 | `backend_trace_sdk.py` 自愿服务 SDK、兼容的 trace-links 关系、安全测试 |
| 05 | 前端服务授权、API inventory 与独立覆盖、服务自报 span 清晰标签、真实浏览器回归 |
| 06 | 独立真回环服务和合成样例、正反例、先前工作区回归与脱敏验收报告 |

## 后端自报 Trace 协议（v1）

- 服务登记 `backend_trace_authorized` 默认 `false`；批准用例 `trace_policy.backend_trace` 默认 `false`。该策略仍受 `trace_policy.synthetic=true` 合成数据限制，可使用 `backend_trace_names` 精确批准有限安全静态标签（最长32项，不允许重复/敏感名称；未批准额外名称时仅允许通用默认标签）。只有两项明确为真、目标仍属于登记并授权的回环服务、当前 revision/run/case 保持一致时，平台才为转发的实际请求生成随机关联 ID（`rq_` 加32位小写十六进制），插入请求头 `X-ShipReady-Trace-Request`。静态快照、外部未登记目标、重定向越界、未授权项目/用例/服务不得获得该头。不能信任用户或页面自带同名头。
- 自愿登记服务可以使用 `BackendTraceMiddleware(allowed_spans={...})` 与 `with span(name, kind='service')`。SDK 仅记录预声明、有限、无敏感数据的静态标签，不自动采集 SQL、请求体、响应体、查询参数、认证头、日志、栈正文或任意代码。没有合法请求关联 ID 则不返回 trace；SDK 不是包级全量 APM 或分布式追踪。
- 响应头 `X-ShipReady-Trace` 是 base64url 编码的有限 JSON，`{version:1,request_id,spans:[{span_id,parent_id,name,kind,start_offset_ms,end_offset_ms,status}],truncated}`。限定 32 spans、12 KiB 编码/8 KiB 解码；禁止额外字段，校验 exact request ID、有限时间、唯一 ID、父子存在并嵌套、有效顺序、状态和字面标签安全。错误、缺失、过大、截断、伪造跨 run/case/request 或不完整内容必须记录局限，绝不自行制造 span 或推断后台执行覆盖。关联 ID 仅表示同一真实请求的服务自报元数据，不证明代码实际执行、DB 操作真实性、业务正确性或第三方身份。
- 客户端独立采集器验证请求/终态、证据归属和 hash；后端 self-report 始终标 `service_reported`（证据性质与客户端独立观察分开），即使关联 ID 与字段形式有效也不能升级为独立真实性证明。`get_trace`、trace-links、报告与界面保持相同不确定性标签，缺失历史 trace 可安全降级，不从静态源码构造运行 span。

`GET /runs/{run_id}/trace` 仍为当前运行经证据完整性复核的只读视图，新增 `backend_trace_enabled_case_ids`、`backend_trace_received_case_ids` 与可用的 invalid/missing case IDs。`backend_trace_received`（`status:RECEIVED, basis:service_reported, span_count, service_truncated`）、`backend_trace_invalid`（`status:INVALID,basis:client_observed,reason` 枚举）、`backend_trace_missing`（`status:MISSING,basis:client_observed,reason` 枚举）、`backend_span`（`basis:service_reported,span_id,parent_id,name,span_kind,start_offset_ms,end_offset_ms,status:ok|error|cancelled,duration_ms`）保留当前 run/case、真实关联请求 ID 与证据 ID。后端 span 时间为服务自报相对偏移，客户端 receipt/seq 为真实观察；无/拒绝自报是客户端观察，不代表服务实际缺少执行。报告分开两种性质，不将 span 混入独立客户端功能证据。

`GET /runs/{run_id}/trace-links` 可新增只读 `runtime_relations.kind=service_reported_span`，以当前同一真实上游请求/响应的 `request_event_id,response_event_id,envelope_event_id,event_id,request_seq,response_seq,span_event_seq`、固定用例和 `span_id,parent_id` 及受限时间/标签、证据 ID 关联。`basis=service_reported`、`candidate_only=true`、`coverage_confirmed=false`、`backend_execution=service_reported_not_independently_verified`、`source_ref_id=null`；不凭名称推断源码位置。顶层 `backend_observation` 专属授权及接收/缺失/无效/截断的可靠观察计数，`basis=service_reported_only,coverage_confirmed=false,backend_execution=unknown`。原客户端真实时序关联保持原协议。

## API Inventory 与覆盖

支持人工登记或本地提供的 OpenAPI JSON 的受限草稿导入。不得请求任意外部 OpenAPI 地址，不自动执行接口或认证。每一条 API 规则固定项目、修订、方法、路由及版本，人工审核后才进入批准清单；不把文档收录率、静态命中或未批准草稿标记为运行覆盖。覆盖只能来自固定 revision/run 的实际 trace 请求/终态和证据复核，严格区分已观察成功响应、错误/超时、未测、未知/缺失/截断、歧义路由；HTTP 200 只表示协议观察，不代表独立业务断言 PASS。不能将不同项目、修订、运行或规则版本的证据混用。具体 router/DTO 以01确认后的本契约附录为准。

`shipready.v2_api_coverage:router` 由 API 主控统一挂载。下列路径以 `/knowledge/projects/{project_id}` 为公共域后缀：

- `POST /api-inventory/import`（201）`{revision,document,openapi:object}`；`POST /api-inventory`（201）人工 `{revision,document,endpoints:[{method,path_template,operation_id?,purpose?}]}`。两种路径均仅生成草稿，不下载外部文档；可同时提供 `inventory_id,base_version` 派生新版（成对而非单独）。
- `GET /api-inventory?revision=` 列表及 GET `/api-inventory/{inventory_id}?version=1` 详情：`{inventory_id,version,project_id,revision,document,review_state,entries:[{endpoint_id,method,path_template,operation_id,purpose,reference}],current_approved_version,ignored}`。`POST /api-inventory/{inventory_id}/approve` 与 `/retire` 需要固定 `{version:1}`。已批准版本独立留存，不覆盖旧记录。
- `GET /api-coverage?revision=&run_id=`；报告只读函数 `get_api_coverage(project_id,revision,run_id=None)`。返回 `{project_id,revision,run_id,run_selection,trace_available,trace_truncated,counts:{approved_total,OBSERVED_HTTP_SUCCESS,OBSERVED_HTTP_ERROR,NOT_TESTED,INCOMPLETE,UNKNOWN},rows:[{inventory_id,version,endpoint_id,reference,method,path_template,status,reason,requests:[{request_id,case_id,method,path,http_status,forwarded,completed,trace_refs:[{event_id,evidence_id,kind,seq}]}]}],limitations}`。只匹配实际 API 步骤或浏览器 fetch/xhr 真正上游请求与完成终态，未选、修订不符、路径歧义、隐私隐藏或缺失证据保守未知，不把任何 HTTP 状态称为业务 PASS。

## 验收与报告

真实隔离目标服务用于复现正常 span、嵌套、未授权、不响应、错误关联、超限/恶意内容和篡改；实际 API 请求正常/异常/未覆盖/路径歧义、不同版本、缺失证据、功能 FAIL 保持。报告 JSON/HTML/PDF/FIX_TASKS 将服务自报 span 和批准 API 观察覆盖分置独立附录，禁止敏感输出，缺失模块或证据不改变功能验收裁决。只要无额外明确授权，模型路径一律关闭；本轮模型输出不参与验收。
