# Nexus CHANGELOG

Nexus 发布变更日志真源；版本真源为 `mino_nexus/VERSION`。只记录源码与实际验证，部署及真实业务验收另行确认。

## Unreleased — deployment tooling

- Workbench 部署流程同步传输资产保留 helper，并在改动发布目录前校验远端 helper 完整性；CI 静态校验部署脚本依赖均已打包。

## 0.1.196 — 2026-12-10

- 强化 SQLite、锁、租约、恢复与长等待的有界并发，避免同步通知/观察者占满控制面。
- MCP 会话身份与刷新重放边界加固；IM 通知使用持久分发，未知投递不自动重发。
- Allure 改为可恢复的持久工作队列；仅封存报告返回成功，来源与代次受绑定校验。
- `case_first` 缺少脚本映射时先核验原仓与固定版本，不直接转入编写。

## 0.1.195 — 2026-12-09

- 基于固定业务提交 `183e0c440f8b6a7e454f2373ef444b782cad160a`，修复多轮 pulse 的 worker checkpoint 续接，避免空闲协调器无工作时持有 SQLite 写锁。
- 相对 0.1.194 不改数据库 schema、依赖或 Scout 协议；本次只发布 Nexus，既有任务回执不作为发布验收。

## 0.1.194 — 2026-12-09

- 发布用户工作树 `438f914` 的持久运行对账、原子资源结算、分层恢复诊断及 MCP 就绪/发现改造。
- 集成实际已部署 `be1a373` 的账号 claim 身份、原始回执只读对账、SQLite 写入观测与保守历史留存；不包含待决写锁 PR #11/#13。
- schema 20 仅新增 `run_reconciliation` 调度表；Nexus/Scout 协议文本与载荷代码保持一致，兼容现有节点。
- 镜像发布与服务切换分开：标签只构建固定 SHA 镜像；正式切换另核对当前在途状态，不继承此前停服风险授权。
- 发布检查、镜像及部署结果以本次发布回执为准；不重跑业务用例、不认领账号、不清租约或改写历史记录。

## 0.1.187 — 2026-12-08

- 为已过期且确认未派发的 Scout 固定版本更新提供显式原操作续期；原 deadline 作为 CAS 令牌，保持账号、节点、操作编号与全部参数，重复/迟到请求不二次续期。
- 状态增加 dispatched_at；不恢复已派发或未知结果，维护占用与运行 build 核验保持有效，无数据库 schema 或 Scout wire 变更。
- 临时库维护回归与分层检查已通过；生产部署和只读恢复契约验证另记部署回执。

## 0.1.184 — 2026-12-04

- 正式增量续跑新增 rerun_request_id/rerun_base_run_id：只重跑显式非 PASS 子集，保留未选中历史正式回执与固定目标、顺序、哈希和输入；错误 base、越界目标、输入缺失、预算或未知写不派单，partial/debug 永远不能拼成正式完成。
- 将 all_targets_decided、testing_closed、all_verified 与 source writeback/readback 分离；真实 FAIL/BLOCKED 是合法结论，阶段报告不要求全部 PASS。coverage、范围清单、报告和写回统一读取 canonical 正式 lineage。
- 增加正式结论监督时钟：工具活动、心跳、list/get/schema 不刷新业务进展，5 分钟无新增逐条 verdict 给出可见诊断；响应预算截断明确标记，不能把矩阵预览当完整 scope。
- 账号 slot 冲突返回脱敏的 slot/run/session/scope、冲突身份和官方恢复动作且不自动释放；schema 错误保留边界并提供合法调用，plugin capability 暴露真实有界元数据，Gmail fetch_otp 不再暗示不存在的 list/search。
- 隔离回归覆盖 51 PASS 保留 + 65 条续跑、固定 scope/order/SHA、输入与预算拒绝、无断言 probe、支付断链独立用例、resume 不漂移、多账号切换、停滞检测与写回/readback 独立状态。

## 0.1.183 — 2026-12-04

- 修复已存在的 Scout 固定版本维护工具被整段过滤并返回 410，导致 Agent 无法自更新在线节点的问题；MCP 重新暴露 scout_update / scout_update_status / scout_update_cancel，不恢复 Nexus/Workbench 的通用升级代理。
- 继续使用已有账号归属、固定 build/release、持久原 operation_id、等待空闲和准入门禁；不打断既有运行，不在未知状态重派更新，成功须有实际运行 build 核验。
- 增加 MCP-only 的执行边界及隔离回归；覆盖忙碌不派发、原操作只读恢复、参数/归属冲突、不可强制取消安装和未经运行验证不放行。

