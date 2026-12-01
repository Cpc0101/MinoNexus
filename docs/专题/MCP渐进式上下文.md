# MCP 渐进式上下文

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

`testing_plan` 的逐例证据留 Workbench，对话只发批次摘要、重要变化和报告链接；legacy 的完整回执按 receipt_id 去重。两者不能混为“每次查询都重发全量回执”。

MCP 回包/审计记录的 `context_usage` 只统计参数和原始载荷字节，`external_agent_tokens=null`。它不是模型 token/费用估算；外层客户端真实用量与 Scout `model/result.usage` 分开核算。

源码中的 Codex hooks 同时展开 `tool_invoke`，保持原 execute-only 保护和检查点。每个人工激活轮次保留独立预算：200 次工具调用、250,000 输入/输出文本字符、1,800 秒，以及既有 32 次续跑/2 次停滞限制。图片 base64 不当作文本 token。状态变化不重置总预算；人工新消息后的显式原任务恢复才重置。预算耗尽允许上报 final=false 检查点，不取消执行器、不宣称 completed。

## 验证与生效

```sh
python -B tools/check_progressive_mcp.py
python -B tools/check_mcp_boundaries.py
python -B tools/check_nexus_record_sync.py
python -B tools/check_batch_progress.py
```

这些检查使用临时数据库/合成记录或进程内 HTTP 客户端，不启动真机测试，不接触业务库。

源码变更需发布/重启 Nexus 后客户端重连 MCP；本机已安装技能和 hooks 不会因仓库编辑自动更新。安装刷新仍需用户明确确认，必要时开启新客户端会话。当前会话已展开的旧工具说明不会被服务端追溯删除。
