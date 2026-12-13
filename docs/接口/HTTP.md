# HTTP 接口

## Fabric 运行与制品存储

`POST /fabric/runs` 指定项目时需要项目写权限。`revision` 必须是 40 位十六进制提交 ID，`cases` 需包含 1 至 64 个匹配 `^[a-zA-Z0-9_.-]{1,128}$` 的用例 ID。`repo_url` 只接受 HTTP 或 HTTPS，设置 `MINO_FABRIC_ALLOW_LOCAL_REPOS=1` 后才允许本地路径。`MINO_FABRIC_ALLOWED_REPOS` 可指定逗号分隔的仓库地址前缀。

`POST /fabric/runs/{run_id}/cancel` 可重试。远端尚未确认停止时返回 `cancelling`，确认停止或租约到期后转为 `cancelled`。

`GET /fabric/storage/status` 和 `POST /fabric/storage/verify` 仅限管理员使用。前者返回当前上传后端 backend、s3_configured、本地用量 local_used_bytes、上限 local_max_bytes 和保留天数 ttl_days、trace_ttl_days。下载按每条记录的后端读取，切换上传后端不会搬迁已有文件。

以下路径以 `/fabric/runs/{run_id}/artifacts` 为基准。上传请求使用该次运行的 Bearer upload_token，单件上限 64 MiB。运行结束后令牌失效。新建预签名上传或清理本地制品时，系统会清除超过一小时的 pending 记录并尝试删除对应远端对象。

- `POST /presign` 提交 JSON 字段 case_id、name、mime、sha256、size。本地返回 multipart 模式，向 upload_url 提交同名表单字段和 file（无需 size）。原有 multipart 上传入口在两种后端均可用，服务端核对 SHA-256。
- presigned_put 模式下，将原始字节和返回的 headers 通过 PUT 发往 upload_url，成功后用运行令牌 POST 到 commit_url。存储请求无需运行令牌。提交通过 HEAD 核对对象存在且长度相符，SHA-256 由客户端声明。提交前运行详情隐藏该条记录。预签名地址在过期前可重复使用，请勿记录或分享。
- 运行所有者登录后可用 `GET /{artifact_id}` 下载，`inline=1` 请求内联显示。S3 默认由 Nexus 流式转发，`redirect=1` 返回 307 预签名地址。已淘汰文件返回 410，未提交或缺失返回 404。

本地目录由 `MINO_ARTIFACT_DIR` 指定。`MINO_ARTIFACT_MAX_BYTES` 默认 2 GiB。每次本地保存前或调用 `prune_local_artifacts()` 时清除到期文件，再优先淘汰 ZIP，各类按最早创建顺序淘汰。普通文件和 ZIP 的保留期分别由 `MINO_ARTIFACT_TTL_DAYS`、`MINO_ARTIFACT_TRACE_TTL_DAYS` 指定，默认 7 天和 3 天。

配置 `MINO_S3_ENDPOINT`、`MINO_S3_BUCKET`、`MINO_S3_ACCESS_KEY` 和 `MINO_S3_SECRET_KEY` 后启用对象存储。`MINO_S3_REGION` 默认 auto，`MINO_S3_PREFIX` 默认 fabric-artifacts，`MINO_S3_PATH_STYLE=false` 启用虚拟主机寻址，`MINO_S3_PRESIGN_TTL` 默认 600 秒。远端保留期由桶生命周期策略管理。

## 原生 quality 交付与 provider 退役（2026-12-04 工作树）

以下为当前源码接口，**开发回归结果已登记，非线上/业务验收**，不表示已发布、认证已完成或真实业务验证通过。Lark/Meegle/Figma 由 Agent 官方原生工具连接、读取、写入及读回；Nexus 只接收资料和回执，目标 UI/执行证据仍在 Scout。实现细节见 [原生资料与质量规范](../架构/原生资料与质量规范.md)。参考入口未取得本轮 web 校验结果，不能写成官网已核验。

新增 quality 扩展统一前缀 `Q=/project/{project_id}/quality`，要求 current_session，owner 来自当前执行身份并校验项目可见性。严格请求体拒绝额外字段、隐式类型转换及非有限数；成功为 `ok(...).data`。服务 ValueError：以 missing 结尾为 404，包含 conflict 为 409，其余 422；请求体校验失败为 422。

| HTTP（Q 为上述前缀） | MCP 工具 | 请求 / 回执 |
|---|---|---|
| `GET Q/integrations` | `integration_entries` | project_id 必须真实可见；返回 entries 与 `contract=native_delivery.v1`，只给参考入口，不做安装、授权或联网检查 |
| `POST Q/external/sources` | `source_deliver` | 完整原始二维表和精确 ID 清单；返回 status/receipt/retryable=false，成功 receipt.read_id 用于锁源 |
| `GET Q/external/receipts/{request_id}` | `source_delivery_receipt` | 查本人同项目原请求；原生项返回status/receipt/reconciliations/request_id/updated_at；旧writing/unknown可返回legacy=true及原身份，不重读provider |
| `POST Q/external/writes` | `source_write_receipt` | 原写入与读回引用/哈希；保存 Agent 外部报告，不是 Scout verdict |

来源必填：request_id（1–128）、provider（lark/meego/figma/custom）、source_ref（1–2000）、source_revision（1–200）、content_hash（64 位小写 SHA-256）、completeness、expected_units（≤1000）、table（≤10000 行）、columns（字段→0 起列号）。header_rows 默认 1、0–100；requirement_id/app_id/platform/provenance/source_id/expected_generation/confirm_rebind 可选。

虽然请求体允许 complete/partial/unknown，保存只接受 complete。content_hash 须等于原始 table 的 canonical JSON SHA-256；归一化后的非空用例 ID 及顺序须等于 expected_units。`provenance` 递归拒绝敏感键。`native_source_incomplete/native_source_hash_mismatch/native_source_manifest_order_mismatch/native_credentials_not_accepted` 为具体失败，不猜原文、全集或凭据。成功保存到既有 upload 来源及 CaseSourceSnapshot；收据 content_hash 是归一化源摘要，**不是**请求 table 哈希，receipt.units 排序集合与原 source_order 分开。

来源接收为单个外层 `BEGIN IMMEDIATE` 事务，source/save、claim/read、finish/snapshot 位于导入 savepoint；成功与 received 回执同提交，导入失败仅回滚 savepoint，保留 failed 原请求回执。前置校验失败直接 422；导入阶段被捕获的失败则返回 data.status=failed，不能仅凭 HTTP 200 判断已收到完整来源。新路径 receiving 为事务中间态，不正常提交 reconciliation_required；历史中间/不确定记录仍不算成功。相同 request_id/input 返回原回执，不同输入 `native_request_conflict`。响应丢失先 GET 原收据，不通过新 ID 重建来源。

外部写必填 request_id/provider/source_ref/operation/status；operation=create/update/delete/archive，status=verified/unknown/failed。可选 write_reference/readback_reference（≤2000）、expected_hash/actual_hash（空或64位小写）、workflow_id/case_id、receipt_set_hash、`verdict=""|passed|failed|blocked`、reconciles_request_id。unknown要求非空write_reference/expected_hash，否则native_write_original_identity_required（422）；verified 要求非空写/读回引用与匹配的非空 expected/actual hash，否则 `native_write_readback_required`。

新交付正式关联要求workflow_id与case_id同时给出，并且 **provider/source_ref/receipt_set_hash/verdict四项均等于服务端当前formal writeback candidate**。候选由formal_writebacks聚合全部所需正式目标，有testing_plan时使用各分项当前原始准入正式lineage；不依赖执行导航单目标过滤或有界预览，不满足返回 `native_write_current_formal_verdict_required`。回执固定 `verification=external_agent_reported_not_scout_verdict`；verified 不是 Nexus 亲自读回、业务 PASS 或远端缺陷已提交的独立证明。

结果未知时原生工具只读核对原写；新回执用 reconciles_request_id 指向原 unknown/failed，直接核对原NativeDelivery的同owner/project及provider/source_ref/operation/write_reference/expected_hash/workflow_id/case_id/receipt_set_hash/verdict不可变身份。该核对不刷新后来source current/formal候选，仍校验工作流范围；身份不同native_write_original_identity_conflict（409），缺原不确定收据native_write_original_uncertain_receipt_required（422）。原记录不覆盖。同request同内容在刷新工作流/候选前返回原receipt，不同内容native_request_conflict（409）。未解决的同例 unknown 阻挡后续外部写登记与正式准入；不能重放，也不能用用户回答解除未知写隔离。

历史workflow_sheet_writebacks的writing/unknown可通过legacy_original/legacy_context查原请求：校验同owner/project及原快照，投影原provider/source_ref/receipt_set_hash/verdict、operation=update、write_reference=原ID、expected_readback={cell,value}与expected_hash。以原ID为reconciles_request_id追加新核对回执时匹配**原历史正式身份**，而非当前新run候选；不覆盖旧行，不将旧写核对算作新交付确认。缺原快照/身份返回native_legacy_write_source_snapshot_missing/native_legacy_write_identity_incomplete等错误。

`next_action.required_action` 在需外部写/核对时给 `tool=integration_entries` 和完整有效 `arguments={project_id}`；`receipt_context` 另保存 workflow_id/case_id/provider/source_ref/receipt_set_hash/verdict，核对时附 reconciles_request_id。它不是可直接调用 receipt 的完整参数：Agent 先操作原生工具，再补稳定 request_id、operation/status、写/读回引用和哈希，通过 `source_write_receipt` 提交。多环境formal candidate聚合、历史writing/unknown桥接及原NativeDelivery核对/刷新前幂等已由核心128 HTTP覆盖；只读旧SQL回执本身不证明原生远端核对完成。

### 设计资料交付

`POST Q/documents` / `quality_document_save` 继续保存实际正文/table/source_url/provenance；更新需 document_id/expected_revision，稳定 request_id 保护重放。Figma 完整标准化正文须通过 file/version/root scope/hash 校验，provenance.kind=figma、version 与正文一致；不符为 figma_native_snapshot_identity_mismatch 等具体错误。保存后用既有 requirement document bind 关联 role=design。

设计上下文仍有 design_nodes/design_interactions/design_flows/design_gaps，impact 仍比较已登记的同 file/root 资料。所选子树完整不等于全文件/业务规则完整，设计渲染不作为运行截图或 PASS；Nexus 不再现场读取 Figma，也不声称监听未登记外部改动。

### 交付快照与Scout来源绑定

成功source_deliver的receipt.read_id及归一化content_hash用于脚本native_snapshot的source_read_id/content_sha256；逐例source_text/source_text_hash来自同一冻结来源，不能填原始table交付hash替代归一化摘要。CASE_SOURCE字面量另带kind=native_snapshot、url、case_id，可选requirement_id，不新增HTTP端点或协议字段。

Scout debug解析同次捕获脚本字节中的字面量；formal核对来源read_id/content_sha256与execution_contract，并核对逐例原文/hash及条目。旧feishu_sheet formal从execution_contract.source_text加载，不再provider读取；无契约旧字面量debug明确source_agent_native_snapshot_required。source_case工作包同时保留content_hash/source_ref/read_id/text_hash，完整原文供prepare_case_binding.py生成字面量；省略/partial不猜测。详见 [Scout来源绑定](../../../MinoScout/docs/CASE_SOURCE.md)，native来源回归已通过，helper新增6项计入总14。

### 退役入口与历史读取

| 入口 | 当前行为 |
|---|---|
| `POST /runtime/cli/query`、`/runtime/cli/execute`、`/runtime/cli/capabilities`、`/runtime/figma/read` | 410；旧 MCP cli_query/cli_execute/cli_capabilities/figma_read 已 disabled |
| `POST Q/documents/figma`、`POST /settings/docs/sync-feishu` | 410；自动 provider 导入不再执行 |
| `POST /assistant/workflows/{workflow_id}/sheet-writeback/{case_id}` | 410；case_sheet_writeback 已 disabled |
| `GET /assistant/workflows/{workflow_id}/sheet-writeback/{case_id}` | 仅历史 SQL 收据，read_only=true/remote_reconciled=false；不是远端对账，case_sheet_reconcile 已 disabled |
| `POST /runtime/plugins/install` | 校验本人节点后 410；plugin_status 不再显示 feishu/meego/figma |
| `POST /runtime/nodes/{node_id}/plugins/call` 的退役 provider | 410，底层 call_plugin 同时拒绝；配置/安装/删除旧 provider 不可用，不自动删除历史凭据 |

410 detail 为 `{reason_code:integration_agent_native, entry_tool:integration_entries, execution:agent_native, retryable:false, credentials_required_by_mino:false}`。某些历史来源/同步兼容入口仍用原状态码返回退役原因，见各节，不能假称所有退役路径统一 410。

## Allure 报告

`POST /case-runner/tasks/{task_id}/allure` 通知持久报告工作器并等待原任务的报告索引。成功仍只返回已封存的 `report_id` 与文件摘要；部分来源可用时保留 `missing_units`。等待上限后返回 `504 report_generation_pending`，客户端断开仅结束等待，后台继续同一任务。下载仍绑定指定 `report_id`，不会改读另一代索引。

## 质量规范、标准化用例与内部缺陷

| HTTP（同 Q 前缀） | MCP 工具 | 主要请求 / 回执 |
|---|---|---|
| `GET Q/standards` | `quality_standard_list` | presets/profiles/scopes/personal_defaults/effective；profiles 投影最新修订 |
| `POST Q/standards` | `quality_standard_save` | request_id/kind/name/rules；可选 profile_id、expected_revision=0、reference、personal=false；追加不可变快照 |
| `POST Q/standards/select` | `quality_standard_select` | kind/profile_id/revision≥1/personal=false；选择固定个人或用户×项目默认 |
| `POST Q/standards/validate` | `quality_standard_validate` | kind/content；可选 profile_id/revision、operation=create、reason；valid/issues/profile/semantic_review_required=true，不写资产 |
| `POST Q/cases` | `quality_case_save` | request_id/content；可选 case_id/expected_updated_at/requirement_id/profile_id/profile_revision/reason；返回既有 ProjectCase |
| `POST Q/cases/{case_id}/lifecycle` | `quality_case_lifecycle` | expected_updated_at、operation=archive/restore、非空 reason；保留脚本和历史 |
| `GET Q/defects` | `quality_defect_list` | items 为每个 artifact 最新修订，不只列 draft |
| `GET Q/defects/{artifact_id}` | `quality_defect_history` | history 倒序；无对应项可为空历史，不制造修订 |
| `POST Q/defects` | `quality_defect_save` | request_id；可选 artifact_id/expected_revision=0/operation=create/content/profile_id/profile_revision/reason；追加 snapshot |

