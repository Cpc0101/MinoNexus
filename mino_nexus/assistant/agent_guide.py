from __future__ import annotations

from typing import Any

from mino_nexus.assistant.agent_contract import agent_contract
from mino_nexus.assistant.tool_discovery import GOLDEN_TOOL_ORDER, resolve_mcp_tool_mode


def _workbench() -> dict[str, str]:
    url = ""
    try:
        from mino_nexus.assistant.assistant_reports import configuration
        from mino_nexus.contract.ownership import current_user_id

        uid = current_user_id()
        if uid:
            url = str(configuration(uid).get("effective_url") or "")
    except Exception:
        url = ""
    return {
        "url": url,
        "configuration_status": "configured" if url else "unconfigured",
        "connection_status": "not_checked",
        "login_failure_message": "无法连接服务器",
    }


def _full_guide() -> dict[str, Any]:
    from mino_nexus.assistant.assistant_tools import all_tools
    from mino_nexus.contract.quality import digest
    catalog = {t['id'].replace('.', '_'): t for t in all_tools() if 'mcp' in (t.get('surfaces') or ['mcp'])}
    knowledge_tools = ('quality_memory_list', 'quality_memory_propose', 'quality_memory_revise',
                       'quality_memory_decide', 'quality_memory_history', 'quality_context_build', 'quality_context_get',
                       'integration_entries', 'source_deliver', 'quality_standard_list', 'agent_task_inbox')
    guide = {
        "knowledge_capabilities": {
            "scope": "server_mcp_catalog_not_client_installation",
            "available": [name for name in knowledge_tools if name in catalog],
            "missing": [name for name in knowledge_tools if name not in catalog],
            "schema_hashes": {name: digest(catalog[name]['params_schema']) for name in knowledge_tools if name in catalog},
            "workflow_dependency_available": 'agent_workflow_dependency' in catalog,
        },
        "channel": "Mino MCP。工具名里的点写成下划线，例如 agent.guide 调用为 agent_guide。",
        "first_call": "明确测试/QA意图时先 agent_guide；普通研发和只读诊断不强制测试启动",
        "trigger": "Agent按用户明确测试/QA意图判断。普通产品研发、代码审查、部署、域名/TLS运维或仅提到Mino，不启动测试工作流、不锁定用例、不要求业务看板。控制面查询仍走MCP；只读诊断可省略agent_task_id。",
        "execution_reuse": "用户明确只执行已有且已实现、固定版本齐备的脚本时，先查询并复用原任务/工作流与锁定范围，核对脚本版本、应用、端及环境；不重读需求、不重建来源、不重新分析或编写。缺绑定先核查并修复；人工用例已有但脚本未实现走原范围authoring，不重分析需求。错选execute_only用agent_task_reconfigure审计纠正。没有原工作流时不能推断全集。失败仅修受影响脚本；需求变化先记录 impact。",
        "first_case_work_package": "缺首条项目事实时，把同一条 execution 查询改为 section=work_package，不重读原始文档。锁定原文与判定计划、适用的审核记忆、历史入口及当前账号库存是不同证据。前置与角色仍由 Agent 依据当前证据验证；只用 next_action 的固定版本和 client_request_id 派单，不猜测绑定。",
        "formal_sheet_writeback": "外部回写由 Agent 的官方原生 skill 执行；仅回写已正式判定条目，source_write_receipt 登记原写入与回读哈希。未知写先用原生工具只读核对；Nexus 不执行远端读写。",
        "context_budget": "每会话一次 brief guide，按需 full；续接只读原 task/workflow 的摘要与游标增量，不重复全量日志和技能。429 按等待提示退避，持续限流保留任务并报告，禁止重放写操作。",
        "agent_execution": {
            "tools": ["agent_task_start", "agent_task_event", "agent_task_resume", "agent_task_heartbeat", "agent_task_question",
                      "agent_task_answer", "agent_task_acknowledge", "agent_task_reconfigure", "agent_task_unlink", "agent_task_link", "agent_task_target", "agent_task_get", "agent_task_events", "agent_task_list"],
            "contract": "按请求分层：普通研发/只读诊断（Tier 0）与单步 debug_case/debug_case_execute 探查（Tier 1）免建看板直接执行（debug 不得宣称正式 PASS）；正式多步 QA/批跑（Tier 2）调用 agent_task_start(include_readiness=true) 一次完成建看板与就绪快照，在后续进度或回复中自然附带 board_url（空地址报告未配置），同轮直接绑定工作流并推进，无需额外 startup_delivered 往返。上报 phase/summary/next_action/scope/environment。已有真实需求 ID 时用 agent_task_target 挂载应用/端/环境节点；后续正式 Mino 工具带 agent_task_id。用例与已实现脚本固定版本已确认且只要求执行时传 intent='execute_only'，activity_plan 只列 execution 阶段。客户端本地分析、写文件与其他工具不可见，必须显式 event 和实际心跳。",
            "help": "question 立即登记问题；get 读取 answers 后 acknowledge，答案已读取不等于问题解决。Nexus 内置助手问题走原 request/revision 续接；外部 Agent 不可由服务端擅自唤醒。",
            "liveness": "心跳只表示 Agent 仍在本地推进，不证明设备动作或测试通过。状态 running 的宽限 600 秒、waiting_tool 的宽限 90 秒，超过后才记为 liveness=stale / status=unknown 并保留 reported_status；短暂本地推理或长工具调用不应被判失联。暂停只能由执行方确认，不用UI点击伪造停止。",
        },
        "testing_plan": {
            "available": 'agent_workflow_execution' in catalog,
            "init_field": "testing_plan", "contract": "testing_plan.v1", "legacy_opt_in_only": True,
            "completion": "coverage.testing_closed", "pass": "coverage.all_verified",
            "requirement_pass": "coverage.requirement_all_verified", "cumulative_pass": "coverage.cumulative_all_verified",
            "resume": "recovery.next_actions", "run_binding": "plan_part_id",
            "environment_reuse_scope": "environment", "source_units_immutable": True,
            "continuation": "summary.continuation", "continuation_client_hook_only": True,
            "continuation_fields": "required/workflow_id/next_action/next_units/state_token/terminal/paused/blocked/delivery_status",
            "continuation_contract": "required=true 时本轮不得以回答对话消息结束；用户补充/追问是引导不是取消，先吸收再按 next_action 继续。terminal/paused/blocked 或有未回答 help 才允许停。Nexus 不自动启动 Agent（server_can_autostart=false），续接由客户端 Stop/UserPromptSubmit hook 完成，hook 变更需新 Codex 会话并 /hooks 信任。",
            "external_agent_auto_resume": False, "managed_fixed_manifest_dispatch": True, "managed_control": "agent_workflow_execution action=managed", "important_event_notifications": "agent_workflow_execution action=notify", "receipts_destination": "workbench",
            "partial_response_dispatch_allowed": False,
            "incremental_rerun": "原source/顺序/矩阵不变；rerun_case_ids与稳定rerun_request_id取完整run recipe，保留rerun_base_run_id/固定SHA/选中例全部输入。只显式准入的正式lineage能保留未选中原回执；表格PASS和任意partial不能拼成正式完成。缺原run recipe是绑定缺口，不重init或猜数据。",
            "scope_preview": "scope_manifest给完整数量/摘要；response_complete=false或pages不完整是预览，不是矩阵缺失。按需分页/导出，不调度裁剪manifest。",
            "progress": "coverage.business_progress分正式target/input结论、完整断言判定及当前receipt_set_hash写回回读；probe/debug/heartbeat不是正式结论。5分钟有工具活动无新verdict给可见诊断，不自动取消/释放/派单。BLOCKED可记录真实决策但不算testing_closed；final=false可报阶段FAIL/BLOCKED，final=true不要求全PASS。",
        },
        "visible_receipts": {
            "per_case": "testing_plan工作流优先在Workbench展示逐条证据，对话只输出批次摘要、重要问题和报告入口；旧工作流每条回执立即完整输出 case_receipts[].text：身份、环境、预期与实际、证据可用性、原因和下一步，未知不补猜；按 receipt_id 去重，不按 case_id 合并渠道或重跑。按批输出，不等到最终报告；长时间静默违反契约。",
            "help": "缺 OTP、账号、环境、配置、数据或需求歧义，必须在对话流输出 HELP：已查来源、缺失项、需要用户做什么。不得静默等待。",
            "accounts": "禁止编造账号、邮箱、OTP、手机号或业务数据；账号只取 resource.account_*。新账号 0→1 与老账号历史数据分开取证。",
            "alerts": "飞书告警是观察，不是测试证据；没有来源证据不得归因或忽略。",
            "plugins": "plugin_status返回节点真实capability schema/权限/缺口；Gmail仅fetch_otp，list/search/read_message不支持。OTP筛选/成功不是邮件内容断言，未知参数拒绝而不静默生效。slot跨同debug session片段保留，同slot同账号复用，不同账号用独立slot；冲突按脱敏官方恢复说明处理，不猜release/reset。",
        },
        "agent_workflow": {
            "owner": "agent",
            "applies_when": "用户明确要求测试用例编写、执行或验证；不用于普通研发、运维或只读诊断",
            "tools": ["case_source_list", "case_source_read", "agent_workflow_init", "agent_workflow_start", "agent_workflow_finish", "agent_workflow_resolve", "agent_workflow_get", "agent_workflow_bootstrap", "agent_workflow_draft", "agent_workflow_list", "agent_workflow_answer", "agent_workflow_context", "agent_workflow_report", "agent_workflow_finding", "agent_workflow_dependency", "agent_workflow_execution", "quality_memory_list", "quality_memory_propose", "quality_memory_decide", "quality_context_build"],
            "storage": "Nexus 当前部署数据库，按登录用户与 workflow_id 隔离；使用 Python SQLite，不使用 Agent 本地数据库",
            "source_drafting": "来源确实为空时先 bootstrap 登记目标，读取需求、补写人工用例并发布回读，再 init 锁定。读取失败不能当空表。人工业务歧义立即求助，其余继续。",
            "delivery": "每次 finish 自动保存报告；未完成仅 report(final=false)，testing_closed=true 才可 final=true 或结束为 completed。结论由原文校验点和登记 Scout 回执生成，closeout 仅为审核附注。get 读取 help_requests.answer 和 contexts；人工答案需要查证后恢复，不等于问题已解决。",
            "stages": ["analysis", "authoring", "preparation", "verification"],
            "contract": "原生来源先 source_deliver 取得成功 read_id；已有来源用 case_source_list 取得来源 generation，再用 case_source_read 读取并取得成功快照的 read_id；init 只传 source_read_id，Nexus 从成功 CaseSourceRead 回执绑定 source 并锁定 expected_units；显式自报的来源或全集不一致时拒绝。units 只是首批 delivery hint，默认预算至少为 expected_units × 4。coverage.missing 是未实现条目，verification_missing 是没有可信完整判定的条目；next_actions 分阶段安排实现、修复、准备、复核和正式执行，next_units 仅为其前十项 ID。blocked/failed/deferred 不关闭工作流；testing_closed 需要全部目标实际正文执行和完整原文判定、无活跃调查或未知写。只有 all_implemented=true 才能说脚本全集写齐，只有 all_verified=true 才能说正式全集通过。complete 仅为 implementation_complete 的兼容别名。每轮调查 start 占用预算、finish 保存事实，allowed=false 按原因改变方案或交付阶段。重复阻塞须有新事实或明确不同方案；写结果未知先核对原任务并 resolve。普通状态轮询不算新调查。进度不是测试判定。 正式 case_run 只要带 script_targets 就必须传 workflow_id，服务端会核对成功 source_read 回执、expected_units 与项目一致性，缺失或不一致直接拒绝（reason_code 见错误返回）。 跨环境（test→pre→prod）复用同一需求脚本和同一份原文全集，不重建：plan_first 模式下正式派单前每个目标环境先跑 `mino-scout reuse-plan --env <env> --requirement <REQ> --source-receipt <read.json> --json`，把结果作为 reuse_plan 传给 init 并按环境登记；计划 ok=false 或 next_action!=run 时禁止派单，按 questions 直接问用户缺的 fixture/权限/账号差异，不猜、不回落到其他环境。expected_units 必须等于回执全集，smoke 只缩小本次 selection，不能缩小原文锁定范围。应用身份以 apps.<key> 为默认，envs.<env> 只写真实差异；已配置应用的包名/URL 不再向用户索要。",
        },
        "boundaries": [
            "读取飞书需求正文、用例表格或 Wiki 节点必须调用 官方 Lark Agent Skill 机器读取，并通过 source_deliver 交付完整快照与 ID 清单；禁止用平台 Computer Use、浏览器页面、截图识别或手工抄录代替正文读取。正文读取不完整时停止并说明缺口，不能猜全集。",
            "编写“所有用例”前必须通过 source_deliver 或 case_source_list → case_source_read 取得成功 read_id 并由 Nexus 回执锁定 expected_units；不得用 tests/ 当前文件反推全集，也不得把 Agent 扫描或手抄结果当作全集。coverage.missing 或 verification_missing 非空时只能报告 X/Y 和剩余 ID，不能报告需求已全部完成；存在 blocked_units 时必须逐条列出，不能用 implementation_complete=true 掩盖。只有 all_implemented=true 才表示脚本全集写齐，只有 all_verified=true 才表示正式全集通过；二者都必须结合原 Scout task_id/断言证据。",
            "case_run 的 script_targets[].case_ids=[] 只表示 tests/<需求ID>/ 下当前已有脚本全集，不表示原文 expected_units 全集；用户要求执行“所有用例”前必须先用 agent_workflow_get.coverage 对账。带 script_targets 的正式执行必须同时传 agent_workflow_get 返回的 workflow_id；Nexus 用成功 case_source_read 回执、锁定的 expected_units 和项目一致性做硬门禁。"
            "脚本不得硬编码账号、邮箱、手机号或密码；业务测试账号只能来自 Nexus 号池并经 case.nexus.account(...) 租用。账号、商品、模板、订单等业务对象缺失时先查已知事实；遇到无法自主解决的业务缺口立即 agent_task_question，不等全量分析完成（question/missing/checked_sources/affected_units），不得编造，也不得用截图或手抄代替正文。",
            "testing_plan模式按recovery.next_actions继续，不从累计回执拼单次全量；用户补充或查询后续接原workflow，外部客户端失联只显示待恢复，不伪装自动执行。只派发完整分页读取并核对plan_hash后的run配方。其他模式执行中必须有可观察回执：每 60 秒（或拿到新证据时）读 task_get.observability.active_cases，并在对话里输出固定格式心跳 [i/N 执行单元] case_id | active_cases.status（真实状态） | 已耗时 | step: 当前步骤 | waiting: 等待对象 | evidence: 最近证据；没有新证据就明说没有。每条用例终态（PASS/FAIL/BLOCKED/SKIPPED/UNVERIFIED/OBSERVED/CANCELLED）完整输出 case_receipts[].text，包含 receipt_id、被测构建和 disposition；证据不足用 UNVERIFIED。script_repair 先改脚本并完成 authoring，再只正式跑 coverage.script_rerun。用例表的预期结果、状态列和备注里的「需求为…」都不是需求正文。非 strict 的空白/大小写差异只能记录待复核差异；原文严格逐字/格式要求必须精确核验，价格符号、小数点、正负号、百分号不能折掉。可接受差异不计完整正式通过，不能改原文掩盖失败。只有需求或设计稿正文写出了不同的词，或界面位置被正文要求、或功能错误，才记 bug。对话收口只写：通过、可接受差异、缺陷草稿（编辑中）、仍未测。不要用 PASS/FAIL 数量当结论，也不要问用户接着补测、配数据还是封存。未完成禁止 final=true；按 coverage.next_actions.pending_obligations 和 dependency_records 继续，准备/等待保存 agent_workflow_dependency，异步任务固定 original_job_id，resolved 必须绑定恢复后的真实 Scout 回执。用例输入有 package_url（https）或 package_path 且版本不符时，version() 会安装后再读版本。precondition_historical 与 build_mismatch 仍停止并保留证据。需求收口看 testing_closed 和 disposition_counts，all_verified 只表示全部正式通过。case_run 在需求指定构建时传 expected_build。正式脚本先 app.version()。界面外预期先用 case.nexus.observed(result, path=...) 提取本次真实观察，再 fact(signal, expected)；不接受自造 actual，不用 on_page 代替。正式脚本声明 CASE_ACTIONS/CASE_KNOWLEDGE，复合预期分 obligation，执行 Scout 强制静态准入。冻结原文、代码 SHA、目标、输入和审核知识；只有同一登记上下文的全部目标回执才能贡献正式通过。",
            "新账号 0→1 与老账号历史基线验证必须分开：新账号只验证注册/首登/初始态，老账号历史数据必须先有明确的历史订单/商品/模板输入或可查来源；缺少基线就 blocked 并在 help_request 里写清需要哪个对象、已查哪些来源，不得假设历史数据存在，也不得为了推进而新建替代数据。",
            "缺数据后的查找、构造、替代和重试决策只属于 Agent；脚本仓不内置 get_or_create、缺数据自动补数或自动换号。flows 只执行明确业务操作、识别阶段、等待、定位指定对象和复用验证方法。",
            "账号业务标签与资产记忆是选号线索，缺省、未知或未命中不得单独阻塞执行。申请账号时用 case.nexus.account(data_need=描述) 留存所需数据；resource_account_data_list/save/delete 管理独立对象引用记忆，不创建被测业务数据、不进行全量盘点。",
            "业务测试账号的唯一事实源是 Nexus 号池；账号元数据通过 resource_account_* 维护，执行时只由租约把本次所需字段交给 Scout。不要从 macOS Keychain、本地明文、环境变量或其他钥匙串读取业务测试账号。飞书 CLI、SMB、AI Provider、Scout Gmail 和插件密钥等本地专属或系统配置继续按各自现有边界保存，不进入号池。",
            "对象生产后绑定实际 ID 或区分特征，弹窗重绘、跨页和跨应用使用该变量重新定位并验证关联。业务阶段放 flows，原文映射和整例编排留用例。相同缺口无新观察时停止重复申请与整例重跑，Agent 选择有依据的准备路径；写结果未知先查同一任务。探针与准备用途排除正式统计；task_get.statistics 按执行次数、原文预期和辅助断言分列，completed 是已结束。通过率无判定为 null；blocked/declined/skipped/cancelled 不算 failed。报告绑定同一 task/session/attempt/revision/source_hash 和带时区记录时间；准备及续跑独立，不把历史局部通过拼成本次结论。缺完整证据时展示保存的摘要并说明证据暂不可用。",
            "编写工作区由本机 agent 通过托管目录（~/.mino/authoring/ 基仓 + 任务级 git worktree）维护，不要求用户手工打开独立脚本项目，也不污染业务代码仓；debug_case 直接在该目录调试，正式 case_run 使用 Git 固定版本与独立任务工作区。MCP 不编辑工作区文件。各仓库分工与 Scout 安装见 agent 技能 overview。",
            "改了 config.yaml 的 apps 后，使用 publish_repo.py 推送时会自动调用本机 mino-scout sync-repo-apps 把已提交的 config.yaml 应用身份同步到 Nexus（Nexus 只保存 platform 与 package/bundle_id/url 身份；fixtures、权限选择器等非身份字段会被忽略并在 ignored_fields 回报，不要传 otp；可不传 app_id，Nexus 按 key 对齐或自动创建应用）；无需手工调用 repo_apps_sync（保留作兼容/兜底），选应用前可先调 repo_apps_get。应用身份以 app 级为默认，envs.<env> 只写真实差异；已配置的应用不要再向用户索要包名/URL。Nexus 不保存 Git 令牌，也不拉取脚本仓库。",
            "开跑后整份脚本在 Scout 执行。账号、步骤和失败直接写入 Nexus。登录方式、验证码策略、Gmail 收件箱和自动新增序号由 Nexus 项目环境配置下发；只有 login.mode=auto 才会在缺号时自动补号，pool 只使用号池已有账号，hitl 转人工。应用级 login_policies 的 selected 优先于 all。脚本仓 config.yaml 保存应用 key、platform、package/bundle_id/url 以及 fixtures/权限选择器等环境数据；Nexus 只同步其中的应用身份字段。账号凭据不写脚本仓。otp.code 仅兼容旧仓库，不应作为新项目配置。模型在 Scout 本机完成。脚本里不要自己连接 adb、WDA、Playwright 或 Appium。",
        ],
        "quality_contract": {
            "objective": "verify_original_expectations",
            "formal_completion": {"requires_scout_task_id": True, "requires_sealed_original_assertions": True,
                                  "requires_full_source_coverage": True, "requires_matching_context": True,
                                  "requires_same_project": True, "all_matching_devices_must_pass": True},
            "investigation": {"stage_time_budget_sec": 1800, "total_time_budget_sec": "max(14400,expected_total*600)",
                              "policy": "advisory", "decision_owner": "agent",
                              "single_execution_default_min_sec": 1800,
                              "scope": "summed_attempt_elapsed_including_waits", "cancels_device_tasks": False},
            "help_request_fields": ["question", "missing", "checked_sources", "affected_units"],
            "receipts": {"path": "task_get.observability.case_receipts", "deduplicate_by": "receipt_id",
                         "display_owner": "calling_agent_or_client", "tool_return_is_delivery_ack": False},
        },
        "workbench": _workbench(),
        "flows": [
            {
                "name": "安装或卸载本机 Scout",
                "tools": ["scout_release_meta", "scout_install_token", "scout_install_status", "scout_list", "scout_uninstall"],
                "then": "安装或检查更新前可先调 scout_release_meta 查看当前 OS/arch 的最新稳定版本、build_id 和 release_tag；本机当前版本用 mino-scout status。安装先 scout_install_token 获取命令，再在本机执行匹配系统的命令，遵循客户端的本机执行权限，不要把 token 写进对话。用户要求卸载时调用 scout_uninstall 删除绑定，再执行返回的本机卸载命令。Nexus 不追加确认。",
            },
            {
                "name": "确认能操作哪些项目",
                "tools": ["project_list"],
            },
            {
                "name": "新建项目或删除误建应用",
                "tools": ["project_list", "project_create", "project_delete", "app_delete"],
                "then": "参数齐全且用户已要求该操作时直接调用工具。Nexus 不追加确认；参数缺失时补齐参数，删除须对应用户明确要求的对象。",
            },
            {
                "name": "配置项目脚本仓库",
                "tools": ["project_list", "project_script_repo_set", "repo_apps_get", "repo_apps_sync"],
                "then": "先用 project_script_repo_set 保存项目脚本仓库 URL 和分支；仓库地址不要带令牌，Nexus 不拉仓库也不保存 Git 凭据。本地用 authoring_workspace.py ensure 获取托管工作区，修改 config.yaml 并用 publish_repo.py 推送后，本机 mino-scout sync-repo-apps 会自动同步已提交的 config.yaml 到 Nexus（仅在无本机 Scout 或需兜底时手动调 repo_apps_sync）。",
            },
            {
                "name": "编写或修改用例脚本",
                "tools": ["project_list", "device_list", "debug_case", "debug_case_execute", "debug_case_status", "debug_case_cancel", "debug_case_reset", "debug_case_checkpoint", "debug_case_close", "session_events", "session_screenshot", "case_run"],
                "then": "先用本机 mino-scout status 和 device_list 核对节点/设备。debug_case 绑定本机编写工作区，不拉仓、不要求 commit；debug_case_execute 提交 code 或 script_path，保留设备和应用现场，刷新 pages/flows。先观察 nodes、验证定位及公共路径，再扩展完整用例。debug_case_status 查询请求，session_events/screenshot/artifact 读取同一证据；取消片段、重置和结束使用对应 debug_case 工具。写结果未知只读核验，不盲目重试。用 debug_case_checkpoint 记录草稿、完整实现、路径验证，后者绑定同版本执行证据。结束并确认停止后，固定完整 commit，case_run 带 debug_origin 引用检查点，从独立初始状态正式验证；远端节点只用于正式执行。",
            },
            {
                "name": "登记或维护项目需求",
                "tools": ["project_list", "requirement_list", "requirement_save", "requirement_update"],
                "then": "新建需求使用 requirement_save，至少传 project_id、title 和应用：单应用传 app_id，关联多个应用时传 app_ids。requirement_id 可选，未传时自动生成；source_url 是需求文档，cases_url 是用例文档。相同 requirement_id 重复保存会更新原记录。需求列表为空时不要调用 requirement_update；维护已有需求时先用 requirement_list 核对，再调用 requirement_update。写入结果未知时先重新读取 requirement_list 核对，不盲目重试。",
            },
            {
                "name": "按需求链接编写并执行脚本",
                "tools": ["requirement_list", "source_deliver", "device_list", "debug_case", "debug_case_execute", "debug_case_status", "debug_case_close", "case_run", "task_get"],
                "then": "requirement_list 返回需求 id、名称和渠道链接。飞书正文必须通过官方 Lark Agent Skill 机器读取全部分页与完整用例 ID，再调用 source_deliver；禁止用 Computer Use、浏览器截图或手工抄录代替。先锁定 agent workflow 的 expected_units；在本机 debug_case 中先观察和验证 pages/公共路径，再完成 tests/<需求ID>/<用例ID>.py。静态检查通过、结束调试并确认停止后，push 固定版本。case_run 传 script_targets：[{requirement_id, case_ids}]，revision 传已 push 的 commit，从独立初始状态正式验证。case_ids 为空只执行该需求目录下当前已有脚本，不等于原文全集；每批从 coverage.next_units 继续，脚本全集写齐看 all_implemented=true，正式全集通过看 all_verified=true。implementation_complete/verification_complete 只能表示当前阶段无未处理项，blocked_units 仍须单列，不能用其掩盖缺口。",
            },
            {
                "name": "让 Scout 跑整份脚本",
                "tools": ["case_list", "device_list", "case_run", "task_snapshot", "task_wait"],
                "then": "case_run 的 revision 传已 push 的 commit。兼容设备 executable=true 可立即调度，queueable=true 可提交一次后原地排队。保留原 task_id；waiting_resources 是等待、不是拒绝，空闲的独立设备可以先执行。Nexus 在资源可用后自动下发，不需要 Agent 反复查询或重提。按需读取同任务的状态或按版本等待；接单不代表正式通过。",
            },
            {
                "name": "让节点安装渠道程序",
                "tools": ["node_channel_program"],
                "then": "只转发给该节点下载中心已有的安装请求。Nexus 不下载安装包，也不接受临时地址。",
            },
            {
                "name": "查看一次执行",
                "tools": ["task_list", "task_get", "session_list", "session_events", "session_screenshot"],
            },
            {
                "name": "复用测试文件并主动准备缺口",
                "tools": ["resource_asset_list", "resource_asset_prepare", "resource_asset_prepared", "debug_case", "debug_case_execute", "case_run", "task_get"],
                "then": "文件分三种状态，不能混用。执行任务时生成：准备脚本把图片、模型、纹理、3MF 写到 case.output_dir（execution/<task_id>/attempts/<attempt>/output），再 case.assets.publish；publish 只接受该目录中的文件，复制到 ~/.mino/scout/assets/<账号>/library/<sha256>，返回 role=generated。本次任务继续用自己写出的路径。使用之前的：先 resource_asset_list 或准备任务的 reuse，只拿 {asset_id,version}，不打开旧任务 output，不重新生成，并派到 source.node_id。用例执行时：正式用例从 case_inputs 取引用，case.assets.fetch 校验库文件后复制到本次 output_dir/.assets/<asset_id>/v<version>/；用例只改这份副本。换节点得到 asset_not_on_this_scout。Git 和 Nexus 不放文件正文。缺资源先查目录、账号对象记忆、原需求和准备配方，在已配置预算内 resource_asset_prepare 去重领取，claimed=true 才准备；wait 继续独立用例，原结果未知不重复生成。准备登记后再恢复原用例正式验证。内部 plugin/session/参数错位由 Agent 查 schema 和已知映射修正，不转用户问题。",
            },
            {
                "name": "记录账号业务数据并准备输入",
                "tools": ["resource_account_select", "resource_account_list", "resource_account_create", "resource_account_update", "resource_account_import", "resource_account_data_list", "resource_account_data_save", "resource_account_data_delete", "case_run", "task_get"],
                "then": "Agent 先用 resource_account_select(data_requirements=[{kind, attributes}], env, app_id) 取得按资产记忆排序的空闲候选；明确需要补号时用 resource_account_create 或 resource_account_import，修改已有账号用 resource_account_update，批量导入先传 preview=true 核对再 commit。用 case_inputs 按用例 ID 或脚本路径传入 account_id 和业务对象。脚本 case.data.require 返回 data_missing 时，Agent 读取 task_get 的 cases[].data_missing 和本次证据，在已有授权范围内选择明确的准备脚本，通过 case_run(source_context={parent_task_id, purpose:\"prepare\", data_need}, case_inputs) 单独执行。准备脚本显式操作并 case.data.bind 输出对象和 account_id；Agent 核对 cases[].data_outputs、写入 resource_account_data_save，再用新的 client_request_id 和 purpose:\"resume\" 创建原用例的新任务，传回相同 account_id 与对象。Nexus 只保存关系和调度，脚本仓不含自动造数、换号或重试策略；写入结果未知先查询同一次 attempt，不能重复创建。",
            },
            {
                "name": "看资源或配置账号自动补池",
                "tools": ["resource_overview", "resource_device_list", "resource_account_list", "resource_account_create", "resource_account_update", "resource_account_delete", "resource_account_import", "resource_env_get", "resource_env_set"],
                "then": "登录方式、验证码策略、Gmail 收件箱、应用级 login_policies、手机号/Gmail 别名序号和自动补池策略由 Nexus 项目环境配置决定。selected 策略对指定应用优先于 all；只有 login.mode=auto 才会在缺号时自动补号，pool 只使用号池已有账号，hitl 转人工。不要把这些字段写进脚本仓 config.yaml。账号新增/修改/批量导入后回读 resource_account_list 核对；删除只用于用户明确要求删除的空闲账号。",
            },
            {
                "name": "恢复已结束 Web 任务的隔离资源",
                "tools": ["task_get", "device_list", "task_resource_reconcile", "task_resource_force_release", "task_write_safety_baseline"],
                "then": "正常任务结束后自动结算资源。账号租约超过 expires_at 及宽限期后，仅在任务已结束且持久停止证据有效时自动回收并写 lease_release；过期不证明停止。用户要求恢复历史隔离时调用 task_resource_reconcile(task_id)，由原 Scout 核验进程及浏览器停止，再原子释放槽位和账号；历史写结果未知时，不重复尝试 reconcile 或换节点绕过。用户明确要求复核并恢复该资源时调用 task_write_safety_baseline：Web 必须由原 Scout 证明旧代际已退役，或提供同代际 terminated_attempt 的准确执行进程树停止证明；均须无活动 worker、浏览器已关闭，并完整审计封存记录；复核只释放执行资源，保留历史未知结论，不核验业务复位、不自动重放原写动作。仅当本人已结束任务的 run/debug 租约残留、且 reconcile 无法覆盖时调用 task_resource_force_release(task_id, reason)，需说明原因且已具备停止证据；重复调用幂等，跨用户返回 task_not_found。强制或过期回收只解除资源租约，不解除业务写隔离、不改变原结论。无需登录 Workbench。",
            },
        ],
    }
    guide["testing_extensions"] = {
        "mobile_network": "Android/iOS 测试构建SDK通过原客户端只读取证。Agent用本机 mino-scout mobile-network-sdk export 导出并自己接入应用测试源码/构建，Android保留原OkHttp配置，iOS保留原URLSession及认证delegate；不要求人工点UI或维护资产。expect_response/expect_failure在动作前注册，response.expect.status/json_field/failure/latency/conditions绑定冻结观察。未接入或真机尚未验证明确blocked，不宣称任意App HTTPS已支持。",
        "network_conditions": "移动 app.network.conditions(offline,latency_ms,download_bps,upload_bps)是instrumented HTTP client作用域，不是全设备无线电。新配置及续租读回ACK；真实请求字节/时长/结束时租约另做断言，ACK不是PASS。finally核验恢复，丢worker后SDK最长10秒自动到期；缺恢复证据保留隔离。失败日志自动本地artifact并进入Allure/缺陷附件。Web用同接口、单独network_conditions grant，在原Chromium page target生效；offline读回navigator.onLine，限速读取真实request.sizes/timing作断言。Web配置归worker-owned context，取消/崩溃由既有进程树/context退役核验，不套用移动10秒租约。",
        "api": "脚本使用 case.api.get/post/request 和 response.expect.status/json_field/header/latency/schema；profile 为本账号 Scout 的本地配置引用，不把令牌写到脚本或 case_inputs。独立 API 执行目标的准入仍待接入，不能宣称已支持无浏览器节点。",
        "matrix": "case_run.case_matrix 按源 case_id 或脚本路径声明 [{id,inputs}]；每行保持源 ID 并独立 execution_unit/session/attempt 和冻结输入。不得把一次通过复用于其他输入行。",
        "pages": "编写时 case.assets.capture_page(app,page_key) 从真实 Scout 完整观察生成定位，逐个回读唯一性后发布本地页面资产；正式用例 case.assets.use_page 固定版本并回读。失效时 Agent 重新探索生成，禁止人工点一遍或坐标降级。准备输出通过既有 resource_asset_prepare/prepared 和 data_outputs 传回原用例。",
        "allure": "结束任务自动生成 Allure 源数据，task_report 汇总并由 Scout 本地渲染。所有文件和本地附件归资产库 reports，不进 Nexus 或脚本仓。Workbench Allure 为报告主入口；缺实例证据为 broken/skipped，不用摘要补 PASS。渲染器需本节点具备受支持运行时，源码隔离验证不代表节点已安装。",
        "defects": "Scout 对封存的正式业务失败仅自动排队 Jira 写回，task_defects_status 读回执，task_defects_sync 核验队列；Meego 使用 Agent 原生工具并提交 source_write_receipt。准备、编写、基础设施故障不建产品缺陷。未知建单/评论/附件结果只读核验，不能盲重发；附件与队列在本机资产库。不同账号节点凭据不共享。",
    }
    guide["testing_extensions"]["long_running_matrix"] = (
        "先锁定原文全集、输入素材要求与账号资源，再在Scout用case.flow.validate_inputs核验输入；"
        "公共环境阻塞用case.flow.require(name, probe, shared=True)保存一次真实失败证据。"
        "代表性debug路径验证后关闭调试取得停止证据，固定完整commit，使用case_run.case_matrix正式派单，Web并发先2–4。"
        "queue_timeout_sec独立限制Nexus资源排队（默认900秒、超时不派发）；run_wall_budget_sec、case_wall_budget_sec和phase_budgets分别控制任务/单例/阶段；自动任务预算在准入事务按实际保留lane冻结，不用短超时冒充成功。"
        "只读报告先task_snapshot，活跃任务用task_wait(after_version=version,timeout_sec=20)；调试已派发命令用debug_case_wait(terminal_only=true,client_request_id=原请求)，"
        "wait超时不取消、不重复execute，不用shell sleep轮询。缺工具时回退原只读status，不能重复派单。"
        "session_network分页读取脱敏网络证据，curl仅导出不执行，capture_gap/body_omitted不是完整回执。"
        "case.flow.phase记录阶段与本轮ID；completed/observed不是整例通过。resume仅用新任务和显式source_context，"
        "阶段reconcile须本次真实读取并断言；历史写未知先查原业务对象，再确认worker停止与资源释放，不盲重发。"
    )
    guide.update(agent_contract())
    return guide


