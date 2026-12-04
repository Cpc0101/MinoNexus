# MCP 渐进式上下文

2026-12-04 工作树的 provider 调用已移至 Agent 官方原生工具；integration_entries 是入口目录，source_deliver/source_write_receipt 接收资料和原写读回执。旧 case_sheet_writeback/case_sheet_reconcile 等 provider 执行工具 disabled，历史 HTTP GET 只读 SQL，不做远端核对。当前开发回归已通过，不代表线上/业务验收；多环境候选、历史 unknown 桥接及逐例预览边界见 [原生资料与质量规范](../架构/原生资料与质量规范.md#6-已知验证与边界)。

## 首屏与按需工具

默认 `MINO_MCP_TOOL_MODE=progressive`。`tools/list` 只暴露 `agent_guide`、`agent_workflow_get`、`task_snapshot`、`task_wait`、`tool_search`、`tool_invoke` 六个入口；不要求客户端支持动态工具注册或服务端推送。

1. `tool_search(query="case_run", limit=5)` 或 `group="agent_workflow"` 返回名称/短描述/风险提示，不携带全部 schema。
2. `tool_search(name="case_run")` 返回该工具完整 `inputSchema` 和 `schema_hash`。缓存它。
3. `tool_invoke(name="case_run", arguments={...}, schema_hash="...", agent_task_id="...")` 调用原实现。

目录按名称排序，分页带 `offset/limit/catalog_version`。目录变化返回 `catalog_changed`，不能沿用旧页拼全集。指定 schema_hash 与现行定义不一致时，调用在执行前被拒绝。网关不能调用自身；只能访问原 MCP 目录里的工具，不能扩大为全量 OpenAPI。

网关在进入 `tracked_mcp` 前解析原工具名，因此任务绑定、可见启动声明、来源锁定、项目权限、幂等、资源隔离和审计仍按原工具执行。`arguments.agent_task_id` 与外层绑定冲突时拒绝。网关的静态风险注解取保守值，不能把所有原工具标成只读。

旧客户端直接 `tools/call` 原工具名继续有效。需要完整首屏的兼容客户端可设置 `MINO_MCP_TOOL_MODE=full` 后重启；该模式不再重复完整 instructions。正常运行不要枚举所有目录页，只有目录审计才需要完整遍历。

## 规则按阶段加载

`initialize.instructions` 只给短入口和硬边界。`agent_guide` 默认 brief 提供阶段索引，不再一次返回全部流程。

- `section=routing/startup/execution/boundaries/reporting/workflow/knowledge` 读取对应规则。
- `section=extensions, topic=api/network_conditions/...` 只读一个扩展。
- `section=rules` 返回完整公共规则；`detail=full` 保留完整兼容响应，只在明确需要时读取。

本地技能同样分为短 `SKILL.md` 和按主题的 references。翻译是参考，不是额外技能入口；不同时预读英中两套文件。

## 任务摘要、分页、证据

1. `task_snapshot(view=summary)` 返回计数、版本、执行/隔离状态，不返回用例正文。
2. `task_wait(task_id, after_version, timeout_sec<=30)` 等待变化或终态，始终只返回摘要。未变化时保留旧检查点，不重复读原文、workflow 或事件。
3. 有变化且需要结论时，`task_snapshot(view=page,status=fail,offset=0,limit=20)` 读取必要页，沿 `next_offset/has_more` 前进。每页约 24 KiB 以内，低于 MCP 64 KiB 传输预算。
4. 单例正文/阶段过大时明确返回 `projection_omitted` 和原 session 的取证入口，不把省略误当成完整证据。Debug session 单独带分页位置。
5. 需要断言/归因时读原 Scout `session_record/session_events`；视觉要求或结构证据不足才读截图/artifact。节点离线和未知写结果保留原状态。

版本不因 elapsed_ms 的展示变化而变化；结论、证据摘要、隔离和调试命令变化仍改变版本。过滤/分页/summary 视图共享同一任务版本。终态不等于通过，完整范围通过仍须来源绑定和封存断言。

当前 MCP 没有服务端推送，也不能主动唤醒外部 Agent。长轮询减少重复内容，但不能承诺消除客户端每次等待后的模型轮次；支持工具编排的客户端可以在同一编排单元内聚合无变化等待，只把实质变化交给模型。

## 回执与用量

### 锁定工作流的绑定恢复

`agent_workflow_get(section=execution|work_package)` 保留旧 `next_action.action=blocked` 和原 `reason_code`；可恢复的绑定缺口另返回结构化 `recovery` / `required_action`（首项同时携带，execution 的其他缺口项带各自 required_action 及 recovery.guide_ref 指向共享 recovery_guides，避免20项重复恢复正文撑爆MCP预算）。`blocked` 仍禁止直接派单，不等于脚本不存在或任务已结束。work package保留作者原文、源read_id、工作流revision与已有仓库配置；source_case现带content_hash/source_ref/text_hash，完整原文才可交给mino prepare_case_binding.py生成native_snapshot，省略/partial拒绝；`resources.script_existence=unknown_not_inspected` 明确 Nexus 没有检查本地脚本文件。

- `script_binding_missing`：先 `inspect_existing_repo`，核对原仓库、用例映射和固定 SHA。存在则通过 `agent_workflow_init` 给**同一 workflow_id** 补充经过核验的 reuse_plan，保留原 source_read_id、scope、selection、目标矩阵及已锁定绑定；不是创建新工作流。不存在才编写同一锁定原文中的已有手工用例，不重新设计需求或缩小全集；无法检查仓库时报告实际缺口，不擅自编写。
- 新 case_first 且无 testing_plan 的当前例可通过 `agent_workflow_script_binding` 登记 environment/unit 的路径、固定SHA和证据，expected_revision 是该绑定修订；完整原 source/expected_units 不变。已有完整 testing_plan 不被拆分，旧在途/unknown 仍先核对，不能把缺 binding 等同于已证明缺文件。显式倒序/20项阻塞预览/smoke/strict_wait已由核心128 HTTP覆盖，预览不能代表全集。
- 原 Agent task 为 `execute_only` 时，确认脚本缺失后先调用 `agent_task_reconfigure(task_id,event_id,expected_revision,intent='full',activity_plan,summary)` 审计改模式。task_id 来自原关联任务，revision 来自 `agent_task_get`，不是 workflow revision；保留原活动并在验证前加入 authoring。取得当前 schema、成功写入审计后才编写；接口不可用则保留明确缺口，不能重建任务、重新 start 或直接上报 authoring 绕过限制。封存脚本代次确需变更时另走现有 `agent_workflow_execution(action=revise_script)`，不原地覆盖旧 SHA/结论。
  - 实际仓库检查证明文件缺失/需修复，但 coverage 已 implemented 或原 authoring 已 complete 时，核对原任务 `authoring_recovery` 的 scope workflow_id/source_read_id 许可；没有许可则对同一原任务审计 full+authoring reconfigure。随后使用 `agent_workflow_start(workflow_id,attempt_id,unit,stage='authoring',action,repair_script=true,evidence=非空实际检查引用)` 开始修复；不是伪造 requirement impact，不解锁 analysis，不改原手工用例、目录身份或扩大 case IDs。新修复仍保留原在途、未知写及预算守卫，完成后需要新的正式回执。
- 源缺失/身份不一致先 `classify_source_mismatch`：将**用户原消息**的源身份与候选 workflow 的 kind/source_id/generation、文件/表格引用、哈希、read_id、完整用例集合核对。同项目、同标题、最近列表项不证明同任务；首次消息没有 workflow ID 也不等于恢复旧任务。用户明确 HawW12 时不能挑同项目的旧 CSV 工作流，更不能删除用户源筛选使旧 workflow 看似匹配。
  - `mislinked_workflow`：把错误 scope 关联用 `agent_task_link(kind=workflow,reference=原ID,relation=reference,event_id,expected_revision)` 降为参考，或 `agent_task_unlink(task_id,event_id,kind=workflow,reference=原ID,expected_revision)` 审计解除；每次写前从 `agent_task_get` 取当前 task revision，事件身份稳定。只改关联，不删除旧 workflow/回执，不取消在途 run/解除未知写隔离。核实真正匹配用户源及锁定全集的 workflow 后，再以 `relation=scope` 关联；不能只凭项目/标题选取。源恢复不再默认 resume 错误的候选 ID。
  - `new_qa_task_without_matching_lock`：明确新 QA 请求且没有已验证匹配锁，才读取**新请求的明确源**：外部 provider 用 Agent 原生工具完整机器读取后 `source_deliver`；已有文件/用例 API 仍用当前受支持的来源读取。以成功 read_id 与完整 ID 清单 `agent_workflow_init` 锁范围，不调用已退役的节点 sheets/CLI 代理。不继承无关旧 CSV workflow 的 execute_only/selection/revision 限制；本轮任务若误登记 execute_only，编写前审计 reconfigure 为 full。来源注册冲突原样报告，不迁移旧源来消除冲突。
  - `same_task_source_change`：原任务身份已核实且用户确认真正改源，保留旧锁并报告当前不支持的迁移缺口。HTTP source PUT/confirm_rebind 改注册源/generation，**不改 workflow 的 source_read_id/expected_units**；impact 也只登记影响建议。不得反复 PUT/init 形成死循环，不编造迁移接口。
  - `same_task_binding_gap`：仅在原任务/源身份确认未变且现有 `PUT /project/{project_id}/case-sources/{source_id}` 可保持旧锁及成功读取时，走 Workbench/已认证 API，传真实 kind/requirement_id/configuration/expected_generation，需要时 confirm_rebind。修复会变更 generation/content/read 或核对一次后仍不匹配就报告缺口。只有用户核实确为请求筛选笔误时才修筛选；CSV/file 与 Feishu/sheets 不因缺绑定互换。
- `execution_state` 只提供有界在途 attempt / 未知写引用与总数，超过预览量时 `complete=false`，按原工作流分页继续核对。先处理原在途调用和 execution 回执，未知写不重放、隔离不释放；首项的未知写/活动 attempt 不被其他 ready 分项覆盖。恢复不清空原 attempts/task_contexts/receipts。
- 连续两次无推进读取后停止空转并报告具体缺口，保留 pending 工作，不宣称 completed/cancelled；写结果未知先查询原请求，重复写复用同一身份，明确并发冲突后读取当前 revision 并重新核对同一范围。恢复后按原排序/目标/源筛选重新读取 execution 投影。

### 明确授权复测历史结果

`section=execution|work_package` 可同时传 `rerun_case_ids`（1–1000 个、按 case_order 排序的唯一 ID 列表，与 expected_units 锁定上限一致，不受输出 limit 限制）和本次稳定 `rerun_request_id`。这是人工明确复测的**只读查询**，不派单、不登记新 run、不改旧报告。默认查询继续过滤 closed；复测查询只投影指定锁内 ID。缺授权 ID、重复/越界 ID、批次乱序、报告/游标/非 live section 查询均拒绝。

已 settled 的唯一分项可返回 `next_action.action=run_full_manifest` 及 `run`：固定 plan_part_id/revision/case_matrix、质量绑定、预算和新 client_request_id；复测不能因为旧 disposition=bug 被挡死。请求必须明确覆盖分项全部 case IDs，不隐式扩大到未授权用例；物理逐例排序不能绕过既有 case-serial 限制。尚未 settled、原 part 任一在途或未知写、准备/依赖缺口及 max_full_runs 用尽仍 wait/reconcile/blocked。

新计划省略 `max_full_runs` 时不累计封顶；历史计划中已持久化的限额仍有效。遇到旧限额或显式限额时，按原工作流调用 `agent_workflow_execution(execution.action=adjust_budget)`，携带审批引用、说明、幂等 request_id 和最新 control revision。分项可提高 `max_full_runs` 或以 null 移除该限额；调查预算可调整 `stage_budget`、`total_budget` 或将 `time_budget_policy` 改为 advisory。调整只更新控制记录，不改源、计划哈希、脚本提交或已准入任务。未知派单先按原 `client_request_id` 调用只读 `task_admission`；未找到不是重跑依据。


client_request_id 由 workflow/source/plan/part/target/SHA 和 rerun_request_id 固定计算，**不含不断增长的 previous_tasks**；同次查询保持一致，另一次复测要新 ID。实际调用既有 `case_run` 后，同 ID 查询核对原 RunAdmission：在途等待，未知仍核对；完整 manifest 已结束但尚未逐行 judged/executed/evidence_bound/receipt_id 或 SHA/目标不匹配时仍 review_formal 与原 task_id。完整当前回执判定后不再重复 review_formal：原生来源返回服务端 writeback_candidates；需交付时 next_action.required_action 发现 integration_entries，arguments 只给有效 project_id，另 receipt_context 保留 workflow/case/provider/source_ref/receipt_set_hash/verdict。Agent 先原生写入和读回，再补齐稳定 request_id、operation/status、原写读引用与哈希提交 source_write_receipt；不拿不完整上下文直接调用 receipt。unknown 只能原生只读核对后以 reconciles_request_id 追加，不调用已退役的 case_sheet_reconcile，不把旧 SQL 读取当远端核对。新交付候选聚合全部所需正式目标；历史writing/unknown核对沿原快照/正式身份桥接，新receipt不覆盖原账本或确认当前新run的交付。unknown登记必须有非空write_reference/expected_hash；native核对直接比较原NativeDelivery immutable identity，不依赖后来source current/formal候选；同request在刷新前返回原receipt。上述恢复/候选边界已由核心128 HTTP覆盖；普通非原生来源仍保持原报告/证据边界。若旧复测 admission 已被更新完整 run 取代或其他锁定目标未闭合，required_action 明确返回移除 rerun_case_ids/rerun_request_id 的正常 execution 查询；不从旧回执猜结论、不重复派单。调用者保持本次配方及 case_run 的其他目标/资源参数，不能改变内容重用写 ID。旧回执和封存报告保留，最新完整 run 仍按既有规则决定当前结论。

`pending` 应基于本次完整请求集合中尚需 run/wait/review/recovery 与 unresolved/unconfirmed 交付的并集，而不是 items/writeback_candidates 的有界长度。20项阻塞预览不裁完整pending集合，原生聚合与该边界已由核心128 HTTP覆盖；不能从 pending=0 或预览空页独自认定完整清单已交付，应核对原锁、完整正式判定和原写回执，保留未闭合缺口。

无 testing_plan 的 legacy 投影返回 `legacy_rerun_requires_original_run_recipe`，只给已匹配目标的原 task_get 引用，要求读取实际配置/输入/固定 SHA 后明确 case_run 复用原配方并使用新 client_request_id；不猜空输入，不冒称存在封存 manifest 或同等有限全量复测准入。

`testing_plan` 的逐例证据留 Workbench，对话只发批次摘要、重要变化和报告链接；legacy 的完整回执按 receipt_id 去重。两者不能混为“每次查询都重发全量回执”。

MCP 回包/审计记录的 `context_usage` 只统计参数和原始载荷字节，`external_agent_tokens=null`。它不是模型 token/费用估算；外层客户端真实用量与 Scout `model/result.usage` 分开核算。

源码中的 Codex hooks 同时展开 `tool_invoke`，保持原 execute-only 保护和检查点。每个人工激活轮次保留独立预算：200 次工具调用、250,000 输入/输出文本字符、1,800 秒，以及既有 32 次续跑/2 次停滞限制。图片 base64 不当作文本 token。状态变化不重置总预算；人工新消息后的显式原任务恢复才重置。预算耗尽允许上报 final=false 检查点，不取消执行器、不宣称 completed。

### 业务答案不是自动接续

agent_task_question 按 category/workflow/affected_units/conditions 指纹去重，blocks_task=false 允许独立例继续；tool_end按blocks_task及resolved判断全任务等待，保留paused，96纯契约 + 66 HTTP业务问题回归通过。工具回包附 answer_inbox 摘要，Agent 在批次/工具边界增量读 agent_task_inbox，以 next_seq/has_more 续读原事件页；先 acknowledge，再 verify_answer 用实际证据接受或拒绝。accepted 才解决对应 business_gap，拒绝重开并保留答案历史；不解除 unknown 隔离、不改源预期。auto_wakeup=false，不承诺外部客户端自动醒来。在途新增business_gap参与coverage及final封存门禁，报告保留业务缺口/原生写与阻塞；相应final封存回归已通过。

## 验证与生效

```sh
python -B tools/check_progressive_mcp.py
python -B tools/check_mcp_boundaries.py
python -B tools/check_nexus_record_sync.py
python -B tools/check_batch_progress.py
```

这些检查使用临时数据库/合成记录或进程内 HTTP 客户端，不启动真机测试，不接触业务库。

上述为开发检查入口，不自动继承其历史结果。本轮原生资料/问题/标准回归、178 YAML实际loader、216 skills、14 helpers及Workbench 20/20 + 7截图的真实日志统一记入 [mino开发实现记录](../../../mino/docs/development/native-quality-case-first-2026-12-04.md)，开发回归不代替业务结论。

源码变更需发布/重启 Nexus 后客户端重连 MCP；本机已安装技能和 hooks 不会因仓库编辑自动更新。安装刷新仍需用户明确确认，必要时开启新客户端会话。当前会话已展开的旧工具说明不会被服务端追溯删除。