kind=case/defect。规则允许 required/fields/quality/operations/instructions/mapping，规则≤64,000字节、content≤256,000字节；字段类型 text/list/text_or_list/number/boolean，支持 enum/min_items。profile hash 固定所有规范内容。预设是**不同的本地裁剪**，不是标准原文、条款认证或官网核验；实际字段差异表见[规范架构](../架构/原生资料与质量规范.md#3-用户可编辑的本地裁剪规范)。

选择优先级为显式修订 → 当前用户项目默认 → 个人默认 → minimal。personal=true 用 project_id 空串保存，但仍由当前项目入口校验用户。内置 preset ID 不可覆盖，自定义 kind/scope 锁定；相同请求不同内容、过期 expected_revision 拒绝。选择不会改已有任务/资产 standard。

用例 content 按 mapping 转 title/steps/expected/preconditions 等 canonical 字段，保留 standard_fields；缺 canonical 映射、来源绑定原文或过期 expected_updated_at 拒绝。已有规范继续用原冻结快照，归档用例先 restore；有 standard 的用例拒绝硬删除与 replace 隐式删除。公共旧PUT更新body支持standard_profile_id/standard_profile_revision/standard_fields/standard_reason，并接受客户端expected_updated_at及兼容updated_at；两时间不同或标准化更新缺/过期CAS返回case_revision_conflict，不拿服务端读到的当前时间替客户端CAS。lifecycle更改须走版本化archive/restore，deprecated先restore；preconditions的合法list映射转为换行文本用于canonical核对而保留原standard_fields。新旧公共保存边界43 HTTP + 9公共写检查通过，原始日志见开发实现记录。

内部缺陷 draft 允许 update/close/archive，closed 允许 reopen/archive，archived 允许 restore；每次 expected_revision CAS，沿用首次 standard，保留 operation/reason/actor/request_hash/previous_hash。预设非 create 要 reason，close 要 evidence；`submitted=false`，内部 close 不代表外部提交、修复确认或测试通过。工作流 bug finding 另有 expected_revision/standard_fields/reason 和 history，仍为 editing，不自动映射到 quality_artifacts。

### 内置 draft_cases

当前 tick 在循环前读取一次当前用户 effective case 标准（项目覆盖优先，否则个人），将冻结 case_standard 和历史 existing_standards 注入生成输入；新建按本次快照，修改按原用例标准。`_standard_drafts` 对模型输出实际执行规则、canonical 和已知平台检查，局部不合格项转 questions，不保存空占位例；ready case 继续保存。结果包含需求 draft_questions 与 ask_user actions。

该业务澄清输出不是自动写入 AgentTask 的 question/inbox，也不自动唤醒客户端。来源输入当前裁至 12,000 字符，不能声称完整原文读入；生成 status=ok 不表示全部用例完成或规范语义正确。核心128 HTTP已覆盖冻结规范注入及局部questions/ready保存；这些开发fixture不证明真实模型语义或生成澄清自动接入看板。

## case_first 与逐例脚本绑定

`POST /assistant/workflows/{workflow_id}/init` 接受 execution_policy 与 standards。新工作流默认 `{execution_strategy:case_first, lookahead_cases:5, preparation_scope:current_case, blocked_policy:ask_and_continue_independent}`；策略另支持 batch_first/plan_first、lookahead 1–20、current_batch/full、strict_wait。完整来源清单、目标矩阵与规范先锁定，source_order/attention 只是当前处理顺序与注意力投影，不缩小覆盖；已保存策略不原地改写。

`POST /assistant/workflows/{workflow_id}/script-binding` / MCP `agent_workflow_script_binding`，要求当前身份和原工作流归属，返回 `data.binding` 与 `data.coverage`：

| body 字段 | 校验与含义 |
|---|---|
| unit、environment | 非空；unit 必须在 expected_units 且属于该 environment 的 target_matrix |
| script_path | tests/ 下相对 .py 路径；拒绝绝对路径、..、反斜杠，不表示 Nexus 已读取仓库文件 |
| script_revision | 40或64位小写十六进制固定 commit；不能以分支名或 latest 代替 |
| request_id | 稳定非空请求身份，≤128；同 environment/unit 历史中相同 ID/内容幂等，不同内容拒绝 |
| expected_revision | 默认0；比较该 environment/unit 的绑定 revision，不是 workflow revision；成功 +1 |
| evidence | 非空引用列表；按 facts 校验，保留原 authoring/debug/静态检查依据，不等于 Nexus 核验了引用正文 |

binding 固定 source_read_id/source_content_hash 并追加 history。非 case_first、越界、活动 attempt 或未解决 unknown attempt 拒绝；具体原因包括 case_first_binding_policy_required、case_script_binding_scope_invalid、case_script_binding_fixed_revision_required、case_script_binding_revision_conflict、case_script_binding_original_attempt_pending。当前通用 workflow HTTP 适配对 ValueError 返回422（Unknown workflow/source_read_missing 为404），不能套用 quality 扩展的409错误映射。

无 testing_plan 时可据 requested 集合的 incremental bindings 准入，不要求后续全套脚本/数据 ready；本次仍需对应 obligation、verification plan、源哈希/固定提交、资源/业务答案门禁。已有 testing_plan 仍要求其完整分项，不能用逐例绑定拆计划。显式倒序、20项阻塞预览不裁全集、smoke增量准入和strict_wait边界已由核心128 HTTP回归覆盖，不由预览条数推断覆盖完成。

## 停用接口收口（2026-12-01）

- `GET/PUT /assistant/group-policies`、`GET /assistant/capabilities`、`GET/PUT /assistant/media-settings` 返回 410，不读取旧渠道、不保存配置。展示偏好、MCP 授权、执行记录与通知订阅保留。
- `GET /assistant/turns/{id}/messages` 只读取已有正文；缺正文的历史 IM 记录返回 `available=false`、`reason_code=im_channel_retired`、`retryable=false`，不请求 Scout IM 历史、不误报离线。已有正文及发送确认标记保留。
- `POST /nav-fsm/{app_id}/alias-governance/apply` 返回 410，不读取或改写 draft；Atlas 命名及手动编辑保留。
- MCP 通用转发工具说明不再推荐 `plugin.im.*`，明确该功能已移除。此为 2026-12-01 的收口范围；当前 provider 读取/写入另外退役，见本文开头，不再推荐旧 CLI 入口。


## 等价飞书输出绑定

原 `source_read_id/source/expected_units` 是不可变执行输入；文件输入不能当作飞书行定位。

- `POST /assistant/workflows/{workflow_id}/sheet-output/preview`：`task_id/output_read_id`，只读。要求同项目当前成功完整来源、真实 scope 任务；比较完整 ID、规范原文及物理顺序，返回 `expected_revision/proof_hash`、完整快照与映射摘要哈希。
- `POST /assistant/workflows/{workflow_id}/sheet-output/bind`：上述字段及 `event_id/expected_revision/proof_hash/confirm_equivalent_output=true`。单个 `BEGIN IMMEDIATE` 事务重算并只追加 `sheet_output_binding`，revision +1，不写表/派发/改锁。原任务绑定、结果列/表头须明确；活跃尝试/任务/未闭合调试、未知写与隔离拒绝。相同事件/请求幂等；不同事件/内容或替换输出拒绝；revision/proof/event 冲突返回409，条件缺口422。
- `GET /assistant/workflows/{workflow_id}/sheet-output`：只读原提交收据；可在后续活跃执行或来源过期时读取，`stored_binding_only` 不证明当前源或业务结果。未知提交先对照原 event_id/request_hash，不猜新请求重试。

绑定保存全部原输入、选集、目标、脚本、尝试、任务上下文和证据。execution 保持输入 `source_read_id/source/source_position`；新增 `output_source_read_id/output_source`，候选行/结果列与 durable identity 使用输出快照。此为保留的等价输出元数据接口，不恢复 provider 执行。当前 execution 的输出证明缺口投影为 `output_gap.reason_code=native_output_rebinding_required`；执行仍使用原输入锁，Agent 核实目标后做原生交付，不猜物理行或改原文。正式候选与 `source_write_receipt` 使用当前 provider/source_ref/receipt_set_hash/verdict；旧回写 GET 仅查 SQL，不做远端 reconcile。

## 测试账号可用环境

账号新建、PATCH 与整表保存支持 `envs: string[]`（例如 `["pre", "prod"]`）；必须非空、最多 100 项、去重且属于当前项目环境。省略时保留已有范围，旧 `env` 单环境写入兼容为单元素列表。新增账号省略环境时使用项目默认环境。占用期间禁止变更环境范围，普通字段更新不清空已有环境或凭据。

账号读模型返回 `envs`，兼容 `env` 为首个环境。`GET /project/{project_id}/accounts?env=prod` 按范围成员关系筛选，不复制账号。选号与领取都重新校验范围；租约与实际下发账号的 `env` 为本次执行环境。多个环境共用账号级互斥，Web 登录快照不跨环境复用。

## 测试账号生效应用

`POST /project/{project_id}/accounts` 要求非空 `app_ids: string[]`；`PATCH /project/{project_id}/accounts/{account_id}` 可省略该字段以保留原范围，但显式空数组会被拒绝。范围是应用多选，服务端校验应用属于当前项目，最多 100 项，去重保存。占用期间不可变更范围。账号列表、详情与分配结果返回保存的 `app_ids`，但绝不返回密码或验证码值。`GET /project/{project_id}/accounts` 要求 `app_id`，Workbench 账号管理固定读取当前应用范围，不存在省略后读取全部应用的降级路径。

`POST /project/{project_id}/accounts/pick`、`POST /project/{project_id}/resources/accounts/select`、账号详情、预约和取码都要求目标 `app_id`；指定账号同样执行范围检查，不能因传入账号 ID 绕过。历史空范围账号不匹配任何应用。运行环境与登录方式校验继续执行；自动补号保存本次目标应用范围。

## 部署与来源

Workbench 与 Nexus 独立部署。正式 Workbench 构建时用 `VITE_NEXUS_URL` 指向 Nexus，HTTP 与 WebSocket 都使用该 origin；静态站点或 CDN 域名必须写入 Nexus 的 `MINO_WORKBENCH_ORIGINS`。`/node` 仍供 Scout 使用，协议不变。未登录 WS 仍以 1008 拒绝；CORS 默认只允许开发来源，不信任任意跨域来源。

`/health`、`/packs`、`/flow-blocks` 保留为 API。对应 UI 页面为 `/admin/health`、`/admin/packs`、`/admin/flow-blocks`，防止浏览器刷新误取 API。`/static` 为上传资源，不被 SPA 覆盖；静态资源缺失返回 404。

正式 Nexus 通过无端口公网 HTTPS 域名提供服务，配置 `MINO_NEXUS_PUBLIC_URL`（例如 `https://nexus.minocc.top`）；内部监听端口不是客户端入口。开发 Nexus 50101、Workbench Vite 60101。Nexus 在线更新 HTTP/MCP 工具已移除，改为安装 wheel 或更新容器 tag；Workbench 由自己的静态发布链路升级；`/releases/scout/*` 与 Scout 安装能力保留。

## 会话执行证据

`GET /case-runner/sessions/{session_id}/execution-evidence` 只读取当前账号的历史会话。

`GET /case-runner/sessions/{session_id}/locator-chain` 只读定位链轨迹。按会话汇总 `hit/miss/ambiguous/skip/config`，附带 `runtime_context.locator_chain`（`enabled/platform/structural`）。命中回写草稿不经过此接口。android / web / mac / win 都先走结构链；树空记 `miss`（`structure_empty`），再看图兜底。Workbench 尚未做展示页，本仓只提供只读 API。
可选查询参数 `expected_instance_id`、`expected_nexus_build_id`、`expected_node_id`、`expected_build_id` 是测试计划中的预期值，不自动采用当前实际值。
实例不符返回 409（`instance_mismatch`），会话不可读或跨账号返回 404，未认证返回 401。
返回实际 Nexus 实例/build、Scout 节点/进程/build、设备、结果事件序号、源码提交与快照摘要以及可复制的引用。
`state=verified` 只代表该会话的执行版本与预期一致且用例通过；缺预期、旧回执、源码变化、未结束或读取截断均不能通过。旧 build/节点/进程不符返回 `state=failed`。
固定 `scope=session_execution`、`web_chain_verified=false`、`mcp_regression_verified=false`，不把局部执行证据升级成正式 Web 闭环或 MCP 回归结论。不建设跨 Nexus 代理或归档库，删除测试库后原引用不可读取。

开发准备绑定可选 `expected_instance_id`；`probe` 同时核对目标实例与 build，401/403 明确失败。实例/版本检查不执行用例。IDE 项目按应用保存的开发电脑、连接、项目路径明确路由，不再要求 `development_ide_projects` 样例登记，也不按 MINO 源码目录名拦截。项目与源码目录须在所选开发电脑上存在，源码须位于项目目录内。失败回执可携带 `reason_code`、`remediation`、`error_field`，供 Workbench 显示具体原因、处理办法并定位配置字段；保存、连通与项目核对是不同状态。

`check` 可带项目级 `runtime` 及 `support.inspect_running/restart/restart_reason`。启动前检测当前 PyCharm 管理的已有项目实例；返回 `reused_existing=true` 时仅复用并验证，不再次执行启动配置。`probe` 检测到运行实例时也返回 `reused_existing=true`，无需额外激活；未配置健康地址仍可使用该实例并返回进程状态，不据此声称 HTTP 或业务功能正常。Workbench 默认显示“已使用现有实例”，刷新操作展示排队/加载、更新时间与完成反馈。开发联动按真实工具选择：`support.restart_mode=run_control_mcp` 时用社区 MCP Run Control 与 PyCharm 原生 MCP 按项目/配置/sessionId 控制普通 Run 和 Debug；`debugger_mcp` 仅用于已确认的调试会话。已有 Debugger 连接可自动复用已保存且属于同一 PyCharm 的原生连接，不重复导入、不猜测端口。`action=stop` 与启动/重启使用同一权限、revision 和互斥。缺少普通 Run 控制工具时返回 `restart=false/run_control_required`；连接成功不能冒充可重启，普通 Run 不再要求手工先切换为 Debug。停止后确认进程实际退出，再启动同一配置；不可调试配置不再被 canDebug 阻断普通 Run 控制。新运行状态可含 `scope=configuration`、`session_id/debug_state`，超时只读恢复原会话，不通过终端停止或自动重发。Workbench 按已保存的当前 revision 检查、配置名与权限恢复配置阶段；全部完成显示详情及三个已完成步骤，运行状态独立显示。

UI **只**访问明确配置的 MinoNexus origin。正式环境不使用 mDNS、内网名或本机地址兜底；缺少有效公网 HTTPS 配置时拒绝生成客户端入口。mDNS 仅用于显式开发环境。

## 手动导入用例

### 工作区聊天附件（2026-10-21）

`POST /project/{project_id}/collab/workspaces/{topic_id}/attachments` 接收 multipart `file`。
PNG、JPEG、WebP 截图最大 8MB，校验解码后转存 PNG；普通文件最大 20MB，空文件拒绝。
上传只创建当前工作区的附件消息，不解析或导入用例。归档与历史工作区不可上传。
`GET .../{topic_id}/attachments/{ref}` 沿用项目与工作区归属校验；截图返回 `image/png`，
普通文件返回 `application/octet-stream` 和带原文件名的下载响应。旧截图保持可读。
Workbench 输入框附件按钮用于聊天文件；用例导入通过工作区顶部菜单「导入用例…」进入，
仍需明确核对并确认才写入用例。

项目用例手动导入沿用既有预览/确认流程。当前服务端远端读取仅保留用例 API；旧飞书表格读取已退役，外部用例表先由 Agent 原生读取并经 `source_deliver` 交付。
独立来源配置页、定时读取循环、失败退避调度、自动解析和每日预算调度已删除。
手动 API 导入读取由用户触发，不自动改写用例；native 来源交付则明确创建/更新来源快照，两条入口不能混同。

- `GET /project/{project_id}/cases/import/sources`：返回本人在线且支持读取的节点
  `{items:[{id,label,kinds}]}`，单节点自动选择。要求项目维护权限。
- `POST /project/{project_id}/cases/import/read-source`：
  `{kind:"case_api",operation:"read"|"projects"|"sessions",configuration:{...}}`。
  认证会话决定 owner，Scout 必须属于该账号。复用现有 `node.source_read` 协议。
- 历史 `kind=sheets` 请求返回 `integration_agent_native` 参数错误；sources 节点清单不再声明 sheets 支持。不从残留前端选项推断读取仍可用。
- 用例接口项目发现只需 `{node_id}`，会话发现还需 `service_url/remote_project_id`。
  返回 `{items:[{id,label}],service_url}`；读取配置包含 `node_id/service_url/remote_project_id`、
  `scope=project|session`，会话范围还需 `session_id`，返回 `{table,filename}`。
- 读取后沿用字段核对、解析预览、冲突审阅和确认导入接口；未确认时不写用例。
  远端 `id` 以 `api-{remote_project_id}-{id}` 作为导入编号，避免跨项目冲突。
  `test_result` 等远端元数据只展示在原始表格中，不充当本地执行结论。

账号在「设置 → 节点 → 接入配置 → 工作项 → 用例服务 API」保存，密码交由 Scout
现有凭据管理保存。导入弹窗不接收密码、token 或任意 API 路径，Nexus 不直连外部服务。
服务地址在「管理 → 集成配置 → 用例服务 API」统一保存，默认 `http://192.168.22.9:3001/`。
`GET /settings/integrations/case-api` 需要登录，返回 `{base_url}`；`PUT` 接收同形 body，
仅管理员可写。地址校验为 http/https 根地址并去掉末尾斜杠，独立存入 SQLite
`settings.id=case-api-integration`，不包含邮箱、密码或 token，不改动其他系统设置。
Nexus 在每次发现项目、发现会话和读取用例时注入该地址；请求携带的旧地址与当前配置不一致
时拒绝读取，重新发现项目后可继续。Scout 仅在自己的已认证绑定中读取本节点账号，
使用 Nexus 下发的地址。节点不再配置服务地址；旧版本 Scout 需升级以使用统一管理的地址。
历史 `/project/{project_id}/case-sources` 接口保留手动兼容和历史查询，不再接受
`enabled/auto_compile/interval_seconds/daily_build_limit` 等调度参数。

## 导入时添加需求分组

`POST /project/{project_id}/requirements` 接收 `{app_id,title}`，要求当前项目维护权限并验证
应用属于该项目。仅向该应用现有的 SQLite `env.automation.qa_process.requirements` 追加
一个有 ID 和名称的分组，保留其他配置；不启动分析或模型调用。名称去首尾空白，长度
1–200，空名称拒绝；同一应用同名请求返回已有 ID，避免重试重复创建。
可选 `requirement_id`（字母开头，最长 64，作为 `tests/<需求ID>/` 目录名）和 `source_url`
（http/https 渠道链接，例如飞书文档）。同一项目内需求 ID 不重复；再次提交同一 ID 时更新链接。
`PUT /project/{project_id}/requirements/{requirement_id}` 接收 `{app_id, source_url, title}`，
用来改链接或名称。`GET` 在原字段外返回 `source_url` 和 `app_id`。

`GET /case-runner/requests/{request_id}`（MCP `task_admission`）：按当前用户和原 `client_request_id` 查询。成功时 `data` 保留 `request_id`、`run_id`，增补同值的 `task_id` 和 `admission_state: "accepted"`。仅确认 Nexus 受理，不表示 Scout 已接单、执行或通过。已知任务号后只查原任务，详情失败也不改为新提交。未找到回执返回 404、`detail: "run_request_not_found"`，不证明写入没有发生。Agent 不重放；工作台仅在用户显式恢复、精确收到此响应且原请求完整时才可按同号同内容提交，由服务端事务去重。

`POST /case-runner/run` 的设备选择可以是明确的 `sn`/`sns`，或 `pool_tags`（最多 16 项，各项不超过 64 个字符且不含空白）。两种选法不能混用。标签采用全匹配，只在当前账号可执行的兼容虚拟槽位中按负载选一台；允许排队时没有空闲候选才考虑占用中的兼容槽位。`GET /device/pool` 仅列资源，不代替应用/渠道准入。

`POST /case-runner/run` 增加可选 `script_targets: [{requirement_id, case_ids}]`。
带上这个字段时按脚本直接下发，不再读取用例正文。`case_ids` 为空时，由持有设备的 Scout
列出 `tests/<需求ID>/*.py` 后逐条执行。指定了用例 ID 时路径为 `tests/<需求ID>/<用例ID>.py`。

导入弹窗在没有需求分组时显示名称输入和「添加分组」，默认名称为「导入用例」。成功后
立即更新列表并选中新分组，继续选择文件或核对已选文件。失败时保留输入和文件状态。

开发 Workbench 显式配置 `VITE_NEXUS_URL=http://127.0.0.1:50101`；正式 Workbench 必须配置公网 HTTPS origin，不以网页来源或内网地址代替。

## 登录

1. `GET /sys/server_info` —— 登录页 ping。连不上提示「无法连接服务器」。
2. `GET /auth/status` —— `{ logged_in, needs_setup, mail_configured, ws_token, ... }`
3. `POST /auth/login` body `{ username, email, password }`
4. 成功 `{ code: 200, data: { token, ws_token, user_id, role, ... } }`
5. 之后 HTTP `Authorization: Bearer <token>`，WS `/ws?token=<ws_token>`（与 token 相同）

首次启动若还没有账号，会写入本地初始账号：

| | |
|---|---|
| 用户名 | `admin` |
| 密码 | 环境变量 `MINO_BOOTSTRAP_PASSWORD`，缺省 `Mino@local` |
| 角色 | `admin` |

账号角色只有两种：`admin`（管理员）与 `user`（用户）。旧角色名会映射：`platform_admin`/`org_admin` → `admin`，其余 → `user`。

- **Workbench**（`X-Mino-Client: console`）：仅 `admin` 可登录；登录用账号密码。非管理员返回 403「仅管理员可登录控制台」。
- **Workbench**（`X-Mino-Client: studio`）：邮箱登录 / 邮箱注册。注册**不**校验验证码，只查邮箱格式与是否已注册。

数据目录：开发 `~/.mino-dev/nexus`（`MINO_NEXUS_DEV_DATA_DIR`），正式 `~/.mino/nexus`（`MINO_NEXUS_DATA_DIR`）。

## 客户端门禁

请求头 `X-Mino-Client: console|studio`。

| | Workbench | Workbench |
|---|---|---|
| `/auth/users` 写 | 允许 | 允许 |
| `/settings/mail` 写 | 允许 | 允许 |
| `/packs` 写（builtin） | 允许 | 允许 |
| `/settings/plugins` 写 | 允许 | 允许 |
| `/settings/ai/providers` 写 | 403 | 允许 |
| `/runtime/nodes/install-token` | 403 | 允许 |
| `/runtime/nodes/{id}/command` | 403 | 允许 |
| `/runtime/nodes/{id}/plugins/*` | 403 | 允许 |
| `/project` `/app-automation` `/task` 写 | 403 | 允许 |
| `/nav-fsm` 写 | 403 | 允许 |
| `/case-runner` 写 | 403 | 允许 |

## Scout 安装

安装包在 **Scout GitHub Release**，不进本仓数据目录，也不要在服务器上维护 zip / dmg / exe。

发布清单由 Nexus 的 Scout 接入服务读取并用于确定实际可安装目标；Workbench 通过 Nexus 获取安装命令：

```
https://github.com/<owner>/MinoScout/releases/latest/download/manifest.json
```

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/runtime/nodes` | 当前账号归属的全部节点；管理员的已归属节点按本人 owner 过滤，另外可见未归属节点以便认领。`studio_id` 仅兼容、不授权。离线节点仍列出 |
| POST | `/runtime/nodes/install-token` | 签发登录账号的 15 分钟单机安装凭证；返回 `install_id`、`expires_at`、`nexus_url`、实际发布 `targets` 和各系统 `commands`；`Cache-Control: no-store` |
| GET | `/runtime/nodes/installations/{install_id}` | 仅签发账号可查询；不返回凭证。状态 `pending` / `expired` / `registered` / `revoked`，以及本次注册节点的名称和在线状态 |
| POST | `/runtime/nodes/{node_id}/revoke-token` | 当前 owner 吊销本人单节点长期凭证并断开该连接；其他节点不受影响 |
| PATCH | `/runtime/nodes/{node_id}` | 仅本人节点；拒绝转移 owner、共享节点或重新关联 studio，本轮不提供节点转移 |
| POST | `/runtime/nodes/{node_id}/command` | Workbench 对已连接节点下发 `stop` / `restart` / `update` / `sleep` / `wake`。离线 409。`start` 400（进程已退出时不能远程拉起） |
| POST | `/runtime/nodes/{node_id}/plugins/config` | 把该节点的插件参数转到 Scout。body：`kind`、`plugin_id`、`values`、`clear`。Nexus 不落库。离线 409 |
| POST | `/runtime/nodes/{node_id}/plugins/install` | 历史兼容入口；Lark/Meegle/Figma provider 已退役，不再安装；渠道程序用 channel-programs 或 node tools |
| POST | `/runtime/nodes/{node_id}/plugins/remove` | 历史兼容入口；退役 provider 不可通过此入口删除，既有凭据保持原样 |
| GET | `/runtime/nodes/{node_id}/workload` | 合并 Scout `device_workload` 与 Nexus 在途 run（按 sn） |
| GET | `/runtime/nodes/{node_id}/logs?lines=` | `EXECUTE node.log_tail`（Scout ≥ 下一版含该指令） |
| POST | `/device/{sn}/ime/system` | Android 设备恢复系统输入法（关闭 ADB Keyboard） |
| GET | `/releases/scout/latest` | **客户端不用。** 兼容旧调用的可选代理；未设 `MINO_SCOUT_MANIFEST_URL` 时 404。不存文件 |

Workbench 不提供 Scout 安装或包配置。

## 还没搬的

HITL 问人界面、排期 cron、基线库、从设计稿/定位抽登录图标（CLIP/视觉）、完整 3500 行 Agent 恢复/拟人化路径。

已经可联：登录、概览、账号、发信、模型 Key、**技能**（`/settings/ai/skills`）与 **Jobs**（`/settings/ai/jobs`）prompt 编辑、角色 prompt / 对话、扩展包只读、节点列表、项目/应用/环境/号池、自动化配置、**Case Runner 下发与轮询**（无 Scout / 无 Key 时任务失败并带中文原因，不再 501）、**项目用例库导入 preview/commit**。Figma 自动同步已退役，资料改为原生交付；内置 draft_cases 的规范注入与局部澄清见本文开头，不据此推断旧 UI 推进入口已恢复。

## 项目用例库与导入

用例真源表 `project_cases`，唯一键 `(project_id, case_id)`。导入需先选 `requirement_id`，经 preview → commit；冲突逐条或批量选「覆盖 / 保留」。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/project/{project_id}/cases` | 项目用例列表。每条含 `step_keys_summary`（含 `ui_automation.coverable` / `blocked_by` / 逐步 `lights`） |
| GET | `/project/{project_id}/cases/{case_id}` | 单条用例 + `step_keys_summary`。`coverable=false` 时 Workbench 选用例应禁用开跑。用例含 `script` / `pretest` / `posttest` |
| PUT | `/project/{project_id}/cases/{case_id}` | 保存用例。`script` / `pretest` / `posttest` 缺省不改；传入空串则清空。`script_platform` 为 `mac` / `win` / `android` / `ios` / `web` 时写入该端脚本。脚本须分别定义 `run(case)`、`pretest(case)`、`posttest(case)` |
| GET / PUT | `/project/{project_id}/script-repo` | 用例脚本仓库地址和分支。GET 同时返回本机 `workspace.root`、`workspace.checkout`、`workspace.venv` 及已有检出状态；读取不触发 clone。PUT 需项目维护权限。库中只保存仓库地址 |
| POST | `/project/{project_id}/script-repo/check` | 检查工作目录里的本地脚本。body：`case_id` 或 `path`。需项目维护权限 |
| PUT | `/project/{project_id}/cases/{case_id}` 的 `script_path` | 这条用例在仓库内的相对路径，例如 `cases/login.py` |
| GET / PUT | `/project/{project_id}/case-scripts` | GET 仍可读历史上通过接口保存的项目级前后置。PUT 拒绝，脚本在本机仓库里修改 |
| GET | `/project/{project_id}/requirements` | 导入可选需求（项目内各 App 聚合） |
| POST | `/project/{project_id}/cases/preflight` | `{app_id,case_ids,recompile_stale?:false}`；默认只读，返回 `runnable` / `blocked`（不含 advisory）；启动入口传 true，以当前用例排队修复失效产物并返回 `compilation_jobs`，需项目维护权限 |
| POST | `/project/{project_id}/cases/import/preview` | 解析表格。每行：`steps_parsed` / `expected_parsed`（编译出的事件）、`remark`（不可覆盖的人话）、`ui_automation`。`flags` 仍是机器码。**不拦入库** |
| POST | `/project/{project_id}/cases/import/commit` | 写入；body 含稳定 `client_request_id`、`preview_token`、各行 `on_conflict`；同身份同输入复用回执，输入变化 409。`block_on_step_key_issues` 省略时用设置默认；旧预览调用可回退到 token 身份，直接 rows 提交必须提供身份 |
| GET | `/project/{project_id}/cases/import/receipts/by-request/{client_request_id}` | 按本账号/项目的提交身份只读查询；预览删除或过期不影响回执 |
| GET | `/project/{project_id}/cases/import/receipts/{receipt_id}` | 按回执 ID 查询原始行、逐行结果、汇总、`pending`、`receipt_state`；他人/不存在 404 |
| POST | `/project/{project_id}/cases/import/receipts/{receipt_id}/resume` | 明确续交待处理行；有效准备租约不重领，已写行不重放。失败/受阻行需新建预览，原始输入准备中断不自动重复解析 |
| DELETE | `/project/{project_id}/cases/{case_id}` | 删除单条用例 |
| POST | `/project/{project_id}/cases/delete` | 批量删除；body `{ case_ids: [] }` |
| POST | `/project/{project_id}/cases/{case_id}/resource-key/compile` | 从前置编译 `resource_key` |
| POST | `/project/{project_id}/cases/{case_id}/step-keys/compile` | 编译操作/预期 → `meta.step_program_keys` + `key_compile_warnings` |
| POST | `/project/{project_id}/cases/step-keys/validate` | 校验用例文案密钥（未知块/屏、fallback） |
| GET | `/settings/case-resource-key` | 词汇表；含 `console.entries_by_layer`（operation/expected 分组） |
| GET | `/settings/case-resource-key/registry` | 聚合 catalog + 逻辑块 + Nav 屏 `key_ref`（`?app_id=`） |
| GET / PUT | `/settings/case-import` | 导入策略：`block_on_step_key_issues_default`、`preview_batch_size`、`compile_regex_fallback`（默认 false，关闭后未命中 LLM 的语句不再走目录正则兜底） |
| GET/PUT | `/nav-fsm/{app_id}/screen-key-refs` | Nav 屏幕 `meta.key_ref` |

## 设备输入法（Android）

Nexus 不直连 adb；经在线 Scout 下发 `set_input_method`。设备未安装时 Scout 会尝试从 GitHub 下载 [ADB Keyboard](https://github.com/senzhk/ADBKeyboard) 并 `adb install`，再切换。Scout 进程每次启动 REGISTER 前也会走同一套逻辑。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/device/{sn}/ime/adbkeyboard` | 将该 sn 对应 Android 设备默认输入法切到 ADB Keyboard。设备离线或 Scout 无应答时 409/502 |
| POST | `/device/{sn}/ime/system` | 关闭 ADB Keyboard，切回其它已启用系统输入法（经 Scout `set_input_method` + `ime=system`） |

两条输入法接口共用 `device_ime._dispatch_set_input_method`，固定下发 `executor_order=["adb"]` 和 `selected_impl={"executor":"adb","runs_on":"scout"}`。管理操作即使 `run_id` 为空，也必须满足普通设备动作的唯一执行器合同；不得省略 `selected_impl.executor` 或让 Scout 自动补选。无可用系统输入法、设备离线和 Scout 执行失败仍返回实际错误，不视为切换成功。

旧 `POST /app-automation/qa-process/import/{app_id}` 的 `kind=cases` 已停用，请走上述 preview/commit。

## Jobs（LLM prompt 真源）

Workbench **Jobs** 页读写下列 API。Workbench 写入口经 `client_gate` 拦截。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/settings/ai/jobs` | 列表（含 `system_blocks` / `user_blocks`） |
| GET | `/settings/ai/jobs/health` | 启动烟测：每条 enabled job 能否 render |
| GET | `/settings/ai/jobs/{id}` | 单条 |
| PUT | `/settings/ai/jobs/{id}` | 保存块或 `{ reset: true }` 恢复上一版；保留最近 5 次修订 |
| POST | `/settings/ai/jobs/{id}/preview` | dry-render（假槽 + 可选 flags） |

## 技能

技能是可编辑产品对象（角色 + SOP + prompt + 结果视图），与 `/packs` 分开。引擎 / 指针 / 视图只能选自已注册枚举。

扩展包 `GET/PUT/PATCH /packs`：列表项分开展示 `lifecycle`（`status` 仍只投影 lifecycle+enabled）、`enabled`、`ui_coverable`（可做/不可做）、`observe`（`exec` / `visual_each_run` / `program`）。不要合成一个下拉。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/settings/ai/skills` | 列表 + `enums`（engine / pointer / view） |
| GET | `/settings/ai/skills/{id}` | 单条。空 prompt / 坏 SOP 回退 builtin |
| POST | `/settings/ai/skills` | 新建。`engine` 必须是 `script` / `qa_job` / `chat` |
| PUT | `/settings/ai/skills/{id}` | 改 prompt / SOP / view。`{ reset: true }` 恢复 builtin prompt |
| GET | `/settings/ai/roles` | 仍返回产品角色；`skills` 字段已是技能表 |
| PUT | `/settings/ai/roles/{id}/prompt` | 兼容旧入口；技能 id 会写进 `skills` 表 |

## 文档库（PDF / Markdown 全文检索）

真源见 [DOC_LIBRARY.md](../专题/文档库.md)。原始文件上传、分片、FTS 检索；**不是**下面的执行知识条。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/settings/docs` | 列表。`app_id` 必填 |
| POST | `/settings/docs/upload` | `multipart`：`file` + `app_id` + 可选 `project_id` / `title` |
| GET | `/settings/docs/search` | 全文检索。`q` + `app_id`；可选 `vector=1` 启用 query embedding |
| GET | `/settings/docs/{source_id}` | 元数据 |
| GET | `/settings/docs/{source_id}/chunks` | 分片列表 |
| DELETE | `/settings/docs/{source_id}` | 删除文档及索引 |
| POST | `/settings/docs/{source_id}/extract` | DOC_LEARN：抽取执行知识条（`review_status=pending`）。query：`app_id` / `project_id` |
| PATCH | `/settings/docs/{source_id}/sync` | 保留历史 auto_sync/sync_interval_sec 配置；当前没有同步 worker，不触发读取 |
| POST | `/settings/docs/{source_id}/sync-now` | 历史状态码 400，原因 integration_agent_native；不重拉正文 |
| POST | `/settings/docs/sync-feishu` | 410，改为 Agent 原生读取后 quality_document_save |

## 执行知识库

短条口径落 `knowledge_entries`（手填 / 跑批沉淀 / 守卫 `wiki_ref`）。Workbench「能力 → 知识库」与 Workbench 测试页「知识」共用 `/settings/knowledge*`。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/settings/knowledge` | 列表。可按 `app_id` / `account_id` / `account_ident` 过滤 |
| PUT | `/settings/knowledge` | 整表替换 `items` |
| PUT | `/settings/knowledge/{id}` | 新建或更新一条 |
| DELETE | `/settings/knowledge/{id}` | 删除 |
| POST | `/settings/knowledge/{id}/review` | `approve` / `reject` |
| GET | `/settings/knowledge/app/{app_id}` | 某应用的条目 |
| POST | `/settings/knowledge/append` | 给某应用追加一条 |

机审开关仍在 `settings.payload.knowledge_jobs`（按被测账号），**不要**写进知识表：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/settings/knowledge/jobs?account_id=&project_id=` | 读该应用登录账号的开关；不传账号返回旧缺省 + `accounts[]` |
| PUT / POST / PATCH | `/settings/knowledge/jobs` | body 必须带 `account_id` 或 `account_ident`，且能在号池里解析到 |
| POST | `/settings/knowledge/auto-review` | 机审待审。关开关时 `skipped`，否则先留人工 |
| POST | `/settings/knowledge/analyze-failure` | 失败分析入口，避免再 405 |

## 自检

```bash
pip install -e .    # 或 uv sync
```

## AppIntel（三渠道统一信息基座）

前缀 `/apps/{app_id}/intel`。设计稿见 [9月12日_AppIntel信息基座.md](../专题/AppIntel信息基座.md)。

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/search` | 统一检索。`q` + `kinds=nav,knowledge,doc`；可选 `state_id` / `project_id` |
| POST | `/context-pack` | 跑批/调试用 context 编排。body：`intent` / `state_id` / `policy`（默认 `wiki_first`）/ `budgets` |
| GET | `/route` | Nav 路径规划。`from_state` + `to_state`；返回沿途 `wiki_along_route` |
| POST | `/ask` | 检索 + LLM 问答（须带 `citations`）。body：`question` |
| GET | `/graph` | 以 `center=nav:page.x` 为中心的子图（邻接边 + 挂接知识） |
| GET | `/gaps` | 缺口扫描：无 `wiki_ref` 的 state、空文档库等 |
| GET/POST | `/proposals` | 待审队列（`nav_patch` / `knowledge_draft` / `doc_learn_batch` 等） |
| POST | `/proposals/{id}/review` | 审核提案。body：`status`（`approved` / `rejected`） |
| GET/POST | `/links` | 跨渠道关联边（补充 `wiki_ref`，不替代 guards 内权威挂接） |

脚本执行在 Scout，Nexus 不再逐步注入 `context_pack`；`context_pack_for_step` 仅保留为检索侧函数。

## 通用逻辑块（FlowBlocks）

表 `nav_flow_block_catalog`（`app_id=__global__` 为通用库）；应用覆盖写在 NavFSM **draft** 的 `meta.flow_block_overrides`。**Workbench**「能力 → FSM 逻辑块」编辑全局库与应用覆盖。

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/flow-blocks/catalog` | 通用逻辑块列表（`?channel=web` 可筛） |
| `GET` | `/flow-blocks/catalog/{block_id}` | 单块（含 `steps_json`） |
| `PUT` | `/flow-blocks/catalog/{block_id}` | 创建/更新全局块（需 packs 写权限） |
| `GET` | `/flow-blocks/apps/{app_id}/overrides` | 读应用覆盖 |
| `PUT` | `/flow-blocks/apps/{app_id}/overrides` | 写应用覆盖（落 draft） |

`GET /nav-fsm/{app_id}/screen-atlas` 与 `live-graph` 响应中的 `doc.meta.flow_blocks` 已剔除 `fb.global.*`，避免架构图展示通用块。

## NavFSM（导航图配置与校准证据）

配置真源是 `mino.db` 的 `nav_fsm` / `nav_fsm_states` / `nav_fsm_edges`；校准证据是
`{data_dir}/nav/calibration/{app_id}/{calibration_id}/` 下的文件。方案见
[NAVIGATION_ATLAS.md](../专题/导航图谱.md)。

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/nav-fsm` | 列出已配导航图的应用（摘要） |
| `GET` | `/nav-fsm/{app_id}` | 取整份配置。额外回 `runtime_ready` / `runtime_reason` —— **草稿里带 `__CALIBRATE__` 不是错误**，那是等着校准后补录的部分，编辑口照常返回 |
| `PUT` | `/nav-fsm/{app_id}` | 整份替换。校验不过回 **422**（残留 `__CALIBRATE__`、边引用了不存在的 state、`project_id` 与 `apps` 不一致） |
| `DELETE` | `/nav-fsm/{app_id}` | 删一份（可带 `?version=`） |
| `GET` | `/nav-fsm/{app_id}/captures` | v2.5：被动采集 session 列表 |
| `GET` | `/nav-fsm/{app_id}/captures/{session_id}` | 该 session 的 turn 索引 |
| `GET` | `/nav-fsm/{app_id}/captures/{session_id}/turn/{turn_id}` | 单 turn hierarchy 样本 |
| `GET` | `/nav-fsm/{app_id}/calibration-report` | 采集报告 + 待审候选数 |
| `GET` | `/nav-fsm/{app_id}/candidates` | 当前候选包 |
| `POST` | `/nav-fsm/{app_id}/candidates/compile` | 从采集合成导航页并写入 `nav_fsm`（与应用逻辑页同一份页面） |
| `POST` | `/nav-fsm/{app_id}/candidates/{id}/review` | 接受/拒绝候选 |
| `POST` | `/nav-fsm/{app_id}/candidates/apply-to-draft` | 已接受候选合并进 draft |
| `POST` | `/nav-fsm/{app_id}/feedback` | 失败点反馈 → 定点候选 |
| `GET` | `/nav-fsm/{app_id}/calibration` | 【遗留】walkthrough 批次列表 |
| `GET` | `/nav-fsm/{app_id}/calibration/{calibration_id}` | manifest + walkthrough |
| `GET` | `/nav-fsm/{app_id}/calibration/{calibration_id}/step/{index}` | 单步 hierarchy 片段（正文可能很大，按需取） |
| `GET` | `/nav-fsm/{app_id}/template` | 产待校准骨架 JSON（**不落库**，可含 `__CALIBRATE__`） |
| `GET/PUT/DELETE` | `/nav-fsm/{app_id}/draft` | 半成品草稿（落在 `data_dir`，允许占位符） |
| `POST` | `/nav-fsm/{app_id}/draft/promote` | 草稿校验通过后写进 `nav_fsm*` 表 |
| `POST` | `/nav-fsm/{app_id}/calibration` | 【遗留】手动 walkthrough 批次 |
| `POST` | `/nav-fsm/{app_id}/calibration/{id}/step` | 【遗留】记一步 |
| `POST` | `/nav-fsm/{app_id}/calibration/{id}/finish` | 【遗留】收工 |
| `GET` | `/nav-fsm/{app_id}/metrics` | §9 指标（`guard_fp`/`guard_fn` 为 null 表示没样本） |
| `GET` | `/nav-fsm/{app_id}/reviews` | 待人工标注的 guard 事件 |
| `GET` | `/project/{project_id}/apps/{app_id}/understanding/pages/{state_id}/case-refs` | 页面详情用例引用：`enters` / `operates` / `asserts`，按同页面 `page_label` 聚合多个业务状态 |
| `POST` | `/nav-fsm/{app_id}/annotate` | QA 标注 fp/fn（body：`session_id`, `target_seq`, `verdict`） |

**Playbook 开关**（`apps` automation config）：

| 键 | 说明 |
|---|---|
| `observe_hierarchy` | 每 turn 拉 hierarchy **并被动采集**（env `MINO_OBSERVE_HIERARCHY=1`） |
| `nav_calibration` | 【遗留】walkthrough 高密度模式，新流程不必开 |

CLI 等价：`mino-nexus nav start|step|finish|draft-save|draft-promote|metrics …`

**runtime 与编辑口的门禁不同**：`GET` 给的是可编辑的原样内容，跑批走的是
`nav_fsm_store.load()` —— 后者还会校验校准账号与本次租号一致（否则 hierarchy 是别的
账号采的，`resource-id` 与控件态都可能不同）。所以「Workbench 里能打开」不等于「跑批能用」，
看 `runtime_ready`。

## 用例与任务接口

- `POST /auth/register`：邮箱、密码即可；固定普通用户且邮箱未验证，不影响登录。`/auth/send-code` 的注册用途返回 410，现有 Workbench / Workbench 已核对无发码调用。
- `GET /project/{project_id}/cases?limit=50&offset=0&app_id=...&search=...&module=...&result=all|failed|never`：分页摘要，不触发程序图编译。未指定 limit 时保留旧完整响应。app_id 必须属于当前项目，结果筛选必须提供 app_id。
- `GET /project/{project_id}/case-modules`：独立模块计数。用例详情仍由 `GET /project/{project_id}/cases/{case_id}` 读取。
- `GET /case-runner/tasks?app_id=...&limit=50&offset=0&summary=true`：仅任务摘要；不取完整轨迹。默认 summary=false 保留旧客户端响应。
- `POST /case-runner/case-results`：`{app_id,case_ids}`，最多 200 个当前项目用例，返回 `items` 按用例 id 映射的最新状态、原因与时间，覆盖全部保留历史，不限最近 20 个任务。
- 助手状态只包含当前账号可见节点；`mcp_available` 单独聚合。
- `GET/PUT /assistant/profile` 只读写 `persona/enabled`。旧默认字段通过 `extra=ignore` 明确忽略；数据库旧列保留。

## 账号隔离

上述客户端门禁之外仍须校验会话归属。Scout 节点、我的助手、模型密钥三页及其关联操作对管理员采用同一 owner 边界；请求体中伪造 `user_id` 不改变服务端执行账号。其他账号及无归属资源统一返回 404，未登录返回 401。节点插件、日志、设备设置、安装记录与远程操作在访问前验证 owner；实体手机（Android / iOS）不参与账号归属，插在哪台 Scout 电脑上就在那台电脑的账号下展示和执行，任何已登录用户都能看到并使用，不需要认领或迁移；锁屏密码、应用登录态这类设备本体事实留在设备上，节点插件配置、历史任务与执行证据仍按原账号隔离。Web 虚拟槽的归属仍严格跟随节点认证账号。

| 方法 | 路径 | 账号边界 |
| --- | --- | --- |
| GET | `/settings/ai/providers` | 本人服务商配置、默认项和用途开关；Key 仅脱敏，新账号为未配置 |
| PUT / DELETE | `/settings/ai/providers/{provider_id}` | 仅保存或删除会话账号的配置 |
| POST | `/settings/ai/providers/{provider_id}/validate` | 使用本人已保存配置验证模型连接，实际模型调用也校验 owner |
| PUT | `/settings/ai/usage` | 本人模型用途开关 |
| GET | `/nodes`、`/devices`、`/capabilities`、`/runtime/*` | 必须登录，节点与设备按 owner 过滤 |
| WS | `/ws?token=<session_token>` | 必须认证；快照和推送按用户过滤，入站请求逐次、出站通知按待发批次复核 token；登出/账号删除提交后关闭对应连接 |

WS 消息是刷新提示，不替代可回读的 HTTP 数据。服务端合并同一任务的相同提示，优先保留结束事件；终态提示队列溢出时让受影响连接以 1013 重连回读。空闲连接也定期复核过期或容量淘汰。

IM 回调由已认证 Scout 连接提供节点身份，校验实际机器人实例与持有权，再按 channel + instance + tenant + sender 解析本人绑定。绑定码仅本人节点可消费，限时且一次性；回调在执行前原子去重。历史消息必须同实例、租户、实际发送者且晚于当前绑定确认；每次模型调用、工具调用、通知与回复前复核绑定代次。解绑/重新绑定后旧请求、旧正文读取及旧通知失效。详情正文由 Scout 本地按 scope 现取，不在 Nexus 缓存。

IM 工具 `device.list`、`case.run`、`app.explore` 支持 `project_id/app_id/env_surface/env_profile`。渠道别名按项目解析，多个渠道时先明确渠道，再询问该渠道兼容且可执行的本人设备。消息中明确指名项目和渠道时，本轮先查询实时候选，不复用历史设备清单；下发保留 `env_surface` 并重新校验设备准入。设备摘要将 `status=online/offline` 与 `desktop_state=ready` 分开显示，后者只表示“桌面就绪”。

Scout `REGISTER.account_isolation_version=1` 才可接入；旧客户端在安装码消费前拒绝并提示升级。`REGISTERED.owner_user_id` 确认本地插件命名空间，不能用新账号或新服务继承旧凭据。


## 执行绑定预检

`GET /project/{project_id}/cases/{case_id}/v5/execution-preview` 要求认证，查询参数为 `app_id`、`sn`，可选 `env_profile`、`env_surface`。用例必须存在已发布计划，应用必须属于同一项目，设备必须属于当前账号且与应用渠道兼容。

成功信封中的 `data` 包含 `status=ready|blocked|needs_input|not_applicable`、`binding` 和逐操作 `diagnostics`；固定返回 `scope=execution_binding_only`、`runnable_now=false`。`ready` 只表示当前快照可解析执行绑定，不表示资源已租用、页面基线或业务用例已经可运行。接口不创建 session、预约或绑定事件；真实 attempt 重新解析并原子写入 `execution/bound` 和绑定上下文，不能直接复用预检结果。未发布计划返回 409，目标配置输入错误返回 400；跨账号项目/设备沿用 404。

绑定使用验证过的节点连接代际、Scout 进程代际和能力修订，不按 Scout 版本字符串推断支持。旧节点未声明 `execution_binding_version=1` 时返回阻断诊断。严格 Web 的 `web.strict.v1` 为显式版本适配；业务原子仍按目录的 enabled、lifecycle、caller、phases 和实现合同约束，接口不会自动改业务目录。控件 `/probe` 使用独立的项目配置绑定，仍不产生用例通过结论。旧普通合同保持原行为；普通 runner 全面迁移仍待后续。

## 设备选择与节点认领

| 方法 | 路径 | 行为 |
|---|---|---|
| GET | `/case-runner/devices` | 默认 `only_online=false`、`compatible_only=false`，保留账号内离线/未就绪设备。可传 `app_id/env_surface/env_profile/playwright_headless`；逐行返回 `executable/blocking_code/blocked_reason`。`compatible_only=true` 且指定应用时只保留兼容该渠道的设备，未就绪原因仍可展示。原生 macOS/Windows/Linux 渠道要求同 OS Desktop；网站匹配 Web 槽。 |
| POST | `/case-runner/run`、`/case-runner/explore` | 服务端再次核对 owner、Scout 事实与应用兼容性，在 SQLite 原子获取资源锁后建任务。忽略客户端平台对执行路由的影响；阻塞返回 409（错误详情含 sn、blocking_code、message），他人资源返回 404。 |
| POST | `/runtime/nodes/{node_id}/claim` | 管理员将无归属历史节点认领到当前账号并关闭旧连接；普通用户 403，已有归属 409。长期凭证同步归属，下次重连仍可用。 |
| GET | `/packs/desktop-paths` | 旧客户端兼容入口：返回空 changes 和 configuration_required=false；Desktop 工具从当前 Scout 设备清单生成，不写库。 |
| POST | `/packs/desktop-paths` | 旧客户端兼容入口：返回空 configured 和 configuration_required=false；不修改目录，不要求管理员角色。 |

`GET /runtime/nodes` 的每个节点新增宿主 `host` 摘要；设备保持 `platform/os/session_key/session_generation/desktop_state/capabilities/readiness`。管理员可查看未归属节点的宿主状态以便认领；已归属节点与任务设备仍按账号隔离。离线行不丢失这些字段。

模型供应商的 `GET /settings/ai/providers` 与 `PUT /settings/ai/providers/{id}` 支持 `pc_compress_ratio`：默认 1，取值 1–10，禁止非有限数。字段仍按当前执行账号隔离存储，不新增共享密钥或配置表。旧客户端省略该字段时保留现有 PC 设置。Desktop 采集使用该比例，模型输入不再叠加 Plan 压缩；返回的捕获原始尺寸与 capture 引用仍用于坐标映射。

## 项目维护者权限

项目写接口要求 **管理员、项目创建者或 `project_members` 中的维护者**；读接口不变。非维护者返回 403，`detail = {reason_code: "project_maintainer_required", message}`。存量项目由 `projects.created_by` 隐式成为维护者，无需数据迁移。路径段填 app id 的兼容入口按所属项目判定；`/nav-fsm`、`/app-automation`、`/flow-blocks/apps`、`/apps/{app_id}/intel` 的持久写按 app 所属项目判定，app 与项目都查不到时交给原处理函数。

受保护：项目环境、应用创建/删除/环境、账号池与模板、登录态改写、分配日志恢复、删除项目；用例保存/删除、导入提交与续交、步骤与资源键编译、待补充、控件、v5 基线/编译/发布；导航图草稿/发布/编辑、应用自动化配置与脑图发布、逻辑块应用覆盖、AppIntel 审核与关联。不受保护：创建项目、导入预览/取消/重试、校验、控件探测、账号分配/挑选、资源试跑、导航路由计算与校准。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/project/{project_id}/maintainers` | 任何登录账号可读；返回 `items[{user_id,name,email,source: creator\|member,added_by,added_at}]`、`can_edit`、`can_manage` |
| POST | `/project/{project_id}/maintainers` | 仅管理员；body `{user_id}`，账号不存在 400 `user_not_found` |
| DELETE | `/project/{project_id}/maintainers/{user_id}` | 仅管理员；创建者不可移除（400 `creator_is_implicit_maintainer`） |

Workbench 入口：项目配置 → 「项目维护者」。

## MCP OAuth

远程 MCP 的主路径是 OAuth 2.1 授权码 + PKCE（S256）。客户端只配置 `POST /mcp`，不携带密钥。未授权请求返回 401，`WWW-Authenticate` 带 `resource_metadata`。发现文档：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/.well-known/oauth-protected-resource` 与 `/.well-known/oauth-protected-resource/mcp` | 资源是 `{origin}/mcp`，授权服务器是同一 origin |
| GET | `/.well-known/oauth-authorization-server` 与 `/.well-known/openid-configuration` | 授权端点、令牌端点、动态登记、`client_id_metadata_document_supported=true` |
| GET | `/oauth/authorize` | 校验客户端、回调和 PKCE 后，302 到 Workbench `/oauth/consent` |
| POST | `/oauth/register` | 动态客户端登记。公开客户端 `token_endpoint_auth_method=none` |
| POST | `/oauth/token` | `authorization_code` 与 `refresh_token`。刷新令牌每次轮换，重用旧令牌会吊销整组 |
| GET/POST | `/oauth/requests/{txn}` | 已登录用户查看、允许或拒绝。允许后浏览器跳回客户端回调 |

访问令牌前缀 `mino_oat_`，一小时有效，只能调用 `/mcp`，受众必须是本次 MCP 地址。权限等于同意的那个用户。`assistant_mcp_tokens` 里的手动令牌仍然有效。同意页在开发环境跳到 Workbench 的 60101，与 Nexus 同主机名。

刷新令牌在 SQLite 写事务中轮转。同一客户端、资源和授权家族在 60 秒内使用同一前驱，且原令牌未到期、后继未被吊销或再次轮转，返回同一对已签发的令牌；只扣减剩余访问时长，不延长有效期。窗口以外复用被替换的令牌仍吊销授权家族。后继已再次轮转时，窗口内的旧重试不返回失效后继，也不吊销当前家族。轮转凭据不以明文存库；恢复短时回执及签名会话使用数据目录内的服务密钥。

普通 MCP `initialize` 响应带 `Mcp-Session-Id`。客户端在后续请求中原样携带该头；会话标识绑定认证用户和授权家族（手动令牌则绑定该具体凭据），不能替代鉴权，最长有效 12 小时。会话无效或过期返回 404，客户端重新 initialize。写回执按会话和带类型的 JSON-RPC ID 隔离；同一工具、同一标识绑定的参数不得变化。

若同一写操作需要跨会话恢复，可在 `tools/call` 的 `params._meta["io.mino/idempotency-key"]` 传入原稳定标识（16–128 个字母、数字或 `_.:-`）。同一账号、同一工具、同一标识复用原写回执，参数变化在派发前拒绝；结果未知仍不得重放。未携带会话头且未提交稳定标识的旧客户端沿用原无状态规则，单凭相同凭据和 JSON-RPC ID 无法区分不同 Agent 的相同调用，不应共享凭据并依赖这种模式做多 Agent 写入。

对外 origin 优先取 `MINO_NEXUS_PUBLIC_URL`；默认 HTTPS 端口和旧 TLS 迁移入口均归一到无端口地址，401 challenge、OAuth resource 和 Scout 安装地址不回显迁移端口。旧端口签发的 MCP audience 保持迁移兼容，不放宽域名匹配。

MCP 普通工具正文预算为 64 KiB，case.run/task.get/task.snapshot 为 128 KiB；session.events 页预算为 48 KiB。超大正文返回 `response_too_large` 和原任务引用；写操作已成功时 `operation_ok=true`、`retryable=false`，查询原回执而不重放写操作。默认 brief guide 仅每会话调用一次，恢复使用摘要与游标增量；限制响应体积不代表客户端 429 已消失。

## MCP 安全读模型与预约

前缀 `/project/{project_id}/resources`；应用逻辑读模型在 `/project/{project_id}/apps/{app_id}/logic` 与 `/project/{project_id}/logic`。这些路由是为 MCP 新加的返回字段受控模型；账号接口只返回账号元数据和凭据配置状态，日志/环境/设备继续脱敏。不登记 Workbench 现有的账号/环境/设备/控件路由（MCP token 的 HTTP 白名单是路由级；旧路由也不能作为凭据明文通道）。读接口要求登录；写接口沿用 `project_maintainer`。详细设计与工具表见 [测试资源与应用逻辑的 MCP 暴露方案](../排查/MCP与LLM响应.md)。转给 Scout 的那一类调用另有统一入口，见下文「转给 Scout 的统一入口」。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/resources/overview` | 账号/设备/租约计数、最近资源日志、告警；不含 ident |
| GET | `/resources/accounts` | 账号列表；`app_id` 必填，另支持 `env`、`state`（`free`/`occupied`/`locked`）、`lifecycle`、`q`、`limit≤200`、`offset`；只返回账号元数据、租约与 `has_password/has_otp`，不回传密码/OTP |
| GET | `/resources/accounts/{account_id}` | 账号详情 + 租约 + 机态 + 最近日志；`app_id` 必填且账号必须在该应用范围内；只返回凭据配置状态，不回传密码/OTP，日志 `detail` 递归脱敏 |
| POST | `/resources/accounts/{account_id}/otp` | 统一取码；body `{env_profile?, env_surface?, node_id?, sn?, since_ts?, max_wait_ms?, ...}`；返回 `code/source/requires_human/hint`，固定码优先，Gmail 其次，真实短信人工兜底 |
| GET | `/resources/devices` | 设备台账；`include_sessions=true` 时带最多 5 条机态（掩码 `identity_hint`） |
| GET | `/resources/logs` | 资源分配日志；`account_ident` 掩码、`detail` 递归脱敏、`page_size≤100` |
| GET | `/resources/env` | 环境/渠道/号池结构；只返回 `configured` 与 `secret_slots` 名称，不返回密钥 |
| GET | `/assistant/agent-guide` | MCP `agent.guide`。外部 agent 的入口：detail=brief（默认）仅返回路由和硬约束，detail=full 返回完整规则；非法 detail 返回 422。不依赖仓库里的 skill 文件 |
| GET | `/assistant/workflows` | 当前账号工作流列表；project_id、limit≤100、offset；按更新时间排序并返回真实 total |
| POST | `/assistant/workflows/{workflow_id}/bootstrap` | 登记 project_id/scope，source_status=drafting；尚无来源时不允许 start 或正式执行 |
| POST | `/assistant/workflows/{workflow_id}/draft` | 来源锁定前登记 attempt_id/action/note/help_request；affected_units=[]，写入人工用例并回读后仍须 init |
| POST | `/assistant/workflows/{workflow_id}/answer` | attempt_id/answer；不可变人工答案，不改变阻塞或测试判定；纠正答案用 context 追加 |
| POST | `/assistant/workflows/{workflow_id}/context` | context_id/category/content/reference/affected_units/evidence；分类 requirement/configuration/environment/data/hardcoding/product/decision |
| POST | `/assistant/workflows/{workflow_id}/report` | final=false 阶段报告；final=true 仅在 testing_closed=true 且无未知写入时封存完整判定；缺口返回422。closeout 是可选审核附注，不覆盖执行结论 |
| GET | `/assistant/workflows/{workflow_id}` | MCP agent_workflow_get；当前登录用户的四阶段进度、预算、尝试历史与原任务引用 |
| POST | `/assistant/workflows/{workflow_id}/init` | MCP agent_workflow_init；scope、units、stage_budget（默认6）、total_budget（默认24）。另接受 `requirement_id`、`selection`（`kind=full\|smoke`、`case_ids`、`reason`）、`reuse_plan`（单对象或按环境数组）。target matrix 每组用例必须等于锁定选择；同一需求只能绑定一个来源；smoke 不得关闭全量。重复初始化不修改范围或预算，已登记复用计划不一致时拒绝，只允许 smoke→full 扩围 |
| POST | `/assistant/workflows/{workflow_id}/start` | MCP agent_workflow_start；attempt_id/unit/stage/action、evidence/blocker/writes，原子消耗调查预算，返回 allowed/reason/next |
| POST | `/assistant/workflows/{workflow_id}/finish` | MCP agent_workflow_finish；outcome/evidence/blocker/task_id/write_outcome/note，固定结果，同内容幂等 |
| POST | `/assistant/workflows/{workflow_id}/resolve` | MCP agent_workflow_resolve；只追加同一原 task_id 的核对证据，保留未知写入历史 |
| GET | `/resources/script-guide` | MCP `script.guide`。返回 `workspace`（本机工作目录根、检出目录、虚拟环境）、仓库公开地址和分支，以及 `case.*` 基础指令。不含仓库凭据 |
| POST | `/resources/accounts/reserve` | MCP 预约；body `{app_id, account_id?, env?, lifecycle?, run_id?, ttl_sec?}`；账号必须匹配应用范围；写号池 lease，账号立刻算 `occupied`；只返回账号元数据和 `has_password/has_otp` |
| POST | `/resources/accounts/{account_id}/release` | body `{run_id}`；必须与当前 lease 一致，否则 409 |
| GET | `/apps/{app_id}/logic/overview` | 页面/控件/入口/缺口覆盖度 |
| GET | `/apps/{app_id}/logic/pages` | 页面列表；`q`、`status`、`limit≤200`、`offset` |
| GET | `/apps/{app_id}/logic/pages/{state_id}` | 页面详情；`include=controls,case_refs,entry,gaps,reviews`，控件≤100、引用≤50、评审≤20 |
| GET | `/logic/controls` | 控件列表；`app_id`、`page_state_id`、`semantic_role`、`sensitive`、`q`、`limit≤200` |
| GET | `/logic/controls/{control_id}` | 控件全量 locator + 版本历史（≤20） |
| GET | `/apps/{app_id}/logic/entries` | 入口/缺口/摘要；`kind=entry\|gap\|summary`、`target`、`status`、`platform`、`limit≤200` |
| POST | `/apps/{app_id}/logic/entries/extract` | 重抽入口/缺口；body `{platform?, case_ids?, include_cases?, include_capture?}`；只回各来源计数，明细用 GET entries |
| POST | `/apps/{app_id}/logic/pages/{state_id}/review-proposals` | 提交页面评审候选；body 同 `Proposal`；只回候选摘要，批准/驳回仍在 Workbench |
| POST | `/apps/{app_id}/logic/pages/{state_id}/review-proposals` | 提交页面评审候选；body 同 `Proposal`；只回候选摘要，批准/驳回仍在 Workbench `understanding/.../reviews/{review_id}` |
| GET | `/logic/flow-blocks` | 流程块目录；只返回块定义、步骤数、用例引用，不返回步骤正文 |
| GET | `/logic/flow-blocks/{block_id}` | 流程块详情；最多 100 步，凭证键丢弃、自由文本掩码 |

注意：`/resources/accounts` 与 `/resources/env` **不是** Workbench 旧接口的别名。旧 `/project/{id}/accounts` 已使用凭据安全读模型，只返回 `has_password/has_otp`；旧 `/project/{id}/env` 仍可能包含环境密钥，禁止登记到 MCP 工具表。凭据值不得进入 MCP 读结果、模型上下文或普通日志。`logic.control.update` 复用 `PUT /project/{id}/controls/{control_id}`（新增 `platform`）；`logic.entry.extract` 走新的 `POST /project/{id}/apps/{app_id}/logic/entries/extract`，先校验 app 归属、只回计数。旧 `POST /nav-fsm/{app_id}/entries/extract` 仍服务 Workbench，但不登记 MCP。页面评审的 `decide` 也未登记 MCP，避免模型自批。

### 应用平台写入边界

`POST /project/app/create` 的 `platforms` 仍为逗号分隔字符串，成员严格限制 `mac / win / android / web`；重复值、旧别名（Mobile/pc/desktop/iOS 等）返回 422。空字符串表示未选择；不会自动解释成全平台或补出 Android。服务层更新应用 platforms 使用同一校验。历史读取暂保留原标签，数据转换必须走审阅迁移，不通过读接口隐式重写。本节仅说明应用写入口，不代表环境、导入、恢复的 N4 全量切换已完成。

## 普通与严格执行绑定预检

`GET /project/{project_id}/cases/{case_id}/execution-preview`，保留 `/v5/execution-preview` 别名。必需 `app_id`、`sn`；可选 `env_profile`、`env_surface`、`provider_id`。

只读返回 `status`、`binding`（仅 ready）、`diagnostics`、`scope=execution_binding_only`、`runnable_now=false`。不写 session、不触发旧环境懒迁移、不租号/预约、不操作设备、不调用模型。项目读权限保持现有共享规则，设备与模型配置仍限定认证账号。编译缺失/原文变化返回 needs_input；离线、隔离、策略拒绝等返回 blocked。诊断包含来源和恢复入口；可选分支有 `blocking:false`。ready 仅表示当前绑定资格，启动时重新解析，不承诺队列许可或业务通过。

Workbench 的“预检所选用例”按当前完整选择逐条调用；选择设备/环境/用例/方案/模式改变后原结果标为过期，不替用户创建任务。


### 导入平台与历史任务重跑边界

用例导入直接平台值限 mac/win/android/web；环境通道 ID、label 或 alias 仅允许精确唯一匹配并解析到通道的四值 platform。server、旧别名、歧义与未知值在预览行返回 platform_error，parse_status=invalid_platform，selected_by_default=false；不进入模型编译。提交和导入回执续交再次校验，失败以逐行 blocked + reason 返回，不跳过或默认 Android。

失败任务重跑要求当前认证 owner 与任务 owner 一致，所选 SN 在当前登记中属于当前账号且具有四值平台。无法确认的旧身份返回 409 并要求重选；不会按 SN 前缀猜平台或迁移历史任务。该检查不代替实际开跑的资源隔离、占用、节点在线和应用兼容性准入。


### 项目环境写入

`PUT /project/{project_id}/env` 的渠道在规范化之前校验：目标 platform 为 mac/win/android/web，kind 分别为 app/app/app/web；kind=server 时省略 platform 字段。无效值、kind 冲突、重复/非法 ID 返回 422，配置不写入。渠道 ID 可含字母、数字、下划线、点号、连字符，长度 1–64；不要求等于 platform，不自动改名。旧配置仍可读，保存前需先按审阅方案迁移。

部分请求未提供 profiles/channels/pipeline 时保留原值，不能因只修改默认环境清空其他环境。旧 `PUT /project/app/{app_id}/env` 只接受已登记渠道的配置块，合并到 test，拒绝未知渠道与 channels/profiles/environments 结构改写（422）；渠道平台改动使用项目环境入口。

## 持久化编译与待审闭环

以下接口均要求认证；项目原文和任务摘要沿用共享读取，新增写接口复用现有管理员/项目创建者/显式维护者权限。模型调用始终使用持久 job 的发起账号；完整单 job 产物仅其 owner 可读取，目标设备与 session 证据仍按当前账号隔离。GET 不领取、不恢复、不编译。

| 方法/项目用例路径 | 输入与结果 |
| --- | --- |
| `GET /project/{pid}/cases/{cid}/version-chain` | 当前原文、最新 job、有效 artifact、publication 与实际 revision/job 历史 |
| `GET .../compile-jobs/{job_id}` | 单个任务状态、产物、诊断、真实 provenance；仅本账号/项目/用例 |
| `POST .../v5/publish` | `{expected_revision,expected_compile_job_id,reviewed_expected_strength,retry_policy?,reversible?}`；已登记版本链必须携带审阅时 preview 的 `compile_job_id`。同一原文重编后旧 job 或缺 job 均返回 409 `compile_revision_conflict`，须刷新并重新审阅；没有版本链的历史用例保持原接口兼容 |
| `POST .../compile-jobs` | `{expected_revision,client_request_id}`；排队同版本重编，有在途任务时复用；返回 job，不等待模型 |
| `POST .../compile-jobs/{job_id}/cancel` | `{expected_revision}`；取消激活资格；不能保证远程模型调用已停止 |
| `POST .../compile-jobs/{job_id}/recover` | `{expected_revision,client_request_id}`；仅最新 failed/interrupted/cancelled 任务可显式创建关联新 job；可能再次调用模型 |
用例评审接口 `review-requirements` 已关闭。原文仍通过用例保存进入 revision 和编译任务。

原有 `POST .../v5/compile`、`.../step-keys/compile`、`.../resource-key/compile` 统一进入队列，仍返回 `{case,job,preview}`。新客户端发送上述稳定请求身份；兼容无 body 的旧入口可复用在途工作，不能把 HTTP 返回当编译已完成。保存/导入不再被模型时延阻塞；预览的解析仍是可丢弃候选，确认导入保留原文并以持久任务报告编译缺口。

执行入口（助手、Workbench 启动及 Case Runner）重新读取用例，再校验原文摘要、编译/资源目录合同及执行绑定合同。产物缺失或失效时复用 queued/running 或按原文版本与当前构建依赖生成幂等重编任务；不把旧预检结果作为执行许可。编译未就绪、能力缺口或页面入口缺口不再作为拒绝整案的理由：重编回执进入 `compilation_jobs`，未就绪的步骤/断言在执行时交给意图识别与入口调度，风险随任务记录。只有用例本身不可执行（空选择、已删除、不属于当前项目）才在创建任务前拒绝。真实语义阻塞不触发重编，failed/interrupted/cancelled 不自动重放；仅模型调用前检测到 `compile_input_or_build_changed` 的失败可按新的构建身份排队，重复请求不重复调用。列表、详情及默认 preflight 不触发编译；无关 Nexus 发布版本变化不会单独使成功产物失效。

来源/任务变化或恢复父任务不一致返回 409；无项目维护权限返回 403，不存在或非本账号的完整 job/设备/session 资源返回 404 或证据不匹配；复核理由/分类/证据不合约返回 400。queued/running/failed/interrupted/cancelled 最新版本均不能悄悄使用旧 artifact 或旧 publication 执行。发布快照保存 source_revision_id/source_revision/compile_job_id/effective_artifact，并在提交时再次比较引用。


### MCP 节点更新、写安全复核与多语言证据

- MCP `scout_list` / `scout_update` / `scout_update_status` 复用当前 owner 的节点接口。`scout_update` 必须指定固定 `operation_id` 及已发布的固定 `release_tag` 和 `build_id`，不接受 latest、任意本地包路径或 URL；离线不能宣称升级成功，须通过原操作回执核对运行 build。
- `GET /runtime/nodes/{node_id}/update-status?operation_id=…` 返回原操作的 `deadline`、`dispatched_at`、`update_hold` 与 `can_reconcile_unstarted`。普通重复提交只返回原操作，不重新安装或延长等待；状态查询不恢复操作。
- `POST /runtime/nodes/{node_id}/updates/{operation_id}/reconcile-unstarted` （同名 MCP 工具 `scout_update_reconcile_unstarted`）仅对明确报告原操作缺失、`can_reconcile_unstarted=true` 且节点声明 `fence_unstarted_v1` 并仍处于派发前同一 `baseline_process_generation` 的原操作可用；向 Scout 发送 `fence_unstarted` 在 `install.lock` 内写入 `unstarted_fenced`（`execution_started=no`）终止围栏防延迟重放，核验通过后转为 `failed` 并释放门禁。
- `POST /runtime/nodes/{node_id}/update`（MCP `scout_update`）可显式携带 `resume_expired_deadline`，值必须来自原操作已确认的 `deadline`。只有 `expired`、`dispatched_at=null`、无维护槽位且持久 `result.last_submit_observation.outcome=not_attempted` 的操作可以恢复；缺失/未知历史或明确 busy 拒绝均返回 409，不续期、不改变状态；账号、节点、operation_id 和全部原参数均保持不变，重新核对节点合同和其他维护占用。续期使用原 `wait_seconds`，不打断运行中的任务。原 deadline 是 CAS 令牌，同一恢复请求重复或迟到不再次续期；令牌已被消费时仅返回原操作当前状态。安装中、未知结果、失败、取消均不能借此恢复。该字段只控制 Nexus 本地等待窗口，不进入 Scout wire。详见 [Scout 过期更新恢复](../排查/Scout过期更新恢复.md)。
- `POST /case-runner/tasks/{task_id}/write-safety/recheck`（MCP `task_write_safety_recheck`）：仅当前 owner 的已结束任务可显式复核；其他账号任务 404、在途任务 409。只重新获取 Scout 停止证明，不重放原设备写动作。证明缺失仍 `resource_isolated=true`；成功返回逐动作 `recovered`、`mode`、`reason_code`、`baseline_required`，并明确 `business_result_unchanged=true`。跨进程必须有旧代际退役证明，新进程在线本身不是停止证明。停止证明不等于资源复位：只更新停止状态并保留隔离，不提前清空设备会话，也不释放号池。历史失败或阻断不改成通过。要解除隔离并让这台设备重新可调度，用 `POST /case-runner/tasks/{task_id}/write-safety/baseline`（MCP `task_write_safety_baseline`）：先拍当前画面；截图失败则保持隔离，也不释放账号。截图成功后同一次提交把该任务在这些设备上的写隔离标为已复核，设备会话置 unknown，并一起释放执行资源、设备租约、预约和号池账号租约（任务、动作 run_id 与用例 report_run_id）。不能先放设备再单独放号。不改变原任务结论。普通 `release()` 遇到 isolated/protected 仍保持隔离，删账本不能代替这次退出。迟到的有效停止回执只更新停止状态，不走这次退出；普通迟到写回执仅追加对账。资源领取被拒绝时，`reason` 仍是 `resource_isolated` / `resource_busy`，并额外返回账本上的 `reason_code` 与 `reason_detail`（持有任务、资源键、动作引用）。设备准入 409 在原有 `busy_task_id` / `sn` 上增加同样的 `reason`、`reason_code`、`reason_detail`。
- 文案检查点冻结 `rules.text_match=exact|intent`。作者指定固定文案仍精确检查；明确跨语言意图按原用例含义核验，保留 `observed_text`、`observed_language`、`evidence` 与逐项 `semantic_checks`。新策略通过新编译/草稿生效，不改写历史发布。缺原文、缺逐项证据、输出语言标签非法等仍拒绝，不能退化成普通布尔断言。
- 单次观察回看可证明某个语言检查点符合，不自动回写整条业务用例结果。身份、协议、交互能力、完整 check 和严格 `verified_pass` 仍各自按合同核验。


## 应用登录校验配置

`GET /app-automation/login-evidence-policy/{app_id}` 读取当前应用的非凭据配置。
`PUT /app-automation/login-evidence-policy/{app_id}` 需要应用维护权限，body 为 `policy` 与读取到的 `expected_policy`；当前值改变时返回 409，非法配置返回 422。该接口只合并 `app.env.automation.playbook.login_evidence_policy`，不返回或修改其他登录凭据、OTP 或 playbook 字段。

- `mode=ui_identity`：默认要求页面可见的账号身份与租号一致。
- `mode=submitted_account`：用于应用没有身份展示入口的业务设计。必须显式指定非空 `env_profiles` 与 `env_surfaces`，仅匹配范围启用；其他应用/环境/渠道保持默认。
- `submitted_account` 仍要求本作用域实际填写的账号与租约一致且输入结果已核验、真实提交动作成功回执，以及提交后当前截图的已登录正向证据。配置值、租约、输入完成、表单消失均不能单独证明已登录。页面 `identity` 保持 `unknown`，账号绑定来源另记 `submitted_account`；明确 mismatch 必须阻断。
- 配置从数据库应用配置读取，随新任务快照，不向业务代码写入应用 ID、包名、特定账号或该应用的身份展示规则。Workbench：应用 → 配置 → 登录校验。
- MCP 对应 `app_login_evidence_policy_get` / `app_login_evidence_policy_set`。保存需要稳定请求标识并使用正式维护权限；该接口不启动任务、不改变原判定。


### 登录专属页面与多语言意图

登录校验配置另支持 `authenticated_content_hint`（最多1200字，默认空串），用于描述应用维护者确认的登录后专属页面特征。该说明仅进入配置范围 `env_profiles` / `env_surfaces` 匹配的新任务；实际当前截图必须命中完整特征，配置存在本身不等于登录成功。它与账号来源独立，不能替代实际账号填写、提交回执或可见身份核验。Web 首次引导遮挡身份时，可显式配置 submitted_account，而不是修改代码或伪造 UI identity=match。说明通过 Workbench「登录专属页面说明」或 MCP policy 字段维护。

多语言 intent 检查要求完整含义一致：泛化欢迎/入门标题不能替代具体问题，单个示例尝试不能替代兴趣收集与多选推荐；主题接近不能当成等义。agent-vision-assert/assert-vision v9、agent-text-assert v4；inspect-session v6。实际不符保留 fail，不把不同语言本身当成失败原因。

## 旧安装更新接口已移除

原 `/sys/updates/*`、`/sys/workbench/*` 及对应 MCP 更新工具随 B5 移除。Nexus 由 wheel 或 Docker 升级，Workbench 由静态发布链路升级，不在 Nexus 服务进程内下载、停写、切换和回滚。历史 D2/D3 资料仅供旧安装迁移参考，不能用来调用新版本接口。

`/sys/server_info` 保留实例与版本信息，`deployment_managed=false` 表示没有内置维护助手；专用 probe token 仍仅允许 MCP 的 initialize/ping/tools/list。Scout 下载和安装入口保持原合同。

## 原 IM / Scout CLI 代理入口已退役

`POST /runtime/cli/query`、`/execute`、`/capabilities` 当前均返回 410，不再调用节点 Lark/Meegle 程序或旧 OpenAPI 桥接，也不接受通过保存配置恢复 provider 授权。旧 MCP YAML 已 disabled。历史请求/不确定回执保留；原生工具负责外部业务身份、字段/模板发现、写入与只读核对，Nexus 只接收快照和原回执，见本文开头。

这里的退役不移除 Gmail、用例服务 API 或 Webhook 群通知，也不表示这些保留能力已在本轮完成真实验证。

## 保留的节点配置能力与渠道程序

| MCP 工具 | 路由 | 当前边界 |
|---|---|---|
| `case_api` | `POST /runtime/case-api/read` | 当前账号节点的用例 API 只读；projects/sessions/cases，configuration.node_id 必填，受项目权限约束，分页截断明确标记 |
| `gmail_otp` | `POST /runtime/gmail/otp` | 当前账号节点 Gmail；max_wait_ms≤45000、since_ts 最近7天，只回验证码和有限诊断，不回正文/密码 |
| `plugin_status` | `GET /runtime/plugins/status?node_id=` | 保留节点插件状态；过滤退役 feishu/meego/figma，不返回密钥；未知快照不当未安装 |
| 原 `plugin_install` | `POST /runtime/plugins/install` | 当前退役 410，不再提交第三方 CLI 安装任务 |

`POST /runtime/channel-programs/install` 与节点下载中心保留 chromium/adb.keyboard/appium 的 install/update。`POST /runtime/nodes/{node_id}/tools/tasks` 请求 body 的 tool_id 同样仅允许这三项；Scout core 仅在状态清单展示，不由该入口安装。稳定 operation_id、本人节点、当前进程绑定及任务只读恢复规则保持；超时不换 ID 重装。

Mino 的入口目录不证明第三方 CLI/Skill 已装在 Agent 环境，也不要求把第三方凭据交给 Scout。

## 执行资源恢复（MCP）

Workbench 的完整恢复仍是这三条，助手和 MCP 调用同一路由。`task.write_safety_recheck` 只复核停止证明，不代替这里的证据提交。

| 工具 | 路由 | 作用 |
|---|---|---|
| `task.resource_recovery_preview` | `GET /project/{project_id}/execution-resources/runs/{run_id}/recovery` | 返回 `expected_digest` 和每项资源仍有效的观察。不释放资源 |
| `task.resource_recovery_observe` | `POST .../recovery/observe` | 隔离期间只做框架截图，写出新的观察会话。不释放资源 |
| `task.resource_recovery_commit` | `POST .../recovery` | 停止证据和每项观察证明都通过时，同一事务释放设备隔离、执行资源、设备租约和账号池租约 |

`run_id` 就是 Case Runner 的任务 id。调用者必须是项目维护者，且是该任务的 owner。证明缺失、过期、设备不符或快照已变时整单 409，隔离和租约保持原样。不重放原写动作，不把业务结果改成通过。新 yaml 的加载见 [PROMPTS.md](../开发/Prompt规范.md)：默认重启后生效；`MINO_PROMPTS_RELOAD=1` 时下一次 `tools/list` 即可看到。

## 转给 Scout 的统一入口

工具表**保留**：Nexus 自己的业务能力（`case.*` / `task.*` / `project.*` / `session.*` / `resource.*` / `logic.*` / `scout.*` / `app.*` / `repo.*` 等）仍走 `prompts/assistant/tools/*.yaml`，MCP 名字和签名不变。这一节只讲**转给 Scout 执行**的那一类调用如何收口。

| 出口 | 路由 | 作用 |
|---|---|---|
| `nexus_forward` | `POST /forward/call` | `capability_id` + `params` 原样转给持有目标的 Scout，结果原样返回 |
| `nexus_resolve` | `POST /forward/resolve` | 只寻址，不执行。分别返回节点连接状态 `online`、当前路由能否接新工作 `dispatch_ready` 及 `blocking_code`。连接在线不代表设备通道就绪；它不替代应用/渠道准入。 |

- **没有能力白名单。** `capability_id` 由调用方给，Scout 不认识就自己回 FAIL，Nexus 按 502 透出 `code=scout_rejected`，不改写业务结论。传错名字由 Scout 报，Nexus 不再预先拦一遍。
- **节点管理指令照常转发。** `node.stop` / `node.restart` / `node.update` / `node.config_import` / `node.plugin_install` / `node.plugin_remove` 既可从 Workbench 的 `/runtime/nodes/...` 调，也可经 `/forward/call` 转给 Scout —— 两处不再互相限制。
- **离线统一兜底。** 设备或节点不在线一律 409，`code` 只有三种：`device_offline`（设备没连到任何在线节点）、`node_offline`（所属节点断开或心跳超时）、`target_unresolved`（既没给 `sn` 也没给 `node_id`）。不再散落「节点离线 / 设备离线 / 节点未应答」多种措辞。
- **设备动作仍要恰好一个 executor。** 转发可以带 `executor_order` 与 `selected_impl`；不给就由 Scout 按平台自己定。协议层的 `executor_order_must_select_one` 与 `execution_binding.v1` 校验不变。
- **仍留证据。** 每次转发在 Nexus 落一条 session（`sop_id=forward-call`，写 `tool/call` + `tool/result`），可用 `GET /case-runner/sessions/{session_id}/events` 追溯。取证失败不阻断转发。
- **事件分发改为表驱动。** `resources/node_registry.py:_NODE_EVENT_HANDLERS` 一张表登记所有 S→N 事件，`protocol.py` 的 `NODE_EVENT_CAPS` / `NODE_COMMAND_CAPS` / `FRAMEWORK_CAPS` 三个常量已删除。处理不了的事件回 FAIL（`unknown_event:<name>`），不再「回了 PASS 然后丢掉」。

## 对话渠道

对话入站与收件箱工具已移除；相关 HTTP / MCP 入口不再提供。Webhook 群通知（`plugin.bot.send`）保留；飞书/Meegle CLI 工作项代理已另行退役，外部原生调用不属于 Scout 对话入站。


## Scout 本地执行记录

支持 `record_api_version=1` 的 Scout 接收 `script.submit` 后立即返回已接单。`/case-runner/run` 和任务接口返回 `report_url`；Python 使用 `MINO_WORKBENCH_PUBLIC_URL`（未设时为本实例地址）。路径固定为 `/testing/projects/{project_id}/apps/{app_id}/tasks/{task_id}`。接单不代表用例通过。

任务定义、归属、资源占用及最后确认的用例摘要保存在 Nexus。完整事件、界面节点、原图、原文快照、断言及文件哈希保存在实际执行的 Scout。WorkBench 和 Agent 仍只访问 Nexus，由 Nexus 按持久索引中的原节点、原账号代理；设备后来换节点不会改变历史记录来源。

| 接口 | 数据来源及行为 |
| --- | --- |
| `GET /case-runner/tasks`、`GET /case-runner/tasks/{task_id}` | Nexus 摘要；每条用例带 `record_source=scout`、`record_node_id`、`session_id`、`attempt_id`、`detail_availability`、`status_sync_at` |
| `GET /case-runner/sessions/{session_id}/record` | 原 Scout 的执行摘要 |
| `GET /case-runner/sessions/{session_id}/events?from_seq=0&limit=100` | 原 Scout 的事件分页；游标为 exclusive，支持 `after_seq`；返回 `items/next_seq/high_watermark/has_more/sealed` |
| `GET /case-runner/sessions/{session_id}/artifacts/{artifact_id}` | 原 Scout 的图片或节点文件；需认证，返回真实 MIME，Workbench 通过认证请求获得 Blob |
| `POST /case-runner/tasks/{task_id}/cancel` | 先持久化取消意图；确认 worker 停止后才收口。`resource_isolated=true` 时继续保留资源隔离 |

`session_events`、`session_screenshot`、`session_record`、`session_artifact` MCP 使用同一权限和记录服务。大型界面节点通过 artifact 引用及有界分段读取，避免超过 MCP 响应限制。读取历史截图不重新拍当前设备。节点离线为 `evidence_temporarily_unavailable`，不是空事件；记录缺失和过期也明确返回，原执行结果保持不变。旧会话仍使用原 Nexus 会话后端。

## 项目成员

`GET /project/{project_id}/members` 返回 `{members:[{user_id,email,role,added_at}],can_manage}`。
`POST` 同一路径接收 `{email}`，仅支持已注册邮箱；`DELETE /project/{project_id}/members/{user_id}` 移除成员。只有所有者可管理成员，不能移除所有者。
成员可查看和编辑项目需求、应用、仓库、环境及账号资源，通过 MCP 操作，并使用本人 Scout 执行共享脚本。节点绑定、执行任务身份仍属于发起账号；项目成员不因此获得其他人的节点管理权。任务及证据按当前项目成员关系可见，移除后不再允许读取或新建执行，已经开始的任务保留原执行身份。


## Web 任务资源核验

原接单回执核验超时的人工收口，与历史 Web 资源核验分开：
- `GET /case-runner/tasks/{task_id}/receipt-closures/{session_id}` 返回原节点、尝试、设备和账号代次、需对账的写入范围和复核状态。任务所有者可查看；提交后管理员可凭同一路径查看。只返回账号 ID/槽位，不返回凭据。
- 同路径 `POST` 只允许所有者提交 `{attempt_id,evidence:{stop_ref,stop_finding,write_ref,write_finding,write_outcome}}`。两类引用和核验结论都必填；`write_outcome` 只允许 `no_write`、`committed`、`not_committed`、`mixed_resolved`。提交不会释放。
- 同路径加 `/approve` 的 `POST` 仅允许另一名管理员提交 `{review_id,stopped:true,writes_resolved:true}`。证据、原执行或资源范围改变时拒绝旧审批；同一有效审批重复提交返回已提交决定，不再次改动资源。资源释放和原尝试收口原子提交，不重发、不改成通过。

`POST /case-runner/tasks/{task_id}/resources/reconcile` 仅任务 owner 可调用，返回最新任务 JSON。必须已结束且为 Web 任务；每个已接受 attempt 的原 Scout 封存记录、当前停止及浏览器关闭证明通过后，按当前摘要版本和租约代次原子释放并保存 resource_resolution。结果未知、原节点离线、版本或代次变化返回明确失败，资源不变；实体设备返回 resource_baseline_required。重复恢复幂等，历史业务结果不改成通过。MCP `task_resource_reconcile({task_id})` 与此接口共用逻辑。

## 账号数据记录

Nexus 提供 `GET /project/{project_id}/resources/accounts/{account_id}/data`（app_id/kind/limit/offset 过滤，默认 50、上限 200），返回 `{items, total, requests, requests_total, advisory:true}`。申请需求使用独立的 request_limit/request_offset 分页（默认 20、上限 200），按 app_id 过滤，不受资产 kind 筛选影响。两个列表按 updated_at 倒序及稳定主键排序。空列表只说明未记录，不阻塞选号。Workbench 账号管理按当前应用过滤，提供台账查看、新增、生效应用多选编辑、删除及申请需求历史，来源任务链接使用已记录的 app_id/run_id。

`PUT .../data` 接收 data_id（账号内稳定标识）、kind、object_ref，及可选 app_id、title、attributes、source_task_id。整条 upsert，未传可选字段使用空值；返回 `{item}`。attributes 最多 8192 UTF-8 字节。`DELETE .../data/{data_id}` 返回 `{deleted}`，仅删除记忆。项目访问、账号归属和 app_id 的项目归属由服务端校验；账号持有租约不阻止更新记忆。密码、OTP、令牌及签名下载凭据不得作为对象数据写入。

MCP 对应 `resource_account_data_list/save/delete`。业务标签仅在脚本选号路径中作为偏好，身份/环境/项目和租约仍约束分配。申请 `data_need` 是数据描述，实际缺口由 Agent 选择准备路径。


运行时数据：POST `/case-runner/run` 新增 `case_inputs`（按用例 ID/脚本路径传业务字典）及 `source_context`（parent_task_id、purpose=prepare/resume、data_need）。GET 任务返回 source_context、每例 data_outputs/data_missing。POST `/project/{project_id}/resources/accounts/select` 要求 `app_id`，并接受 env/data_requirements；返回该应用范围内按独立资产记忆排序的空闲账号，不含凭据值，无记忆匹配不会排除候选，也不预约账号。


## 任务统计与报告

任务列表和详情的 `cases[]` 同时给出原始 `status`、按完整用例和任务上下文推导的 `result_status`（`passed/failed/blocked/declined/cancelled/skipped/unverified/pending`）及该用例的 `resource_isolated` 布尔值。正式用例仅凭 `status=pass`、没有相应断言证据时为 `unverified`；调试和准备任务的 `passed` 仍不计入正式通过。用例隔离与任务级隔离各自独立，不从任务级标记反推用例。以上字段不改变 `task_snapshot` 分页契约。

任务列表/详情含 `statistics`（version=1、unit=case_execution）：execution_units、formal、authoring、preparation、unclassified，expectations、assertions、auxiliary_assertions，result_status、source、timing。顶层 passed/failed/blocked/declined/skipped/cancelled/unverified 与正式分组一致；total/completed 与全部执行分组一致，completed 仅代表已结束。无正式判定 pass_rate=null。列表用例摘要保留用途、test_report、封存和时间字段。应用 tasks/summary 的 items 使用同一投影。完整字段含义见 [执行统计与报告口径](../专题/执行统计与报告口径.md)。


### 本机调试会话

`POST /case-runner/debug` 接收 app_id、sn、node_id、app_key、workspace、client_request_id，可选 project_id/env_profile/env_surface；返回任务和 session_id。工作区是本机已有编写目录，不接收仓库版本。

`POST /case-runner/debug/{session_id}/{execute|status|cancel|reset|close|checkpoint}` 与 MCP debug_case 系列共用鉴权、资源和记录。execute 接收 code/script_path（二选一）、请求 ID，可选 workspace_hash/timeout_sec。cancel/reset 要求请求 ID，status 可查询原请求，close 持久记录结束意图。完整证据沿用 sessions 读取接口；调试完成不代表正式通过，结束请求成功不代表资源已释放。

检查点与 `case_run.debug_origin` 的字段、阶段统计及版本核验见 [协议](协议.md#检查点阶段进度与正式版本关联)。


## 需求测试工作流交付

`get` 增加 source_status、delivery_status、draft_actions、contexts、decisions、help_requests[].answer、task_contexts、reports。
每次 finish 自动保存报告；testing_closed=true 时才自动保存完整判定报告。未完成、失败或取消只能 report(final=false) 阶段交接；Agent completed 要求真实完整判定和最终报告。报告写入与阶段结果同一事务，失败不会标记交付成功。
新报告 template_version=3（旧快照不重写），固定 scope/source/source_read_id/expected_units/coverage/units/attempts/help_requests/contexts/decisions/task_contexts/unresolved_writes/draft_actions 快照；报告正文固定六节：结论摘要、测试基线、覆盖与结果、问题与证据、人工确认与上下文、剩余工作。正式判定仍以 Scout 封存证据为准；空范围绝不 all_verified。
调试终态 status 只读，不进入活跃会话控制门禁；节点在线时读取历史检查点与请求，节点离线显示已保存摘要和 detail_availability=unavailable。checkpoint_get 为只读历史查询，仍校验原节点账户；execute/reset/checkpoint 不放开终态门禁。


### 校验点与可恢复依赖

成功 source_read_id 生成不可变 obligation_index，coverage.obligations 按原文校验点 × 目标展示 pass/fail/unknown/not_run 和 pending；next_actions 附 pending_obligations、dependency_records。等待依赖不占据 next_units 首批，独立范围优先继续。报告 structured_conclusion/closeout 由真实登记回执生成，提交的 closeout 只保存为 review_note；历史报告快照不重写。

init 的 target_matrix 每行包括 case_ids/app_id/platform/environment/surface/build，可选完整 inputs_hash 区分语言/输入变体。派单、pending 和实际回执均核对输入哈希，同设备同用例多实例按目标/契约/session/attempt 匹配，不能取第一个结果抵消其他实例。

POST `/assistant/workflows/{workflow_id}/dependency`（MCP agent_workflow_dependency）接收 dependency 对象：dependency_id、request_id、expected_revision、unit、kind（preparation/async/external/historical）、status（waiting/ready/resuming/cleanup/resolved/failed/unknown），可附 target_id/account_ref/inputs_hash/original_job_id/original_task_id/resume_task_id/resume_after/note/evidence。首次 waiting/revision=0，后续 CAS；重复 request_id 同内容幂等。原 job/账号/目标不可变，原 task 必须是同工作流同范围准入；resolved 必须提供创建后恢复的真实 Scout receipt_id。ready 或 resolved 不产生业务 PASS；未知写入隔离仍由原执行账本核对。

Scout execution_evidence 的 obligation_results 保留完整原文原子索引及有界预期/实际、观察ID和断言ID；展示报告超过50行截断也不丢失判定。Nexus核对数量、来源、状态、观察和摘要一致性；旧截断报告无完整索引不计完整判定，旧未截断合法回执保留兼容并注明 legacy_clause_evidence。

现有质量记忆/context MCP 接口继续复用原权限和审核规则。agent_guide.knowledge_capabilities 返回实际服务端 MCP 目录的可用/缺失工具及 schema_hashes；它不证明客户端/本地技能已刷新，也不等于候选记忆已入库或审批生效。

## Agent 任务运行看板

Agent任务与测试工作流、Scout执行任务分开。真源是 agent_tasks / agent_task_events 两张 SQL 表；事件按 owner_user_id/task_id/seq 排序，event_id 同内容幂等，冲突不可覆盖。schema 15 只追加这两张表，不清空已有数据。

| 方法 | 路径 | 契约 |
|---|---|---|
| GET | `/assistant/agent-tasks` | 当前账号列表；project_id 可选、limit≤100、offset、view=tasks/calls/all（默认业务 tasks 排除 tool_call）；活跃业务优先；返回真实 total；无项目表示本人全部，不混入他人 |
| GET | `/assistant/agent-tasks/{task_id}` | lifecycle_status/runtime_status/task_outcome 与兼容 reported_status/status；当前动作、真实心跳、调用回执、问题与关联；active 状态按宽限派生 unknown（running 600 秒、waiting_tool 90 秒），旧调用不豁免超时；保留 last_heartbeat_at/liveness/heartbeat_state/heartbeat_grace_sec |
| GET | `/assistant/agent-tasks/{task_id}/events` | limit≤200；缺省最近事件倒序；before_seq 读取更早，after_seq 读取之后事件升序；两游标不能同时使用 |
| POST | `/assistant/agent-tasks/{task_id}/start` | title/project_id/scope/environment；外部Agent任务登记，重复 ID 的显式范围/环境必须匹配；终态任务只能重读，不得修改意图或计划。可选 readiness 在提交登记、释放写锁后读取；项目必须真实可见 |
| POST | `/assistant/agent-tasks/{task_id}/event` | event_id/summary/status/evidence/phase/next_action/scope/environment/startup_delivered/expected_revision；当前动作、等待、暂停、结束等显式客户端事件；处于 `paused` 时，普通 `status=running` 进度即使携带当前版本也只记入历史；暂停后仍允许原看板 scope 关联的 run/debug 的取消停止与只读核对，不允许附带 review_unknown 释放隔离；普通调用满 64 个时，原目标的停止另有 2 个准入名额；活跃工具未核对不能宣称结束 |
| POST | `/assistant/agent-tasks/{task_id}/resume` | event_id/expected_revision（必填）/summary；显式恢复处于 `paused` 的外部 Agent 任务，版本不匹配返回 409 `agent_task_revision_conflict` |
| POST | `/assistant/agent-tasks/{task_id}/heartbeat` | 实际仍执行时续报；不代表有业务进展或Scout动作停止 |
| POST | `/assistant/agent-tasks/{task_id}/question` | event_id/question_id/question/missing/evidence，另有业务分类、影响范围及 blocks_task；仅全任务阻塞时 waiting_user，独立用例可继续 |
| POST | `/assistant/agent-tasks/{task_id}/answer` | event_id/question_id/answer；答案不可覆盖；已回答未读取派生waiting_agent，不伪造外部客户端恢复 |
| POST | `/assistant/agent-tasks/{task_id}/acknowledge` | event_id/question_id，可选 question_revision；answered→acknowledged，读取不解除业务准入门禁 |
| GET | `/assistant/agent-tasks/{task_id}/inbox` | after_seq≥0；增量事件游标、待处理答案与 scope workflow_answers；不续心跳或唤醒客户端 |
| POST | `/assistant/agent-tasks/{task_id}/verify_answer` | event_id/question_id/accepted/summary/evidence，可选 question_revision；已 acknowledge 后核验，接受 resolved，拒绝重新 open |
| GET | `/assistant/agent-tasks/requirements/progress` | project_id 必填；需求→应用/端/环境节点→本人多个 Agent 与执行任务；只用显式 target 或正式任务原 requirement_id，不从标题推断；无任务端显示阶段未上报 |
| POST | `/assistant/agent-tasks/{task_id}/target` | requirement_id/app_id/platform/environment；本人业务任务与需求应用须同项目，端须已配置；重复相同绑定幂等，重新绑定移动而不复制任务；不改变执行状态 |
| POST | `/assistant/agent-tasks/{task_id}/link` | kind=workflow/execution/debug 与 reference；核对原对象归属和项目；debug保存原task_id以便进入证据 |

### 业务问题、答案与增量收件箱

question body 必需 event_id/question_id/question；业务补充字段为 category（requirement/expectation/ui/resource/environment/configuration/data/other，默认other）、missing/evidence、workflow_id/affected_units（≤1000、唯一锁内ID）、needed_answer、independent_actions、conditions、blocks_task。有影响范围或 workflow_id 时必须是同 owner/project 且通过 relation=scope 关联的真实工作流。blocks_task 默认在没有 affected_units 时为true，否则false；问题登记支持独立例继续，tool_end按blocks_task及未resolved状态判断全任务等待，保留paused；nonblocking及答案状态已由96纯契约 + 66 HTTP业务问题回归覆盖。

指纹由 category/workflow/排序影响范围/规范化 question与missing/conditions 派生。同指纹换 question_id 返回 deduplicated_question_id，不新建问题；同 question_id 的不同内容拒绝。missing 仅是 session_id/request_id/workflow_id 等内部参数时返回 agent_internal_parameter_requires_repair_not_user_question，属于 Agent 修复而不是业务提问。

状态为 open→answered→acknowledged→resolved，question_revision 初始1且每次答案状态迁移递增。answer 保存非空答案，不覆盖不同答案；acknowledge 只可从 answered 读取确认；verify_answer 必须已 acknowledged，accepted 必须为bool、summary和evidence非空。接受只释放对应 business_gap；拒绝重开 open、清空当前answer、在 answer_history 保留本次答案及核验。可带当前 question_revision 拒绝陈旧更新；同 event_id/内容重放返回原结果，不重复迁移。未解决缺口同步 agent_workflows.state.business_gaps，affected_units 为空且 blocks_task=true 时绑定工作流全集；答案不改变原文/判定，也不解除 unknown 隔离。

`GET .../inbox?after_seq=0` 返回 task_id/after_seq/next_seq/has_more/answers/workflow_answers/events/instruction；每次按 seq 升序先取最多100条原事件，再筛选 question/answer/acknowledge/answer_verified。因此 events 为空也可能 has_more=true，应使用 next_seq 续读，不能把筛选空页当终点。answers 是当前待读取答案预览（最多20），workflow_answers 为 scope 工作流已有答案；它们不是客户端已读取或核验的证明。GET 不续心跳、不写状态；answer_inbox.auto_wakeup=false，工具回包摘要不代表客户端自动恢复。

在途新增business_gap参与coverage/testing_closed及final交付门禁；未解决业务缺口返回workflow_business_answer_verification_required，原生未知写返回native_write_original_reconciliation_required。封存报告保留standards/business_gaps/native_writes/delivery_blockers及未解决投影，旧final或已齐回执不能掩盖新缺口；业务问题及final封存回归已通过。当前验证记录见 [开发实现记录](../../../mino/docs/development/native-quality-case-first-2026-12-04.md)。AgentTask HTTP 的业务校验错误当前通常为409（not found为404、PermissionError为403，请求模型校验为422），不套用quality扩展错误映射。

Nexus内置Agent由 handle_utterance / continue_request / run_tool 的真实执行入口采集，模型等待也记录起止和耗时。执行期间服务端每20秒续报心跳；离开执行作用域停止心跳。内置Agent状态不能经上述客户端事件API伪造，用户回答仍走原 `/assistant/requests/{request_id}/respond`，校验原revision并在同一Agent任务续接。

外部MCP：先 agent_task_start；后续工具 inputSchema 提供 agent_task_id，可关联真实调用。该字段在MCP入口提取，不传入原业务API。测试及工作流入口未传业务 agent_task_id 时返回 agent_task_binding_required，未声明发送时返回 agent_task_startup_required；只读非门禁调用未传时生成 source=tool_call 的诊断记录，不归并令牌下的不同聊天，不声明客户端其他活动。MCP内容JSON返回 agent_task_id；转发入口同样记录。get/list/heartbeat等 Agent管理工具本身不产生伪业务活动。

记录不保存完整参数、模型私密思维链或Scout图片。工具回执保存起止、耗时、状态码、reason_code、已核实对象引用；调用返回成功不代表测试通过。外部客户端本地分析、写文件和其他工具必须显式上报；工作流观测只能标识阶段已开始，不能证明本地操作或阶段完成。服务端不能擅自唤醒外部Agent。

任务生命周期 `lifecycle_status=not_started|running|paused|ended` 独立于执行动态 `runtime_status`；start 即进入 running。工具等待、等待回答及会话失联不自动暂停或结束。只有显式 paused 事件暂停，只有带当前版本的 /resume（MCP: agent_task_resume）恢复；省略 status 的进度事件、问题及工具回调不恢复已暂停任务。终态 `task_outcome=completed|failed|cancelled` 单独保留结果，已结束不等于测试通过。旧记录按原始 status/started_at 兼容投影，不需迁移；status/reported_status 仍供原消费者使用。列表（含 summary）与需求节点中的 Agent 条目同样返回三个字段，Scout 执行任务仍使用自身执行/结果状态。

`in_flight_tools` 只包含心跳未过期且调用起始时间有效的未返回调用；其余保留在 `active_calls` 并以 `unconfirmed_tools` 标识。心跳过期的外部任务为 running + waiting_agent（待接管），`resume_required=true`，不自动唤醒、清除回执、重放请求、取消执行或释放资源。

活动计划只包含本任务显式登记的阶段，不补齐通用流水线。省略 `activity_status` 的有效 phase 事件在前置依赖均已显式 completed 时记录该阶段 running；不推断前置完成。旧 phase 上报、活跃 workflow attempt、draft action 或正式 Scout 执行可以只读投影当前阶段 running，并返回 `status_source`（phase_report/workflow_attempt/workflow_draft/scout_execution）；权威活动账本返回 activity_event。观测投影不修改依赖或完成门禁，未开始的 execute_only 默认阶段不投影成已开始。`activity_status=completed|failed` 仍必须显式上报且符合活动迁移。

外部 Agent 关联工作流时，failed/cancelled 终态先要求阶段报告，completed 要求封存最终报告。`completed` 另要求每个关联工作流 `coverage.testing_closed=true`、无未知写入且交付不是 `delivered_with_gaps`；待执行、待修脚本和可建立前置不能标完成。`delivered_with_findings` 可完成整项处理但不表示全通过，`all_verified` 仍单独核对。`failed` / `cancelled` 可保留有缺口的阶段报告，不能封存为完整判定。门禁仅约束服务端状态，不证明外部聊天已显示报告，也不能拦截客户端自行输出的收尾文字。


Agent 任务 start/get/list 返回 board_url（账号配置或 MINO_WORKBENCH_PUBLIC_URL，支持 HTTPS 域名）与 startup_message；固定入口 /testing/agents?agentTask=… 不依赖项目选择，仍校验账号归属。客户端必须在业务动作前展示启动消息；空地址明确未配置。case_receipts 模板2包含完整身份/环境/预期/实际/证据/下一步，未知字段不推断，错误摘要不能充当证据引用。保存报告与返回消息不证明外部客户端已展示。


start 后客户端立即可见发送 startup_message，再 event(startup_delivered=true,summary 含精确 board_url) 声明发送。该字段只能为 true，地址为空或 summary 缺 URL 拒绝；不证明用户已读。debug_case_execute/case_run 还必须关联已锁定的来源工作流，未关联或 drafting 返回 case_source_not_locked。不按账号最新任务、token、标题猜测绑定；显式 ID 无效时拒绝。每次绑定调用回传原 task_id/board_url/startup_message/requires_visible_startup，便于压缩后续接。

presentation 只读取同账号显式关联的工作流和执行记录，提供 scope/environment/phase_label/action/next_action/workflows/execution。完整范围覆盖与最近执行结果分开。工具调用仅变更活跃调用与真实心跳，不覆盖业务动作；问题未回答或答案未读取时保留等待状态。客户端本地未上报的动作始终未知。

需求看板只读展示真实阶段，多个任务阶段并存时逐项展示，不把最高阶段冒充整端完成。Agent 主徽标只展示任务生命周期；等待工具/回答、待续接/接管放在执行动态与诊断，结束结果单独展示。已回答未读取给出原任务续接消息，失联给出接管消息；服务端不自动唤醒外部客户端。独立调用诊断 API 保留，Workbench 不再提供独立入口；应用逻辑路由保留但主导航隐藏。

Nexus 新任务创建时间携带 UTC 偏移。旧生产镜像（python:slim 默认 UTC）无偏移的 Nexus 顶层任务时间按 UTC 只读投影；开发环境需显式 MINO_NEXUS_LEGACY_TIMEZONE，否则不猜时区。不解释 Scout 原始记录的无时区值。Workbench 已知偏移的时间统一展示 Asia/Shanghai。

## 外部测试资产

元数据、本机配额和共享准备接口详见 [测试资产](../专题/测试资产.md)。文件正文只在发布它的 Scout 本机库，不经过 Nexus。


## 版本化测试资产

前缀 `/project/{project_id}/quality`。全部接口要求 Bearer 和项目 owner/member；写入使用现有 project_maintainer（成员可写）约束，不使用请求体身份授权。跨项目/非成员返回 404，未登录 401；校验错误 400，修订/请求冲突通常 409。返回现有 `{data: ...}` 信封，original 与 export 返回认证二进制。

| 方法 / 后缀 | 内容 |
|---|---|
| GET/POST `features`；PUT `features/{id}` | 长期功能；修改 expected_revision |
| GET `requirements/{id}/history` | 不可变需求修订 |
| GET/POST `documents` | 修订列表/保存正文和二维 table；更新 document_id+expected_revision；可选 request_id |
| POST `documents/upload` | multipart file/title/completeness/source_url/request_id；Markdown/PDF，32 MiB；保留原字节 |
| POST `documents/import` | source_id/completeness/可选 request_id；将自己的现有文档库原文件引入项目版本资产 |
| GET `documents/{revision_id}` | section=content/table，offset/limit；返回 total/next_offset/complete；正文最多 20000 字符，table 每页最多 100 行 |
| GET `documents/{revision_id}/original` | 权限、原文件 hash 校验后下载 |
| GET/POST `requirements/{id}/documents` | 绑定 revision_id/role/app_ids/relation；更新 expected_revision_id；一致的重复绑定返回原结果 |
| POST `requirements/{id}/documents/{link_id}/unlink` | expected_revision_id；解除当前绑定，不删除文档/旧基线 |
| GET/POST `memories`；PUT `memories/{id}` | 候选/新修订；request_id、kind、title/content、来源、范围；修改 expected_revision |
| POST `memories/{id}/decision` | request_id/expected_revision/action/reason；action=approve/reject/retire，追加记录 |
| GET `memories/{id}/history` | 知识内容和审核历史 |
| POST `requirements/{id}/baselines` | request_id/name/expected_requirement_revision/script_commit/targets；可选 parent_id/case_ids/excluded_case_ids/case_rule_links/sheet/notes |
| GET `baselines`；GET `baselines/{id}` | 列表、固定 manifest 和分页用例 |
| GET `baselines/{id}/sheet-plan` | 历史 Sheet 写入计划，external_write_performed=false |
| POST `baselines/export` | baseline_ids（最多 50），XLSX 版本索引+每版本独立 Sheet |
| GET `cases/{id}/history` | 用例修订、删除/停用记录，limit/offset |
| GET `source-snapshots/{read_id}` | 成功来源读取的不可变 rows，分页及 hash |
| POST `requirements/{id}/context` | request_id、mode=design/convert_existing、目标 app/platform/environment/surface/build、可选 baseline_id/query/memory_limit |
| GET `contexts/{id}` | manifest；可选 section=rules/documents/cases/memories/issues 与 limit/offset；返回 section total/complete |
| POST `impact` | before_id/after_id，可选 code_changes（repository/base_commit/head_commit/paths）；固定版本差异与回归建议 |
| POST/GET `evaluations` | 人工对照标注、模型/配置与 knowledge_cutoff；指标不是执行判定 |

列表返回 items/total/limit/offset，不得把第一页当全量。特定项目的 requirement/doc/feature ID 均执行归属校验。request_id 固定同一提交内容，不同内容复用 ID 会拒绝。文档 completeness=complete/partial/unknown/not_read/failed；非 complete 或 conflicts 资料不允许发布业务基线。

memory.source_refs 支持 document、decision、code、case、execution。execution verification 元数据只允许 index_reference_only 且由服务端重新计算。文档锚点 cell:A2 可验证二维表范围，paragraph:2 按保存正文行；决定时间须带时区。业务规则不能单凭执行观察批准。

`POST /case-runner/run` 可选 quality_baseline_id/quality_context_id，不传不改变旧契约。传入时核对基线 target、脚本完整 SHA 和当前用例内容 hash，任务/每例索引保留绑定。实际被测 build 尚未核验，build_verification=not_verified；此绑定不替代工作流全集准入和 Scout 断言。

完整语义与边界见 [版本化测试知识](../专题/版本化测试知识.md)。MCP 真源为 `mino_nexus/prompts/assistant/tools/quality.*.yaml`，字段 schema 与 HTTP Pydantic 请求保持一致。

### 工作流完整性接口

- `init`：HTTP/MCP 均必须提交非空、覆盖原文全集的 target_matrix。同一用例同目标不能混合宽泛输入和精确输入哈希。旧工作流只读兼容；开跑前显式 init 升级，禁止猜首设备目标。
- `POST /assistant/workflows/{workflow_id}/start`：body 必含 `attempt_id,unit,stage,action`；`repair_script` 为可选严格布尔值（省略/false 保持旧门禁）。只有 `stage=authoring` 才允许 true，且 `evidence` 必须是非空实际仓库/文件检查引用。coverage 已 implemented / authoring 已 complete 但文件确实缺失或需修复时，原关联任务须审计 reconfigure 为 full+authoring，并取得绑定同 workflow/source_read_id 的 `authoring_recovery` 许可；不会解锁 analysis。保持原源、完整锁定 ID、目录身份、在途/未知写及预算；修复不能伪造 impact 或扩大范围。旧回执/报告保留为历史，修复后必须新的正式准入及证据；封存 SHA 变更走既有 `execution.action=revise_script`。见 [绑定恢复](../专题/MCP渐进式上下文.md#锁定工作流的绑定恢复)。
- `POST /assistant/workflows/{id}/plan`：`unit,verification_plan`，精确覆盖该用例原文 atom；准入后不可改。
- `POST /assistant/workflows/{id}/schedule`：`wake={wake_id,dependency_id,due_at,run}`，固定原任务恢复请求。定时器只派发已声明脚本，不决策 UI，不自动恢复 Agent 对话。
- `GET /assistant/workflows/{id}?section=...&cursor=...&limit=20&report_id=...`：默认有界预览，`pages` 给完整 totals；sections 包含 units/atoms/receipts/remaining/plans/dependencies/wakes/reports 等。游标绑定当前 owner、revision/content_hash；失效明确拒绝，重新第一页读取。
- `section=export`：每页一个 JSON 字符串分片，按 next_cursor 顺序拼接；先验 content_hash 一致再 JSON.parse。report_id 指向 SQL 不可变快照，历史阶段报告保留。单项大于页上限明确提示读 export，不截断后谎报 complete。
- `section=execution|work_package`：只读 live projection，保留旧 `next_action.action=blocked/reason_code`，绑定缺口附 `recovery/required_action`；script_binding_missing 先检查原仓库再区分补绑定/编写锁定手工用例。work_package 保留 revision/source_read_id、原文、仓库配置及恢复指导；execution_state 是在途/未知写有界引用，不结算或清除执行。execute_only 编写前须审计改原任务模式，源缺口须先核对身份，不自动 CSV→Feishu 迁移；详见 [MCP渐进式上下文](../专题/MCP渐进式上下文.md#锁定工作流的绑定恢复)。
- 上述 live sections 复测查询必须同时提供 `rerun_case_ids`（HTTP 重复查询参数、MCP 数组，1–1000 个、与锁定 source ID 上限一致，唯一且按 case_order 排序）及非空稳定 `rerun_request_id`。指定已 settled 分项返回固定完整 manifest 的 `run/client_request_id`，不派单；跨锁/乱序/缺授权或 report_id/cursor 查询拒绝。未授权分项行不隐式补入；在途/未知写/预算守卫不变。同复测 ID 查询核对原 RunAdmission：已结束但判定/证据不完整仍 review_formal，完整当前回执转 writeback，未知/未确认回写转 reconcile_writeback（原 writeback_id，只读），所有对应持久回执 confirmed 后转 report；非表格源完整判定直接 report。已被新 run 取代或其他锁定目标未闭合时提供去掉复测参数的正常 review 查询，不重复派单。pending 按请求全部 actionable ID 与未确认回写的并集在预览截断前计算；旧 closed 不将其归零。输出 items/writeback_candidates 仍受 limit 限制，优先未完成项以避免大范围复测卡在已确认前页。旧回执/报告不删除；无封存计划的 legacy 明确要求读取原任务真实配方，不编造 manifest。
- 关键记忆读取回执按账号和上下文 hash 保存，仅冻结并实际断言使用才可形成有效验证；GET context 的元信息不算读取正文。

Quality context 正文页按字节限额缩小返回条数，`limit` 为实际条数，续页使用 `next_offset`，不按原请求步长跳页。只对返回的规则／记忆记录执行账号读取回执。

## 分项测试计划与恢复

`POST /assistant/workflows/{workflow_id}/init` 可传 `testing_plan`：version=1、review_ref、ordering(strict/priority)、scopes、parts。scopes逐目标覆盖成功原文全集，case状态applicable/blocked/not_applicable/excluded/unknown；parts为case_suite/data_sweep、优先级/依赖、固定script_commit/dataset_ref/rows与预算。`target_matrix.case_ids`严格等于该目标适用/阻塞清单与selection的交集；源expected_units不缩小。已有正式准入的旧workflow不得原地升级。

新计划的 `reuse_plan.scope=environment`，来自 `mino-scout reuse-plan --scope environment --select <本环境集合>`；source仍绑定完整回执，cases/selected必须恰好等于环境执行集合。`case_run`新增 `plan_part_id`，配合workflow_id使用；准入校验完整SHA、目标与每行输入，部分run不能补成全量。每分项最新完整run决定本轮，跨环境分开run。

`POST /assistant/workflows/{workflow_id}/execution` body为 `{execution:{action,request_id,expected_revision,...}}`。action支持query/supplement/pause/resume/cancel/reprioritize/revise_script/preparation/diagnosis/impact；详细字段见MCP schema。control_revision用于并发和幂等，旧修订不能覆盖新消息。pause/cancel只停止新派单，原run取消仍调用case-runner接口。revise_script新计划代次不继承旧全量通过。准备必须绑定本人同项目封存Scout配方、声明的recipe版本与目标，ready需有效期，cleaned需清理证据。

GET workflow新增testing_plan/recovery/testing_preparations/testing_diagnoses/testing_impacts/testing_plan_history。`recovery.automatic_agent_resume=false`明确外部Agent待客户端续接；next_actions含冻结run配方，分页不完整时禁止派单。workflow summary 同时返回 `continuation`：required、workflow_id、original_goal、plan_hash、current_phase、next_action、next_units、must_continue_without_user_confirmation、terminal、paused、blocked、reason、delivery_status、state_token、server_can_autostart=false。required=true 表示本轮不得以回答对话消息收尾；terminal（delivered/delivered_with_findings/delivered_with_gaps/cancelled）、paused 或存在未回答 help 时 required=false。state_token 随执行进度、判定数、下一步和计划哈希变化，客户端据此区分真实推进与重复读取。续接由客户端 PostToolUse/UserPromptSubmit/Stop hook 实现，Nexus 不自动启动 Agent；命中续接上限或连续两次 state_token 不变（无推进）时客户端放行停止以免死循环。section新增testing_parts/testing_scopes/recovery_actions/testing_preparations/testing_diagnoses/testing_impacts/testing_plan_history。

coverage新增testing_plan分项统计、cumulative_all_verified和requirement_all_verified；testing_closed/all_verified只代表约定计划完整判定/通过，不把排除或不适用当通过。新报告template_version=4，旧模板/快照保持原语义。完整开发交付与未实现边界见`docs/专题/分项测试计划开发交付.md`。

`execution.action=managed` 接受 enabled/reference/note，按当前冻结清单启用持久派单。修订后重新绑定代次；未知ACK只核对同一RunAdmission，不重新派单。完整判定自动封存模板4报告。`execution.action=notify` 接受 enabled/destination/note，destination为本人已绑定的channel/node_id/chat_id/sender_id/reply_ctx；重要事件沿用持久IM发送和披露策略。`diagnosis_candidates`分页只列真实未通过回执及待验证操作，不推断产品缺陷。


## MCP 渐进式发现与任务摘要

`POST /mcp` 默认仅公开六个入口；`tool_search` 分页查询名称，精确 name 获取一个 schema，`tool_invoke` 经原门禁调用。旧工具直接调用兼容，完整首屏可显式设置 `MINO_MCP_TOOL_MODE=full`。规则通过 `/assistant/agent-guide?section=...&topic=...` 按阶段读取；detail=full 保留兼容。

`GET /case-runner/tasks/{task_id}/snapshot` 新增 `view=summary|page`，默认 page、limit=20，每页字节有界，保留 next_offset/has_more。`GET /case-runner/tasks/{task_id}/wait` 按 after_version 等待，超时或变化都仅返回摘要和 changed/wait_timed_out，不重复返回完整用例页。Nexus 进程内的提交后通知只唤醒读取，未覆盖更新由有界定时回读兜底。MCP 的 task_wait 与 debug_case_wait 在等待期间不占执行线程；调试等待仅读取原节点、会话和指令，重连不重发写请求。浏览器或 MCP 断连释放本地等待，不取消原任务。原证据与资源/写入未知边界不变。详见 [MCP渐进式上下文](../专题/MCP渐进式上下文.md)。

## Agent 任务模式纠正与关联治理

- `POST /assistant/agent-tasks/{task_id}/reconfigure`：`event_id, expected_revision, intent, activity_plan, summary`，可选 `activity_dependencies, project_id`。省略依赖图保留原图并为新增 authoring 增加验证前置；可审计纠正已确认错误的项目关联，但必须与剩余 scope 和 target 一致、通过当前账号项目权限检查。仅当前账号未结束的外部 Agent 任务；版本冲突 409，事件同参数重放返回当前状态，不重复应用。模式纠正保留任务身份、来源、范围、工作流、问题、历史回执及在途调用；活动配置前后变化写入事件。人工用例完成但脚本需实现/修复时可纠正为 `full` 并增加 `authoring`，不是需求变更，不能靠重复 `start` 或新建替代任务解锁。
- `POST /assistant/agent-tasks/{task_id}/link`：`kind, reference`，可选 `relation=scope|reference|dependency, event_id, expected_revision`；关联治理携带读取时版本进行 CAS。只有 scope 工作流进入本次覆盖、阶段推导、待回答与收口校验；历史无 role 关联兼容为 scope。省略 relation 保留已有关联角色；相同 kind/id 只有一个关联。只读查询不建立关联，历史误关联须按确切 ID 审阅并纠正，不按标题自动猜测或删除。
- `POST /assistant/agent-tasks/{task_id}/unlink`：`kind, reference, event_id, expected_revision`，按版本校验后只移除看板关联，不删除工作流、执行、证据，不取消任务或释放资源。同事件重放不再次移除之后新建的关联。以上能力均通过同名 MCP 工具提供，mode correction 和关联变更不代表业务测试通过。


## 来源与运行校准
POST /assistant/workflows/{workflow_id}/calibration 使用既有owner/project鉴权和workflow事务；请求calibration内含calibration_id/request_id/expected_revision、unit/source_ref、kind/status、scope、expected/actual和evidence。
首次revision=0；冲突拒绝，不覆盖原报告。verified需服务器核验正式回执和控件/条件readback，不能由agent自报。GET原workflow section=calibrations按revision稳定分页。
scope条件不全不共享；候选/批准/失效不计业务PASS，affected_units只作影响提示，不缩小执行集合。

### 校准复用、变更与人工评审

- `GET /assistant/workflows/{workflow_id}?section=calibrations&limit=20&cursor=...`：完整校准分页。游标哈希只包含该 section 的内容，不被活动调查的秒级耗时更新打断；记录修订、到期或证据变化仍使游标失效。Workbench 提供加载后续页和从第一页重新读取。
- `POST /assistant/workflows/{workflow_id}/calibration-candidates`：`unit,investigation_scope,offset=0,limit=20`。只查本人同项目历史工作流的有效映射，精确匹配当前原文和目标。`offset/next_offset` 按扫描工作流推进，空候选页可能仍有后续页；返回受字节限制，`items_truncated` 时读来源工作流的校准分页。全部历史条目均是提示，`applicable=false`，不转移业务结论。
- `POST /assistant/workflows/{workflow_id}/calibration-reuse`：`reuse={source_workflow_id,source_calibration_id,source_revision,calibration_id,request_id,unit,source_ref,scope}`。验证来源当前修订、条件、有效正式回执后在当前工作流创建 candidate，保存 `reuse_origin`；`receipt_id` 留空，不继承 PASS。重复请求返回原候选；来源撤销或过期时新复用拒绝。当前验证必须绑定当前工作流自己的正式证据。
- 校准可附 `dependencies=[{kind:design|product|code|locator,reference,content_hash:SHA256}]`。`POST .../calibration-change` 提交 `change={request_id,dependency,expected_hash,evidence}`：旧哈希 CAS、幂等审计，失效传播到本人同项目相同依赖的记录；源映射驳回／撤销也传播到其复用记录。变更不会修改源文、范围、已封存报告或正式回执。内容回退不复活旧映射，重新核验需创建新记录。
- 读取时自动比较已登记来源：design/product 的 `reference=document:<document_id>` 与项目 DocumentRevision；code 的 `reference=workflow_script:<environment>` 与已声明的固定 `reuse_plan.envs[environment].script_revision`（content_hash 为 commit 字符串 UTF-8 的 SHA256）。中间有不同文档修订、后来恢复原字节，仍需重验。外部文档未重新登记不代表已确认无变化；任意文件引用走上面的实际读取证据变更接口。Scout 原有 dependency_hashes/checkpoint 负责本地脚本及定位文件内容变化，Nexus 不拉仓或读设备。
- `POST .../calibration-review` 仅普通交互登录会话，助手／MCP API token 返回403，不作为 Agent 自批准工具开放。`review={calibration_id,request_id,expected_revision,decision,reason,reference,evidence,expires_at?,classification?}`。decision 为 approve_exception/reject/revoke/assess_sample；批准只允许 approved_exception，必须未来有效期，服务端记录实际 actor 和时间。classification 只用于比较样本：false_block/correct_block/missed_defect/detected_defect。相同样本 reference 不重复计数，不允许覆盖历史评审。
- 评审和变更不修改当前原文或业务 PASS。有效批准只提供另建基线上下文。误阻塞／漏报率分别使用已评审阻塞／缺陷比较样本作分母，未提供样本返回 null。Workbench 写操作不自动重试；受理结果未知时保留原 request_id，先读评审历史核对；明确422拒绝后允许修改。

内部评审同时保存被评审修订和内容hash；批准／驳回／撤销后的对象不允许原地换实际观察或映射，必须建立新校准记录。自动依赖审计达到容量上限时不阻断读取或新事实失效投影，`calibration_metrics.dependency_audit_truncated=true` 明确表示审计详情不完整，旧审计不被覆盖。


## 历史任务列回写（执行器已退役）

当前 `prepare_formal` 仅将任务 sheet_result_binding 标为 agent_native，`bind_debug` 返回同一退役说明，capture_debug 不登记新外部写任务。`app.py` 已移除后台任务列 worker，两个兼容 tick 均返回 0；不会插列、写单元格或修改颜色。

- `GET /case-runner/tasks/{task_id}/sheet-results` / `task_sheet_results` 保留本人原 SQL 账本 items 与历史列头；无历史行返回 unbound/sheet_task_source_binding_missing。recorded 只表示有账本，不是确认远端已写。
- `POST /case-runner/tasks/{task_id}/sheet-results/reconcile` / `task_sheet_reconcile` 保留兼容入口，但当前只读本地账本，**不核验远端值或样式**。旧 writing/unknown 不自动重放或释放。
- 新外部结果由 Agent 原生工具完成，再提交 source_write_receipt；正式 verdict 必须匹配服务端候选。调试结果不计正式通过，旧字段/结果样式不证明当前还会自动着色。

本轮开发回归统一见 [开发实现记录](../../../mino/docs/development/native-quality-case-first-2026-12-04.md)：已登记128 HTTP、96纯契约 + 66 HTTP、43 HTTP + 9公共写、573既有quality、178 YAML实际loader、216 skills、14 helpers及Scout回归；Workbench最终20/20、7截图通过。各组不相加，不沿用历史检查替代本轮日志或业务结论。

### Scout 等待门禁观察（未部署）

工作分支在原 update-status 的 operation 附加 current_idle_observation，并在 worker 的 result 保留 last_idle_observation / last_submit_observation；当前观察不是历史或调度健康证明，明确 busy 拒绝不能误记为从未尝试派发。占用标识按操作 owner 隔离。详见 [空闲等待未派发调查](../排查/Scout空闲等待未派发-20261208.md)。

### 原账号认领回执

`GET /case-runner/account-claims/{session_id}/{claim_request_id}`：按当前执行账号读取原回执（MCP `resource_account_claim_get`）。可在 close 后读取；不申请账号、不返回凭据、不修改原结果。`outcome=allocated` 只证明原租约事务提交，`current_lease_matches` 只比较当前归属，不证明租约有效。无回执返回 `unknown/recorded=false`，不能因此重放。参数、时序与发布兼容见协议“账号认领请求回执”。