BRIEF_HINT = "仅执行已有用例先用 agent_workflow_get(section=execution)；表尾向上传 case_order=source_desc，缺事实用 section=work_package，人工用例完成不等于脚本实现，缺绑定先核查原仓库，缺脚本由Agent实现；错选execute_only用agent_task_reconfigure纠正原任务模式；回写结果未知用原生 skill 只读核对并 source_write_receipt 关联原请求。细节规则用 agent_guide(detail='full') 读取；工具参数看 tools/list 的 inputSchema，不要凭记忆填字段。"
BRIEF_WORKFLOW_CONTRACT = (
    "先通过官方原生技能机读需求/用例并 source_deliver 取得成功 read_id；agent_workflow_init 仅传 source_read_id，"
    "Nexus 按回执锁定 expected_units（必须等于回执全集，不得因 smoke 或仓库现状缩小）。在 native/ 下编写原生 Playwright/Appium 用例"
    "（<CASE_ID>.spec.ts + package-lock.json），本机 `mino-runner check --json` / `mino-runner run` 验证后推送固定 40 位 SHA，"
    "正式执行统一走 CCG Fabric MCP：`fabric_devices` → `fabric_run` → `fabric_run_status`（COS 中心化产物 + Workbench 报告链接）。"
    "coverage.missing / verification_missing 非空时只能报告 X/Y 和剩余 ID；未完成只能 agent_workflow_report(final=false)，"
    "仅真实断言与已验证 COS/Nexus 证据可判正式 PASS。"
)
BRIEF_EXECUTION_CONTRACT = (
    "只读诊断（Tier 0：`fabric_devices`/`fabric_runs_list`/`fabric_run_status`/`project_list`）与单步本机 dry-run（Tier 1：`mino-runner check --json` / `mino-runner run`）免建看板直跑（不得宣称正式 PASS）；"
    "正式多步测试/QA（Tier 2）先调 agent_task_start(include_readiness=true) 一次建看板并拿就绪快照，在进度或回复中自然附带 board_url，同轮直接核验工作流绑定并推进已授权下一步（无需额外 startup_delivered 往返）；"
    "正式执行使用 `fabric_run` 派发到 CCG Fabric（Web/iOS/Android/Desktop `local:desktop-1`），通过 `fabric_run_status` 读取逐例断言与 COS 产物链接，并在回复附带 Workbench 报告链接。"
)
BRIEF_BOUNDARIES = [
    "读取飞书需求正文或用例表格必须用官方 Lark Agent Skill 机器读取原文，再用 source_deliver 接收完整快照；不得用 Computer Use、浏览器截图或手工抄录代替。读不完整就停下说明缺口，不能猜全集。",
    "不得用本地文件数或 case_ids=[] 反推原文全集；正式编写和执行覆盖必须与锁定 expected_units 对账。",
    "脚本不得硬编码账号、邮箱、手机号、密码或本机绝对路径；账号与 OTP 策略来自 Nexus 号池（`resource_account_*` / `resource_account_otp`），运行时参数通过 `mino-runner` 环境变量（`BASE_URL`/`APPIUM_SESSION_URL`/`MINO_DEVICE_SN`/`MINO_APP_PATH` 等）注入。",
    "目标 Web/iOS/Android/Desktop UI 正式执行与取证统一走 CCG Fabric（`fabric_devices` / `fabric_run` / `fabric_run_status`）+ `mino-runner` + COS/Nexus 产物；不得静默回退到平台 Computer Use、零散 Playwright/adb/Appium 或已退役的 Scout（`debug_case`/`case_run`）链路。",
]