## 0.1.182 — 2026-12-04

- 抽离飞书/Lark、Meego、Figma 执行代理；Agent 原生连接，Nexus 接收完整来源、固定顺序/哈希及外部写入读回回执，保留历史未知写。
- 新增个人/项目版本化用例与缺陷规范、参考预设、字段/质量/生命周期校验、冻结修订和并发写保护。
- 长任务支持局部业务追问、答案 Inbox、读取/核验/重开；看板直接投影当前用例、真实判定、缺口、交付阻塞及证据推进。
- 默认 case_first，逐例绑定固定脚本修订，独立用例继续；完整范围和原多目标正式计划不被拆减。
- 退役任务列自动 outbox 的新任务准入；历史任务列及未知写只读保留，不恢复 provider 执行代理。

## 0.1.181 — 2026-12-03

- Agent 任务生命周期固定为未开始/进行中/已暂停/已结束，工具等待、用户等待、心跳待核实和过期运行态仅作为独立运行时信息展示；迟到调用不能把已结束任务重新激活。
- 新增用例结果任务列：正式执行按任务追加结果列，重复调试同一任务复用一列；通过/失败/跳过使用绿/红/黄底，原因与反馈支持多行，调试仅由列标题标记。
- 执行回执落库增加原子 outbox、幂等、重启恢复和未知写只读核对；正式绿色仍要求封存断言与证据，任务列写入不改变业务判定。
- 助手工具 YAML 元数据统一为纯英文，并加入目录加载与 ASCII 检查；质量资料分块、429 冷却回执及恢复检查同步纳入。
- 校验：任务列、语言、输出绑定、迁移、Agent 看板、需求看板、执行链、文档恢复、记录同步、架构分层及 diff 检查通过。

## 0.1.174 — 2026-12-02

- MCP 渐进式发现：`tool_search` / `tool_invoke`、有界初始工具列表与调用上下文统计，减少首轮 schema 与渐进会话开销。
- `agent_guide` 支持 section/topic 与压缩 brief；`task.snapshot` 增加 summary 视图和默认上限，`task.wait` 返回有界摘要。
- batch reuse-plan 绑定来源回执、脚本修订与解锁/晋升规则；固定跨环境完整适用范围。
- 公共入口统一解析，生产禁用 mDNS 与非公开地址；报告 URL 使用 Workbench 公共基址。
- 新增 Figma 只读插件和 `/figma/read`、质量文档导入；版本、作用域、哈希与设计变更影响可追踪，设计资料不冒充运行时验证。
- 增加 CLI capabilities 查询与飞书 URL/身份校验，新增环境边界、产品上下文、渐进 MCP 与消息源检查。

## 0.1.163 · 2026-12-01

- workflow summary 新增 `continuation` 续接信封：`required`、`workflow_id`、`original_goal`、`plan_hash`、`current_phase`、`next_action`、`next_units`、`must_continue_without_user_confirmation`、`terminal`、`paused`、`blocked`、`reason`、`delivery_status`、`state_token`、`server_can_autostart=false`。用户在长任务中途补充或追问时，客户端据此把该消息当作引导而不是取消，继续原任务。
- 只有终态（delivered / delivered_with_findings / delivered_with_gaps / cancelled）、暂停或存在未回答 help 时 `required=false`；`state_token` 随执行进度、判定数、下一步和计划哈希变化，用来区分真实推进与重复读取。
- 分页压缩保留 `continuation`；`recovery` 增加 `server_autonomous_resume=false`、`client_continuation_required=true`、`continuation_available=true`，明确 Nexus 不自动启动 Agent，续接由客户端 PostToolUse / UserPromptSubmit / Stop hook 完成，命中上限或连续两步无推进时客户端放行停止。

## 0.1.158 · 2026-11-30

