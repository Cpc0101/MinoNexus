# Agent 资料读取与恢复修复

修复范围：Hi3D Fast 促销任务报告的 P0-1～P1-7。只修改产品与 hooks 源码；不恢复业务工作流，不修改原任务资料、基线、执行或租约。

## 修复契约

| 问题 | 实现与边界 |
| --- | --- |
| P0-1 429 | Scout CLI 的结构化 429 / 飞书 99991400 和错误文本保留限流状态及等待秒数；Nexus 透传 HTTP Retry-After，MCP 返回 retry_after、wait_hint、automatic_replay_allowed=false。worker 拒绝在开始前返回等待提示，已开始的 deadline 仍保持结果未知。hooks 在 retry_at 前拒绝下一次 MCP 调用，三次连续限流保留 blocked receipt；不会在 hook 进程里长时间 sleep，也不会自动重放写操作。**客户端模型/代理层中止且没有 PostToolUse 的错误不在此修复保证内。** |
| P0-2 大资料完整性 | quality_document_save 支持连续字符块；服务端合并，校验位置、固定总长度及 SHA256。最后一块校验通过才允许 complete。发布失败返回具体资料修订、已收字符、缺失区间；无法确认原文覆盖时 coverage_known=false，不编造缺失 block。未放宽完整性门禁。 |
| P0-3 ID | task_snapshot 的 task_id 是 Scout 执行任务 ID；agent_task_id 只表示 Agent 看板绑定。404 和 MCP hint 均说明看板 ID 应通过 agent_task_get(task_id=看板ID) 读取，不混用命名空间。 |
| P1-4 绑定 | 继续使用显式修订 pin，避免改变已发布基线。绑定读取和写回返回 stale、latest_revision_id、expected_revision_id、rebind_required。冲突明确给出现有绑定修订，再由调用者显式重绑。 |
| P1-5 文档分页 | 飞书 docs +fetch 的适配器支持 options.offset、max-chars、expected-content-hash，返回 total_chars、next_offset、content_sha256、truncated。后续页必须带相同 hash；正文变化返回 409，不合并不同快照。原生读取仍有 200,000 字节上限，超限明确返回 total_chars=null / truncated=true。 |
| P1-6 schema | SessionStart(compact) 注入有界 name→schema_hash 表；agent_context cache --name 可取原 inputSchema，无须重新 tool_search。仅失效实际返回 tool_schema_changed 的工具；安装指纹变化仍正常失效缓存。 |
| P1-7 checkpoint | 成功写回保留 last_success 的修订、时间与安全引用；无进展 checkpoint、compaction 和停止回执均带 next_tool。分块资料未读齐时建议继续原 offset/hash，而不是提前绑定、发布。支持显式 next_tool={tool,arguments}。 |

## 连续读写

1. `cli_query(plugin="feishu",command=["docs","+fetch"],options={"doc":文档链接,"scope":"section","max-chars":4000})`。
2. 保存第一页的 `content_sha256` 和 `total_chars`，后续使用返回的 `next_offset`，同时传 `expected-content-hash`。字符偏移按 Unicode 字符计数，不按 UTF-8 字节数计数。
3. 将每页实际正文传入 `quality_document_save`：`content_offset`、`content_total_chars`、`content_sha256`、稳定 `request_id`、`content`、`title`、`source_url`、真实 provenance。首块 offset=0；后续还要传前次返回的 document_id 和 expected_revision。
4. 中间块 completeness=partial；最后一块才传 complete。相同请求重读原回执；结果未知时不替换请求 ID。已明确拒绝且前置资料变化后的发布属于新请求，不复用拒绝回执。
5. 读取 `quality_requirement_documents`，以当前绑定 `expected_revision_id` 关联最终修订。已经发布的基线继续固定原 manifest。

CLI 返回 `content_format=cli_json` 时，字符/hash 对应完整 CLI JSON 的规范表示；不要当成原文字符计数。不能解析或超出原生预算时应缩小 section，不标 complete。

## 已执行的验证入口

- `/Users/changpengcheng/code/mino/skills/mino/tests/`：unittest 全量 hooks 回归，使用临时安装目录、合成会话及本地回执。
- `/Users/changpengcheng/code/MinoNexus/tools/check_quality_document_recovery.py`：178,577 字节资料经认证 MCP 分块、幂等、偏移/hash/完整性门禁、stale/CAS 绑定、设计基线发布、完整重建、ID 提示、CLI 429 等待提示。
- `/Users/changpengcheng/code/MinoNexus/tools/check_versioned_quality.py`：573 项隔离 HTTP 契约检查，包含原件、修订、权限、分页、固定上下文、基线与评估。
- `/Users/changpengcheng/code/MinoNexus/tools/check_progressive_mcp.py`、`check_mcp_worker_isolation.py`、`check_mcp_boundaries.py`、`check_product_context.py`、`check_source_wire.py`。
- `/Users/changpengcheng/code/MinoScout/scripts/check_document_paging.py`：127,524 字节原生输出分为 27 页，Unicode/hash 重建、原文变化拒绝、缺 hash 不派发、超限明确返回、429 透传。
- `/Users/changpengcheng/code/MinoScout/scripts/check_source_reading.py`：现有插件/CLI 原生子进程、结构化错误及读取契约回归。
- `/Users/changpengcheng/code/MinoNexus/tools/arch_report.py --check`：分层违规 0 条。

这些验证不等于线上事故复验或业务用例 PASS；未使用正式业务数据库，也未更新已安装技能/hooks/Scout。

## 429 状态校正（2026-12-03）

Mino/Scout 的限流等待提示与 hooks 冷却、连续限流阻塞回执已修复并完成隔离验证，不再作为未实现的修复项。用户确认记得此前已处理；本轮重新运行两项 hooks 回归（冷却/阻塞/任务切换、无 hint 退避/成功后清零），均通过。源码验证不等于已部署或事故现场复验。

原截图中的 `exceeded retry limit, last status: 429 Too Many Requests` 是历史证据，不是本轮的新复现。已核对截图和源聊天；该截图在源聊天的促销任务请求中作为附件提供，源聊天返回的两个 turn 均为 completed、error=null。官方 Codex 源码 `protocol/src/error.rs` 的 `RetryLimitReachedError` 包含同一错误文本，但这些事实不能定位截图中实际返回 429 的上游。

客户端/代理直接中止 turn、没有 PostToolUse 的路径仍不属于 hooks 的恢复保证；这是能力边界，不是已证实仍在发生的故障。没有新的失败 turn、原始错误 envelope、HTTP 响应头和请求关联 ID 时，不据旧截图重新判定为未修复或重新修同一问题；如再次发生，仅针对新事件定位。