GUIDE_SECTIONS = {
    "readiness": ("readiness",),
    "routing": ("workflow_trigger", "routing_decision", "routing_precedence", "forbidden_fallbacks"),
    "startup": ("agent_execution", "startup_preflight"),
    "execution": ("execution_reuse", "agent_execution", "agent_workflow", "testing_plan"),
    "boundaries": ("environment_boundary", "boundaries", "usage_contract", "enforcement"),
    "reporting": ("visible_receipts", "quality_contract", "workbench"),
    "workflow": ("agent_workflow", "testing_plan"),
    "knowledge": ("knowledge_capabilities",),
    "extensions": ("testing_extensions",),
}


def _readiness_snapshot() -> dict[str, Any]:
    from mino_nexus.contract.ownership import current_user_id

    uid = ""
    try:
        uid = str(current_user_id() or "").strip()
    except Exception:
        uid = ""
    fabric_enabled = False
    fabric_devices_out: list[dict[str, Any]] = []
    devices: list[dict[str, Any]] = []
    devices_by_platform: dict[str, int] = {}
    try:
        from mino_nexus.resources import ccg_fabric

        if ccg_fabric.is_configured():
            fabric_enabled = True
            for dev in ccg_fabric.list_devices():
                if not isinstance(dev, dict):
                    continue
                platform = str(dev.get("platform") or "unknown")
                online = bool(dev.get("online", True))
                if online:
                    devices_by_platform[platform] = devices_by_platform.get(platform, 0) + 1
                item = {
                    "device_id": str(dev.get("device_id") or ""),
                    "sn": str(dev.get("sn") or dev.get("device_id") or ""),
                    "platform": platform,
                    "node_id": str(dev.get("node_id") or ""),
                    "online": online,
                    "busy": bool(dev.get("busy", False)),
                    "source": "ccg_fabric",
                }
                if len(fabric_devices_out) < 16:
                    fabric_devices_out.append(item)
                if online and len(devices) < 12:
                    devices.append(item)
    except Exception:
        pass

    open_tasks: list[dict[str, Any]] = []
    if uid:
        try:
            from mino_nexus.assistant import agent_tasks

            rows = agent_tasks.listing(uid, limit=20, offset=0, detail="summary").get("items") or []
            for row in rows:
                status = str(row.get("reported_status") or row.get("status") or "")
                if status in {"completed", "failed", "cancelled"}:
                    continue
                open_tasks.append({
                    "task_id": str(row.get("task_id") or ""),
                    "title": str(row.get("title") or "")[:80],
                    "status": status,
                    "phase": str(row.get("phase") or ""),
                    "revision": row.get("revision"),
                    "intent": str(row.get("intent") or ""),
                })
                if len(open_tasks) >= 5:
                    break
        except Exception:
            pass

    held_resources: list[dict[str, Any]] = []
    if uid:
        try:
            from mino_nexus.core.database import session_scope
            from mino_nexus.models.execution_resource import ExecutionResource

            with session_scope() as db:
                held_rows = db.query(ExecutionResource).filter(
                    ExecutionResource.owner_user_id == uid,
                    ExecutionResource.state != "released",
                ).limit(10).all()
                for res in held_rows:
                    held_resources.append({
                        "resource_key": str(res.resource_key or ""),
                        "run_id": str(res.run_id or ""),
                        "sn": str(res.sn or ""),
                        "state": str(res.state or ""),
                    })
        except Exception:
            pass

    return {
        "section": "readiness",
        "owner_scoped": bool(uid),
        "fabric_enabled": fabric_enabled,
        "fabric_device_count": len(fabric_devices_out),
        "fabric_devices": fabric_devices_out,
        "devices_by_platform": devices_by_platform,
        "devices": devices,
        "open_agent_tasks": open_tasks,
        "held_resource_count": len(held_resources),
        "held_resources": held_resources,
        "workbench": _workbench(),
    }


