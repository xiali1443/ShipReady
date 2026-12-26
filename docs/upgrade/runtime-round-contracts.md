# 运行态验收、知识覆盖与 SOL Agent 扩展契约

## 基线和边界

本轮从已发布 D2（`b7f5d18f512eb65f774e85534f72fb76073f76be`）加用户本机 SOL 接入的 12 个源码变更开始。191 个公开源文件逐 SHA-256 核验，实际 `.env`、账号凭据/CLI 登录态、运行数据、模型、依赖和未验证产物均不迁移。既有 CLI `sol` 和 `local` provider 保留；新增 `sol_agent` 明确独立，不伪造或替代已授权 CLI。禁止将外部推理视为功能验收，禁止把源码候选当成执行事实，禁止自动运行上传源码或自动部署远端。

所有 v2 router 仍无自身公共前缀，由 `api.py` 统一挂载 `/api/v2`；新领域仅新增前缀表，不破坏历史 schema；报告读取失败必须隔离。开发和验收全部使用独立 `SHIPREADY_DATA_DIR`，以真实合成页面/明确授权回环测试服务为运行目标；默认关闭 SOL、千问与真实模型调用。测试不得使用账号或实际项目私有数据。

## 文件所有权

| 角色 | 本轮独占范围 |
|---|---|
| 00 | `api.py`, `v2_common.py`, `v2_reports.py`, 公共 DTO、依赖/配置与 `docs/upgrade/`；统一注册、隔离、报告与安全交付 |
| 01 | `v2_knowledge.py` 和专项测试：需求版本、人工审批、可追溯覆盖 |
| 02 | `v2_runs.py`, `v2_execution.py`, trace 子模块和专项测试：实际运行时观察、trace 与顺序证据 |
| 03 | `v2_source.py`, `source_index.py`, `impact.py` 等定位子模块和专项测试：从已核验 trace 形成源码候选 |
| 04 | 既有 `v2_analysis.py` / SOL 边界、`v2_agent_analysis.py` 和专项测试：可选 Agent 任务接口、安全校验 |
| 05 | `frontend/src/`, frontend QA：交互闭环、既有界面兼容 |
| 06 | 合成通用车辆竞态样例与独立 QA：真实隔离浏览器和回环 API、盲测、失败退修 |

## 01 需求知识与覆盖

`shipready.v2_knowledge:router`。`POST /knowledge/projects/{project_id}/requirements`（201）正文：`{revision,title,source:{document,paragraph,text,start_line?,end_line?,format?},expected,scope,conflicts,unknowns}`。服务端创建 `draft`，人工 `POST .../{requirement_id}/approve` 需固定 `requirement_version`、完整原文、独立非空 expected/scope、没有未解决冲突/未知。`POST .../{requirement_id}/revisions` 使用 `base_requirement_version` 和目标项目 revision 派生 draft；`GET .../requirements?revision=...`、详情 `?requirement_version=...`、versions、retire 和 `POST .../paragraphs`（原文拆分，不主动推理）。批准的版本不能被覆盖。

需求引用固定 `req_<uuid>@1` 或 `{requirement_id,requirement_version}`。`GET /knowledge/projects/{project_id}/coverage?revision=...&run_id=...` 精确限制在项目、不可变修订和实测运行。返回 `{project_id,revision,run_id,run_selection,counts:{approved_total,mapped_total,PASS,FAIL,NOT_TESTED,UNKNOWN},rows:[{requirement_id,requirement_version,reference,title,status,reason,mapped_cases:[{case_id,case_version,rule_digest,status,reason,observation_refs:[{case_id,case_version,assertion_id,step_id,status,evidence_ids}]}]}],limitations}`。无批准需求、无固定引用或证据缺失时不得伪造 PASS；历史运行不自动跟随新版需求。

## 02/03 运行 trace 与源码候选

`GET /runs/{run_id}/trace` 由 `v2_runs.router` 注册，支持 `case_id`、`kind` 过滤；公开只读函数 `get_trace(run_id,case_id=None,kind=None)` 返回 `{run_id,project_id,revision,events,evidence_ids,limitations,truncated,available_case_ids,missing_case_ids}`。事件各带 `event_id,seq,elapsed_ms,ts,kind,case_id,case_version,step_id,request_id,method,path,status,duration_ms,summary,evidence_id`，按事件类型可附 `source,active_step_id,query,response_fields,observation_ids,observation_evidence_ids,value,value_available,level`；查询、响应字段和值仅在获明确批准的合成 allowlist 下记录，普通报告省略这些值。每用例 trace JSON 重新验证 SHA；可用原证据下载端点 `/runs/{id}/evidence/{evidence_id}` 只读获取。不存在历史记录时明确缺失，不能合成执行 trace。不保存未经批准的网络正文、认证头、凭据、原始 URL/日志及堆栈正文。观测时间与顺序是实际事件线索，不声称完整调用链或覆盖率；旧 observation.trace_refs 仍为 loaded asset 元数据，不是调用栈。