- 唯一用例源：`case_source.save` 必须绑定 `requirement_id`，同一需求只能有一个来源，冲突返回 `source_requirement_conflict`，改绑需要 `confirm_rebind`；schema v18 为 `case_sources` 增加 `requirement_id`。
- 锁定全集：`agent.workflow.init` 只认成功的 `case_source_read` 回执，`expected_units` 由回执派生，外部自报不一致返回 `source_requirement_mismatch` / `source_requirement_unbound`；target matrix 每组 `case_ids` 必须等于选择范围。
- smoke 不能收口全集：`kind=smoke` 时 `testing_closed` / `all_verified` 恒为 false，返回 `smoke_cannot_close_full`；正式派单再校验 `canonical.expected_units == locked`，不一致 `workflow_scope_source_mismatch`。
- 派单前置复用计划：没有 `reuse_plan` 返回 `workflow_reuse_plan_required`，计划环境与本次环境不一致返回 `workflow_reuse_plan_env_mismatch`，都不进入设备动作。
- `repo.apps.sync` 接受 `config.yaml` 里的 `fixtures`、权限选择器等非身份字段，投影掉后在 `ignored_fields` 回报，不再整项失败；Nexus 只保存 platform / app_id / package / bundle_id / url。
- 同步 Scout 0.1.182：应用身份 app 级继承、`envs.<env>` 只写差异、fixture 缺失即 blocker，错误码与文档对照修正（`source_range_too_small`）。

## 0.1.152 · 2026-11-28

- 空格、大小写和连写不能存成缺陷。结束报告必须带通过、可接受差异、缺陷草稿、仍未测四段，不能用 PASS/FAIL 数量收口。
- 回执归属写入下一批用例；构建不符和历史样本生成编辑中的缺口草稿。

## 0.1.151 · 2026-11-28

- 补上被 `test_*` 忽略规则漏掉的 `TestAsset` 模型，避免服务启动时找不到该模块。

## 0.1.150 · 2026-11-28

- 正式回执带被测构建和归属。指定构建与实际版本不一致时不再保留通过。
- 工作流按归属收口：待改脚本和可接受差异在改完后才回到下一次正式执行；缺陷、历史样本和构建不符不再重跑。
- 缺陷草稿只在工作流中编辑查看，不向外部缺陷系统提交。
- 测试文件目录只保存元数据，正文留在发布它的 Scout 本机库。

## 0.1.149 · 2026-11-27

### 修复

- Web 脚本目标的默认能力基线补充 `file_upload`：脚本目标下发时没有 ProjectCase 行，Scout 侧 `_WEB_DEVICE_CAPABILITIES` 将 `upload_file` 映射到 `file_upload`，缺该项会使真实页面文件上传被准入拒绝。补入后网页端可通过页面自身的文件输入上传测试夹具，无需注入 DataTransfer 或绕过 Scout 能力门禁。
- 默认基线仍只覆盖打开页面、页面内 JS 读取、剪贴板、网络观测、浏览器错误与文件上传；不扩大到下载、凭证读写等未声明能力。

## 0.1.146 · 2026-11-27

- 接受准确 attempt 的同代际父进程停止证明，封存未知结果保持不变；显式复核恢复执行资源但不自动重放。
- 恢复证明严格校验 PID/创建时间、进程组、版本、归属和动作审计；证据不足保持隔离。
- 调试关闭和后台恢复保留具体错误码，明确取消与租约到期不等于资源释放。
- CI 覆盖同代际强制终止与跨代际恢复两种契约。

## 0.1.145

- Audit legacy Scout checkout, wait, OTP and control observations as auxiliary receipts, never as write settlement; preserve unknown original outcomes and strict retirement/epoch review.

## 0.1.144

- Route attempt-scoped Scout isolation through sealed record and epoch recovery without inventing legacy action identities.
- Sealing alone is not stop evidence; preserve recovered ledgers against late projections and expose record identities in safety status.

## 0.1.143 — 2026-11-26

### 修复