def agent_guide(detail: str = "brief", section: str = "", topic: str = "") -> dict[str, Any]:
    detail = str(detail or "brief").strip().lower()
    if detail not in {"brief", "full"}:
        raise ValueError("invalid_agent_guide_detail")
    if section not in {"", "rules", *GUIDE_SECTIONS} or (topic and section != "extensions"):
        raise ValueError("invalid_agent_guide_section")
    if section == "readiness":
        return _readiness_snapshot()
    if section == "rules":
        from mino_nexus.assistant.agent_contract import FULL_AGENT_INSTRUCTIONS
        return {"section": section, "rules": FULL_AGENT_INSTRUCTIONS}
    guide = _full_guide()
    if section:
        if section == "extensions" and topic:
            if topic not in guide.get("testing_extensions", {}):
                raise ValueError("invalid_agent_guide_topic")
            return {"section": section, "topic": topic, "rules": guide["testing_extensions"][topic]}
        return {"section": section, **{key: guide.get(key) for key in GUIDE_SECTIONS[section]}}
    return guide if detail == "full" else _brief(guide)


GOLDEN_TOOL_PURPOSES: dict[str, str] = {
    "agent_guide": "Read this golden-path guide (or section='readiness' for live Fabric targets and open state).",
    "project_list": "List projects, applications, and configured script repository bindings.",
    "fabric_devices": "List online CCG Fabric targets (Web, iOS, Android, Desktop) and verify Fabric availability.",
    "fabric_run": "Dispatch native Playwright/Appium specs at a fixed 40-char Git SHA via CCG Fabric + mino-runner.",
    "fabric_run_status": "Inspect per-case assertions, framework status, COS artifact URLs, and the Workbench report URL.",
    "fabric_runs_list": "List recent Fabric runs to inspect history or reconcile uncertain dispatches read-only.",
    "fabric_run_cancel": "Safely cancel an in-flight Fabric run without deleting run records.",
    "resource_account_list": "Inspect available test accounts in a project pool without exposing credentials.",
    "resource_account_otp": "Resolve a real OTP for a leased test account (fixed rule, Gmail inbox, or human input).",
}


