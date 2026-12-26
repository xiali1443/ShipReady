# 升级任务及文件所有权

| 角色 | 责任边界 | 给谁 | 最小验收 |
| --- | --- | --- | --- |
| 00 主控 | api.py、db.py、orchestrator.py、comparison.py、comparison_notes.py、report_exports.py、v2_common.py、公共DTO、根依赖/配置、docs/upgrade | 全员 | 新旧入口兼容、v2 统一挂载和隔离、导出安全 |
| 01 导入 | projects.py + 独立 v2 导入/快照/目标/路由模块及单测 | 02/03/05 | ZIP/目录、多文件快照、路径安全、版本不可变 |
| 02 执行 | project_flow.py、project_runner.py + v2 用例/执行/运行路由及单测 | 03/04/05 | 草稿批准、真实浏览器、完整证据、规则摘要、局部/全量运行 |
| 03 定位 | 新增 source_index/impact 模块及单测 | 04/05 | 真正源码范围、影响路径和明确未知项 |
| 04 AI | model_gateway.py、新增 local_analysis、提示词及单测 | 05 | 默认零调用、授权、独立状态、严格引用 |
| 05 UI | frontend/src、frontend/qa、frontend/package.json/锁文件 | 用户/06 | 中文操作闭环、旧功能、真实联调、构建 |
| 06 QA | qa/upgrade、examples/upgrade、tests/test_upgrade_*.py、验收记录 | 00/责任人 | 独立基线、盲测、G01-G13、故障分级、复测 |

非 Git 源码，所有已有源码更改之前复制原始文件到独立备份目录；不备份或修改正式 var。共享文件只能由 00 改。各角色交付时汇报真实命令、计数、证据、局限。