- Scout WebSocket 入站回调使用独立、有界任务处理，收帧循环继续接收 RESULT，避免账号/资源回调反向 RPC 时相互等待。队列满返回 `callback_overloaded`，不冒充已持久化。迟到旧连接不能移除新注册会话。
- `record.sync` 校验与持久化完成后返回持久版本 ACK；投影异常记录节点、session、attempt、版本与异常类型，由后台及执行等待者重试，不因投影故障要求 Scout 重做执行。
- 终态投影不再以资源释放资格作为前置条件。投影在任务锁内重读最新持久摘要，避免迟到快照回退。后台按游标分页补齐运行中任务的终态，即使资源仍隔离也能同步结果；终结任务不直接释放资源，原封存、停止证明、未知写及租约代次守卫继续生效。
- 账户回调核验任务时绑定持久执行 owner；机器可读拒绝码不再被通用 ValueError/PermissionError 覆盖。诊断日志携带回调、节点、run、session，不记录回调参数、账号凭据或 OTP。
- MCP initialize 公共 instructions、工具 schema/agent_guide 描述与结构化契约改为由 Agent 判断用户明确测试/QA意图。普通产品研发、代码审查、部署、域名/TLS运维或仅提到 Mino 不触发测试工作流。控制面查询仍走 MCP；无业务绑定的只读工具调用不自动创建看板。明确测试入口保留业务绑定与原文锁定门禁。

- heartbeat 采用独立、有界 dispatch：单个在途线程加最新待处理心跳，等待 callback 事务锁不占用收帧循环。接收与反向 RPC 读取节点快照不获取 registry 锁；回调事务锁内不反向获取 registry 锁，断线的 run 查询移到锁外。
- 回调按连接/进程代次、执行 owner 和截止时间核验，获取 admission/节点事件锁后再次核验；事务提交前复核，超时回滚并报告 `callback_outcome_unknown`。关闭取消协程并有界等待，未结束线程仍跟踪、占用容量，不宣称停止或释放未知写。
- 已终态任务可刷新同一 case/session/attempt 的更高摘要版本及证据可用性；补偿扫描覆盖这类陈旧索引，不重开任务、不改变结论或任务结束时间。

### 验证清单

以下检查实际运行并通过，解释器为仓库 `.venv/bin/python`，使用 `-B`，不运行 pytest 或 `tests/test_*.py`：

- [x] `tools/check_nexus_record_sync.py`：隔离 SQLite + 模拟 socket；running 748 → sealed fail 833、旧摘要/重复 ACK、跨身份/终态冲突拒绝、投影故障仍 ACK、锁内最新投影、未知写保持隔离、补偿扫描分页、已终态 834 摘要/证据刷新及扫描收敛、嵌套 RPC、队列上限、旧连接失效/关闭、新旧 owner 上下文、无凭据诊断、initialize/tools/list/guide 契约、只读不建看板、正式测试门禁。
- [x] `tools/check_nexus_callback_lifecycle.py`：真实临时 SQLite 慢回调 + registry/DB 竞争写 + 20 次 heartbeat + 嵌套 RESULT 持续收帧，有界合并、无锁环；超时结果未知、关闭有界等待、过期事务回滚、无迟到凭据；连接/owner/进程代次及 close 后 admission 拒绝，节点事件等待锁后拒绝旧代次，未结束线程仍占队列容量。
- [x] `tools/check_execution_contracts.py`：渠道/目标冻结、账户作用域、多 slot、租约与 OTP。
- [x] `tools/check_agent_task_board.py`：绑定/公告/来源门禁、业务投影、问题状态与只读诊断无自动看板。
- [x] `tools/check_debug_resource_recovery.py`：封存停止证明、未知写隔离、代次冲突回滚、跨 owner 拒绝、恢复幂等及原结论不变。
- [x] `tools/check_agent_quality_contracts.py`：完整证据判定、回执去重、上下文/多设备/用途边界与真实心跳状态。
- [x] `tools/arch_report.py --check`：分层违规 0 条。
- [x] `tools/check_lazy_imports.py`：函数内导入可解析。
- [x] `tools/check_globals.py`：无未定义全局名。
- [x] `tools/check_calls.py`：关键字参数与形参一致。
- [x] `tools/check_returns.py`：无意外函数末尾返回。
- [x] `git diff --check`：无空白错误。

### 交付边界

- CR261126100415821 / EMB002 的 Scout sealed fail833、云 running748 与旧批节点断线是本次提供的排查线索；748→833 在隔离夹具复现并验证，不代表已读取或修复线上任务。
- 未操作真实数据库、真实节点/UI、未重启服务、未 commit/push/deploy。既有用户部署工作流/脚本修改保留；仅修改 MinoNexus 仓库。未修改 Scout 协议或其他仓库。
- 源码版本更新不证明服务已加载；主线程审阅整合后另行提交、发布及核对真实 task/session/attempt 的终态与回执。