def _brief(full: dict[str, Any]) -> dict[str, Any]:
    knowledge = full.get("knowledge_capabilities") or {}
    return {
        "detail": "brief",
        "mcp_tool_mode": resolve_mcp_tool_mode(),
        "golden_tools": {name: GOLDEN_TOOL_PURPOSES[name] for name in GOLDEN_TOOL_ORDER},
        "fabric_tools": ["fabric_devices", "fabric_run", "fabric_run_status", "fabric_runs_list", "fabric_run_cancel"],
        "quick_start": [
            {
                "step": 1,
                "title": "Check online Fabric devices",
                "tools": ["fabric_devices", "project_list"],
                "action": "Call fabric_devices (and project_list if needed) to verify online CCG Fabric targets and bound project/repo defaults.",
            },
            {
                "step": 2,
                "title": "Write native specs with @mino/test",
                "tools": ["resource_account_list", "resource_account_otp"],
                "action": "Author native Playwright/Appium specs under native/<CASE_ID>.spec.ts using the @mino/test runtime SDK for 1-line account, OTP, and auth wiring, then dry-run locally with `mino-runner check --json` / `mino-runner run`.",
            },
            {
                "step": 3,
                "title": "Push fixed SHA, run on Fabric, and inspect evidence",
                "tools": ["fabric_run", "fabric_run_status", "fabric_runs_list", "fabric_run_cancel"],
                "action": "Push a fixed 40-char Git SHA, call fabric_run, and inspect real per-case assertions, COS artifact URLs, and the Workbench report URL via fabric_run_status.",
            },
        ],
        "rules": [
            "Ordinary development, code review, deployment, ops, or merely mentioning Mino does not trigger a QA workflow.",
            "Only a completed fabric_run (framework_status == 'completed') with real expect(...) assertions and verified COS/Nexus artifacts proves formal PASS; accepted/queued runs and local dry-runs are not PASS.",
            "Never hardcode credentials or fabricate accounts/OTPs; use @mino/test runtime SDK and Nexus account pool tools (resource_account_list, resource_account_otp).",
            "Never replay unknown writes; reconcile in-flight or uncertain dispatches read-only via fabric_runs_list and fabric_run_status.",
        ],
        "advanced_mode": (
            "Default mode exposes the 9 golden primitives directly without task-board or discovery boilerplate. "
            "Opt-in advanced QA workflow mode is available via MINO_MCP_TOOL_MODE=progressive (or full); "
            "read agent_guide(detail='full') or agent_guide(section='<name>') when needed."
        ),
        "sections": list(GUIDE_SECTIONS) + ["rules"],
        "detail_hint": "Call agent_guide(section='readiness') for a 1-call snapshot of online Fabric devices and open state, or agent_guide(detail='full') / agent_guide(section='<name>') for advanced workflow rules.",
        "environment_boundary": {
            "canonical_endpoint": "https://nexus.minocc.top/mcp",
            "scope": "Nexus is cloud-only via MCP; device hosts run CCG Fabric (`ccg`) + stateless `mino-runner`. Never probe local Nexus state, client auth/history, keychains, or private ports; repair OAuth via onboarding on 401.",
        },
        "knowledge_capabilities": {key: knowledge.get(key) for key in ("available", "missing")},
        "workbench": full.get("workbench"),
    }

NATIVE_CASE_FIRST_POLICY = "Native Lark/Meegle/Figma skills -> source_deliver; whole scope lock, current-case preparation; quality_standard_list freezes user rules; ask business gaps immediately, agent_task_inbox then acknowledge/verify; board progress is evidence-backed, not heartbeat."
