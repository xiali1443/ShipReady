# ShipReady v2 接口契约（冻结版 1）

## 范围与持久化
v1 原始 /api/* 路由、SQLite schema 2 和历史数据均保留。v2 增量路由均由 API 主控统一挂载 /api/v2；每个模块 router=APIRouter() 不预设 prefix。v2 使用同一配置 SHIPREADY_DATA_DIR 下的独立 upgrade.sqlite3，新建各自前缀的表，事务负责各自记录。文件快照/证据以项目、版本和运行单向绑定。测试必须设置独立临时数据目录；禁止读取/写入正式 var 进行验收。使用 v2_common.data_dir(), connect(), utc_now(), new_id(prefix), error(status,code,detail,field=None)。connect 返回 sqlite3.Connection，调用方必须关闭。

所有请求以本机明确有权的合成测试项目为前提；默认零模型调用。时区为 UTC；路径相对于不可变的项目快照；行号为 1 起始、两端包含。

## 数据类型
- ProjectRevision: project_id, revision, parent_revision, mode, files[], stack[], entry, source_binding。mode: source/static/service/combined; source_binding: verified/unverified/mismatch。files[] 是路径、大小和摘要，不含正文。
- CaseVersion: case_id, case_version, project_id, title, requirement_refs[], preconditions[], steps[], assertions[], oracle_source, review_state, rule_digest。review_state: draft/approved/retired。执行必须固定版本和摘要；任何修改均派生 draft。
- Observation: run_id, revision, case_id, step_id, expected, actual, status, evidence_ids[], trace_refs[]。
- Run: run_id, project_id, revision, functional_status, cases[], observations[], created_at, finished_at。状态 QUEUED/RUNNING/PASS/FAIL/PARTIAL/BLOCKED/UNVERIFIED/CANCELLED；AI 状态独立。
- SourceRef: ref_id, revision, path, symbol, start_line, end_line, snippet_hash, reason, evidence_ids[]。
- Impact: changed_refs[], edges[], affected_features[], recommended_case_ids[], unknowns[]。
- Advice: job_id, run_id, case_id, status, facts[], hypotheses[], suggestions[], source_ref_ids[], evidence_ids[], limitations[]。status queued/running/complete/blocked/cancelled，与功能结果永远独立。

## 领域模块
01:
- GET /projects; POST /projects/import
- POST /projects/{project_id}/revisions; GET /projects/{project_id}/revisions; GET /projects/{project_id}/revisions/{revision}
- GET /projects/{project_id}/revisions/{revision}/diff 与源码安全只读 JSON 路由
- get_revision(project_id,revision)->dict; snapshot_root(project_id,revision)->Path; diff_revisions(project_id,from_revision,to_revision)->dict
02:
- cases 创建、列表、详情、更新派生、批准、停用及导入导出。
- POST /runs 返回 202 和 run_id；GET /runs、GET /runs/{run_id}，取消、比较、报告、证据路由。
- get_run(run_id)->dict; get_case(case_id,case_version=None)->dict; list_cases(project_id)->list[dict]
03:
- GET /runs/{run_id}/source、GET /runs/{run_id}/impact；源码引用详情、复测 POST 新 run。
- analyze_run(run_id)->dict; get_impact(run_id)->dict
04:
- 项目级授权（默认关）、预览、POST /analysis 返回 202 和 job_id、GET /analysis/{job_id}、取消。
- get_analysis(job_id)->dict
05: 前端使用如上路径，具体输入字段由领域 Agent 提供 JSON 样例。旧页面流程保留。
06: 新增 QA 目录及跨模块测试，仅隔离数据。

## 错误与证据
v2 错误统一包含 code、detail、request_id 和可选 field。400/404/409/413/422 要有明确、可读、不反射秘密或用户原始内容的说明。功能结论需有真实运行观察及可校验的证据，缺失证据标 UNVERIFIED，环境问题标 BLOCKED。对比需同项目同用例规则摘要、有完整实际证据。模型建议只引用当前项目已经确认的输入 ID，且不能写入源码、覆盖功能结果或自主执行用例。


## 已确认字段与模块连接（各领域交付后的精确补充）

01 模块 shipready.v2_projects。ProjectRevision 附 name、created_at、ignored:[{path,reason}]、can_run、missing、asset_root、service:{base_url,path_prefix,allowed_methods,authorized}，版本差异 {added:[path],deleted:[path],changed:[path]}。不可变同内容快照可拥有不同 revision 签发号，但 content_digest 必须相同；可回到旧版本，不覆盖旧文件。

02 模块 shipready.v2_cases 和 shipready.v2_runs。steps 的核心字段 step_id、action、target（{test_id} 或 {role,name}）、value、path；API 步骤包含 method；assertions 包含 assertion_id、kind、target、expected、step_id，金额断言以整数分计。oracle_source 必须非空并来自独立依据。观察的 status 采用大写 PASS/FAIL/UNVERIFIED/BLOCKED/CANCELLED。金额差额通过 difference 字段返回。

03 模块 shipready.v2_source。source:
```json
{"run_id":"run_x","project_id":"project_x","revision":"rev_x","source_binding":"verified","source_refs":[],"limitations":[],"candidate_only":true,"candidates":[]}
```
impact:
```json
{"run_id":"run_x","revision":"rev_x","source_binding":"verified","kind":"actual_diff","changed_refs":[],"edges":[],"affected_features":[],"recommended_case_ids":[],"unknowns":[],"expand_regression":false,"limitations":[]}
```
候选不是已证明根因。复测必须创建新运行记录。

04 模块 shipready.v2_analysis + local_analysis。GET/PUT /projects/{id}/analysis-authorization，POST /analysis/preview，POST /analysis（202），GET /analysis/{job_id}，POST /analysis/{job_id}/cancel，GET /analysis?run_id=&project_id=。list_analysis(run_id) 仅读取已保存结果，绝不触发推理。启动/关闭恢复钩子与浏览器队列独立。

## v2 报告

GET /runs/{id}/report.json、report.html、report.pdf、FIX_TASKS.md。
证据 GET /runs/{id}/evidence/{evidence_id}；下载前重新核对当前文件和已保存 SHA-256/大小。报告保留已保存的 saved_functional_status，同时用 report_functional_status 和 case_qualifications 表示此刻证据复核后的可确认结论，缺失或已改变的证据不算 PASS/FAIL。历史记录保持不变。diagnostics 部分独立显示源码候选、预测/真实影响、已保存 AI 建议和局限；任一诊断异常不得阻断实测报告。本地 AI 任务仅由明确授权的 analysis 端点触发，导出不请求模型。

## 共享文件的本地恢复

无 Git 工作树时，00 已有文件原始备份保存在 docs/upgrade/.backup/00，仅为本机恢复使用，禁止上传和提交；不含运行库、日志、密钥、模型、依赖。正式数据不因此次开发写动。隔离的数据升级测试结果与历史正式数据分开。


## 精确请求格式和限制

目录上传 POST /projects/import：{name,mode,entry,files:[{path,content} 或 {path,content_base64}]}。ZIP 用 zip_base64 代替 files；禁止同时提交两种。追加版本 POST /projects/{id}/revisions 传 parent_revision 当前最新版，同一项目名称不变。单个文件 8MiB、总64MiB、压缩 ZIP 24MiB、HTTP body 96MiB，2000 保留文件／10000 上传条目，200项目／每项目100版本。
GET /projects/{id}/diff?from_revision=&to_revision= 或 GET /projects/{id}/revisions/{rev}/diff?from_revision=（默认父版本）；源码 GET /projects/{id}/revisions/{rev}/source?path=relative-path，UTF-8 JSON，最大1MiB；永不作为工作台 origin 下的可执行 HTML 返回。
普通 v2 JSON HTTP body 上限2MiB，批量用例导入28MiB，拒绝重复字段、非有限数字及不支持的 Content-Type；项目上传由导入模块独立限流。

用例 POST /cases、GET /cases?project_id=、GET /cases/{id}?case_version=、PUT /cases/{id}（派生新 draft）、POST /cases/{id}/approve、POST /cases/{id}/retire、POST /cases/{id}/copy、GET /cases/{id}/versions、GET /cases/export?project_id=、POST /cases/import、POST /cases/openapi-draft（本地 OpenAPI JSON 草拟，不请求服务器）。
运行 POST /runs（project_id,revision,case_ids,case_versions 可选版本映射），GET /runs?project_id=、GET /runs/{id}、POST /runs/{id}/cancel、DELETE /runs/{id}（同取消）、GET /runs/{id}/events（SSE after 或 Last-Event-ID）、GET /runs/{id}/compare?baseline_run_id=、GET /runs/{id}/compare.md?baseline_run_id=，报告与证据端点见前文。
完整实时 OpenAPI 由应用 /docs 与 /openapi.json 提供。


GET /health（完整地址 /api/v2/health）显示已挂载领域组件、缺失组件及本地分析为 opt-in；完整六个领域时 status=ok，不代表模型可用或已进行实测。旧 /api/health 保持原样。