用例新增 `observe`（明确目标，只读观察）与 `wait_requests`（`value:{path,count,method?}`，1–20 次实际完成，安全无查询路径）；不把等待成功本身作为独立业务断言。`trace_policy` 可选且参与固定批准用例版本与规则摘要，仅支持 `{synthetic:true,paths:[],query_values:{},response_values:{},dom_values:[]}`；路径最多30，字段白名单最多8键、每键最多16个安全合成值，DOM最多32个。未经批准的值不采集，不能借 policy 读取敏感字段，默认只采集元数据。

`GET /runs/{run_id}/trace-links`（`shipready.v2_source.get_trace_links`）返回 `{run_id,project_id,revision,source_binding,links:[{event_id,source_ref_id,path,symbol,start_line,end_line,snippet_hash,kind,basis,confidence,limitations,evidence_ids,case_id}],runtime_relations,unknowns,candidate_only:true,coverage_confirmed:false,backend_execution:"unknown"}`；来源快照路径、行号和 hash 须重新核验。`runtime_relations` 可保存同一请求的请求/响应事件和同用例同方法路径的真实乱序到达顺序；明确区分顺序观察和页面状态/实测断言。只读静态/运行线索的候选连接，绝非已证明代码级归因或执行覆盖。源和运行未核实时明确限制，禁止虚构关系。

## 04 独立 Agent 任务

`v2_agent_analysis` 子 router 由 `v2_analysis.router` 注册。`POST /analysis/agent/preview`、`POST /analysis/agent/jobs`（202）、`GET /analysis/agent/jobs/{id}`、`GET /analysis/agent/jobs?project_id=...&run_id=...`、`POST /analysis/agent/jobs/{id}/claim|submit|cancel`。请求使用既有 AnalysisRequest（provider 为 `sol_agent`；须项目授权、逐任务 cloud_consent、preview_digest）。任务只提交当前项目经裁剪的确认规则和核验证据；主控另行执行已授权 Agent 工作。claim capability 只返回创建/领取动作并由可信本地主控持有；不得写入普通 GET、报告、日志或导出。提交严格使用短 ID 输出，服务端按原有严格 schema/引用/前后源码匹配、证据白名单和输入 digest 校验；不得修改源码或功能裁决。未核验来源的 T3/T4 保持 D2 的零调用保守行为。`list_agent_analysis(run_id)` 和普通 GET 只返回已验证扁平建议字段与 job 元信息；`worker_model` 是 worker 声明，`model_verified=false`，不把未验证名称或耗时/token/calls 当成可信实际模型指标。默认关，真实调用需独立许可。

T3/T5 工单可由用户明确勾选 `include_runtime_trace:true`（默认 `false`）。可选摘要必须绑定同一当前运行、修订和固定用例、证据 SHA 已复核；仅提供受限客户端事件时序与来源标签，不传原始请求/响应、查询值、控制台正文、私人数据或推理因果假设。摘要采用独立短引用 `TR1`，只在实际纳入摘要后许可独立可选 `trace_evidence_ids`，不得替代功能证据与源码引用。预览 digest 与工单摘要、已核验证据及实际 wire 严格绑定；预算不足、未核实源码、无证据时明确 omitted/unavailable/not_sent，保持原功能证据/原路径。用户关闭时既有 wire/schema保持不变；摘要不参与功能 verdict。

## 报告原则

JSON/HTML/PDF/FIX_TASKS 持续保留旧实测结果、证据完整性与原报告的判定规则。新增 coverage、runtime trace、trace-source 候选和 Agent 工单结果为独立只读附录，具明确来源标签、验证限制和数据范围；任一模块失败不阻断历史报告。禁止导出 claim capability、隐私配置、原始网络正文、截图之外的未核实证据或任何实际推理请求。

报告仅调用 `list_agent_analysis_readonly(run_id)`：SQLite 只读连接，缺失表视为未记录，过期状态在读取时派生，不初始化表、不更新工单和能力字段。
