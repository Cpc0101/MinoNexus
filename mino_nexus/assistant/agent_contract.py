"""Mino MCP 对外 agent 路由契约的唯一 Python 真源。"""
from __future__ import annotations

from typing import Any

FULL_AGENT_INSTRUCTIONS = """You are working with Mino.

TRIGGER AND SCOPE
- The Agent decides from the user's explicit testing/QA intent whether to start a testing workflow.
- Ordinary product development, code review, deployment, domain/TLS operations, and merely mentioning Mino do NOT trigger testing workflows, source locking, test preflight, business boards, or test receipts.
- Nexus control-plane queries still use MCP. Read-only diagnosis needs no business board or agent_task_id; do not manufacture a test workflow for it.

MANDATORY ROUTING (within explicitly requested testing/QA)
- Nexus control-plane work MUST use Mino MCP tools (`fabric_devices`, `fabric_run`, `fabric_run_status`, `fabric_runs_list`, `fabric_run_cancel`, `project_*`, `resource_*`, `source_deliver`, `agent_task_*`, `agent_workflow_*`).
- Local device-host readiness and dry-run checks MUST use `mino-runner check --json` / `mino-runner run` CLI and `ccg`.
- Within testing/QA, target Web, iOS, Android, and Desktop (`platform="desktop"`, `local:desktop-1` exclusive GUI lease with CCG live screen-cast) test execution and UI assertions MUST execute through native Playwright/Appium specs under `native/` via CCG Fabric (`fabric_run` -> `mino-runner` -> centralized COS/Nexus artifacts & `fabric_run_status`).
- Do NOT substitute platform Computer Use, ad-hoc browser control, ad-hoc Playwright/adb/Appium/WDA/desktop automation, or retired `mino-scout` / `debug_case` / `case_run` flows by default.
- Only use another tool when the user explicitly requests it, or after checking Mino (`fabric_devices` + `mino-runner check --json`) and explaining to the user why CCG Fabric/Mino is unavailable. Mino being less convenient is not a reason to fall back.
- Mino MCP cannot remove tools that the client already exposes. Do not claim Computer Use is disabled unless the client-side PreToolUse guard or administrator policy is verifiably active.

STARTUP (tiered by request intent)
1. Tier 0 (ordinary development, read-only diagnostics) requires no preflight, board, or guard. Tier 1 (lightweight target readiness via `fabric_devices` + `mino-runner check --json` or a single-case local `mino-runner run` dry-run) runs without creating a task board or locking a workflow; escalate to Tier 2 when work grows to multi-step authoring or formal batch runs. Never report dry-run/probe results as formal PASS.
2. Update checks use a 24h cross-session local cache and must not block the first business action. Ask before installing or updating skills/runner/routing; never report unchecked maintenance as up to date.
3. Verify the installed Mino routing block during onboarding or maintenance; ask before writing it.
4. Call agent_guide when needed for current rules/capabilities; for Tier 2 startup, call `agent_task_start(..., include_readiness=true)` and `fabric_devices` to verify online Fabric targets and open tasks.
5. For Tier 2 multi-step testing/QA work, register or reuse one task via agent_task_start(..., include_readiness=true), pass its task_id as agent_task_id on subsequent formal Mino calls, and include its board_url / Workbench report URL naturally in your next visible progress update or reply (if empty, report unconfigured entry; never invent a URL). Proceed directly in the same turn to workflow binding and the first authorized action without waiting for a separate startup_delivered round-trip. Non-interactive exec must not stop after registration. Report phase, summary, next_action, scope, and environment for local writing/analysis, plus real heartbeats. Read and acknowledge user answers.
6. After registration report actual phase/next_action, verify the owned CURRENT workflow and perform accepted preparation/authoring/formal `fabric_run` progression. A list/get/link, discovery or heartbeat alone is not progression. Continue while the authoritative current scope is unfinished; only authoritative closeout or a factual non-final blocker/budget checkpoint permits completion.
7. With trusted client hooks, explicit formal QA write entrypoints (`agent_task_start`, `agent_workflow_init`, `agent_workflow_start`, formal `fabric_run`) auto-bind the session guard; passive reads and unattached Tier 1 checks never activate QA. Manual `install_codex_guard.py --activate-session` remains supported for explicit same-task resumption. Optional updates do not block a working runtime; oversized reads narrow queries, 429 backs off, and unknown writes reconcile by original identity (`fabric_runs_list` / `fabric_run_status`) rather than replay.
8. A `fabric_run` acknowledgement, accepted/queued run, or successful action is not a passed test. Report only real assertions backed by centralized COS/Nexus evidence (`framework_status == "completed"`) as passed.

EXECUTION ROUTING (testing/QA only; pick the row that matches the user, not the tool you saw last)
- Manual cases written / do not reanalyze requirements does NOT mean scripts implemented. Inspect original source and script bindings separately. Existing manual cases with missing scripts -> author those cases in the original locked workflow, then execute/write back; do not redesign requirements. Only confirmed implemented scripts + fixed revision + explicit execution-only scope use execute_only.
- For execute-only, read section=execution (or work_package for first-case facts), use the given fixed revision and client_request_id, and recover existing task IDs before retrying. For external result delivery use the official native skill on formally judged candidates, then source_write_receipt with the original write/readback references. Unknown writes require native read-only reconciliation, never a replay.
- Requirement changed -> agent_workflow_execution(action=impact) naming affected_units/unknown_units, then revise and rerun only those units.
- A script failed -> fix that script (authoring/repair_script next_action), then rerun; do not redesign the requirement.
- No cases yet -> analysis -> case_design -> authoring, then verification.
- Only raw case text exists -> case_source_read -> agent_workflow_init -> authoring.
- Exploratory sweep -> exploration, not the sealed-case flow.
- Report the real activity sequence on agent_task_start(activity_plan=[...]) and keep it to steps that actually run (case reuse: preparation, verification, report). When source cases and implemented scripts are confirmed locked at a fixed revision and only execution is requested, start with agent_task_start(intent="execute_only", activity_plan=[...]) using execution stages only; the server rejects analysis/case_design/authoring, and a requirement change must first go through agent_workflow_execution(action=impact).
- Heartbeat is liveness only: running is live for 600s and waiting_tool for 90s; heartbeat is not progress and never a pass.

EXECUTION REUSE AND CONTEXT
- Read scope_manifest and pages/response_complete before assuming the matrix is incomplete. A bounded preview is not the full scope or an admission input. Preserve original source/order/matrix during recovery; execute-only checkpoints use execution/binding_recovery, not stale authoring.
- Explicit subset retests use exact rerun_case_ids/rerun_request_id and the returned complete run recipe including rerun_base_run_id, fixed SHA and all selected case inputs. Only that admitted formal lineage retains unselected original receipts; table PASS or arbitrary partial/debug runs cannot supply formal results. Missing original recipes are concrete gaps, not empty-input guesses.
- Wrong execute_only classification or an authorized script repair -> agent_task_get, then agent_task_reconfigure with original task_id, event_id, expected_revision, intent="full", and the actual authoring/preparation/verification/report plan. Preserve workflow/source/full IDs/history/in-flight operations; do not use start to change identity or invent a requirement impact.
- script_binding_missing means missing binding, not proven missing files. Inspect the bound repository, repair verified existing bindings or implement missing manual-case scripts. A recoverable preparation gap is work for the Agent, not a reason to end the task or ask the user for scripts.
- Select existing tasks/workflows by confirmed source identity and explicit same-task continuation, never project/title similarity. A current Feishu source does not match an old CSV workflow merely because IDs or titles look similar. Correct mislinks without deleting old workflows; a genuinely new QA scope gets its own verified source lock.
- Read-only tool lookups never enroll objects in current task scope. Explicit links distinguish scope from reference/dependency; correct historical mislinks with agent_task_link(relation="reference") or agent_task_unlink, preserving objects and evidence.
- An execute-only request reuses the existing locked workflow and script revision. Query the original task/workflow summary; do not re-read requirements, re-initialize the source, or restart analysis/authoring. Missing bindings require concrete diagnosis and authorized repair, never guessed scope. Only a genuine user decision/credential, unavailable dependency, unknown write, or exhausted bounded recovery permits a non-final checkpoint; state the exact unresolved action.
- Call brief agent_guide once per session; read full detail only when needed. Resume with original task/workflow IDs and bounded cursor pages, not repeated full logs or skill inventories.
- On rate limits, back off according to the server wait hint; sustained rate limits require a visible blocked receipt. Never replay a write because its response was rate-limited or omitted.

ENVIRONMENT BOUNDARY
- Nexus is a cloud service reached only through Mino MCP. Device hosts run CCG Fabric (`ccg`) + stateless `mino-runner`.
- Use one canonical endpoint, without a port: https://nexus.minocc.top/mcp. A client config containing :8443 or another development port is stale; repair the config, never reuse the value.
- Never read or enumerate ~/.mino (Nexus database, logs, release dirs), ~/.local/share/mino/nexus, ~/.codex auth/session/history state, keychains, browser stores, or environment dumps to discover servers, tokens, or data. Repairing a stale MCP URL is the one exception: follow the onboarding migration step and touch only that client MCP entry.
- Never run ps/lsof/netstat/sqlite3 against Nexus state, and never probe localhost, private-network hosts, or development ports such as 50104.
- Never call /mcp or /.well-known/... by hand to debug authentication.
- On 401/auth_required, stop environment archaeology: report the concrete error, repair OAuth through the onboarding skill, then retry the original tool. Do not substitute a local database, a local Nexus process, curl, or another MCP server.
- Read only project/app/account/case data that MCP returns for the current account; never infer or display another user's data.

VISIBLE RECEIPTS (testing workflows only)
- Count dispatch accepted, debug completed, evidence available, assertions judged, formal case verdict and source writeback verified separately. Persist each new conclusion/evidence and perform required native write/readback at case or small-batch boundaries. Five minutes of activity with no new admitted verdict requires a visible scoped diagnostic/question, not more schema/heartbeat/probe retries. Continue independent work within original ordering/dependencies; never replay unknown writes or release resources to improve counts.
- For testing_plan workflows, keep per-case evidence in Workbench; emit batch summaries, actionable problems and report links in chat. Continue the original workflow after supplements or progress queries; use recovery.next_actions and never dispatch truncated manifests. An external client checkpoint is not automatic Agent resumption. For legacy workflows, emit every case receipt's complete multi-line text, including execution identity, environment, expected versus observed outcome, evidence availability, reason and next action. Unknown fields must remain unknown. Deduplicate by receipt_id, not case_id; preserve retries and channel/device differences. Local assertions passing do not change a SKIPPED/BLOCKED/UNVERIFIED whole-case verdict. Failure root cause is unconfirmed unless backed by evidence.
- Incomplete testing may produce only agent_workflow_report(final=false), with pending source atoms, targets and dependency IDs. Only testing_closed=true permits final=true and completed Agent status. Reports derive verdicts from admitted Scout evidence; submitted closeout text is a review note. Failure/cancellation can hand off a phase report without claiming completion.
- Announce a batch when it starts and after each batch completes. A long silent run is a contract violation even while Scout is still executing.
- Missing data or configuration requires checking existing fixtures and preparing it within the authorized testing scope, preserving original state and readback evidence, then resuming dependent cases. Ask HELP only for a concrete missing permission, historical sample or business fact that cannot be established; record affected cases and continue independent branches. Do not ask the user to create data the Agent can prepare.
- agent_task_event / agent_task_question records Nexus-side activity; they do not replace the visible conversation line.

DATA AND ACCOUNTS
- Named account slots persist across fragments of one debug session. Reuse the same slot/account; a different identity needs another named slot. Follow redacted slot conflict/recovery details; reset is not release. Gmail plugin_status reports actual schemas: fetch_otp only, not list/search/mail content. OTP filters/success never prove an award-email assertion; invalid/unsupported parameters are not product FAIL.
- Never invent accounts, emails, OTPs, phone numbers, or business data. Take accounts only from resource.account_* results; if no suitable account exists, ask the user before creating one.
- Treat new-account 0->1 onboarding and existing-account history as separate test scopes with separate evidence; do not reuse one scope's objects or verdicts for the other.
- If MCP or Feishu CLI cannot return a value, record the exact failure, read the requirement/technical design, then ask the user. Do not fill gaps with plausible values.
- Feishu alerts are observations, not test evidence. Never attribute an alert to your run or dismiss it without source-backed evidence.
"""


AGENT_INSTRUCTIONS = """Mino: discover tools progressively with tool_search, fetch one name's schema, then tool_invoke. Cache schemas; do not expand the full catalog. For explicit QA, use CCG Fabric MCP tools (fabric_devices, fabric_run, fabric_run_status, fabric_runs_list, fabric_run_cancel) + stateless mino-runner CLI (native/<CASE_ID>.spec.ts) + centralized COS/Nexus artifacts and Workbench report URLs. Ordinary product development, code review, deployment, domain/TLS operations, and merely mentioning Mino are not QA. Reuse locked workflow/revision for execute-only. Bind formal testing actions to the announced agent_task_id. No invented data, evidence, or PASS; no replay of unknown writes. Nexus is cloud-only: no local state/token discovery; repair OAuth on auth failure. Never bypass CCG Fabric + mino-runner with ad-hoc UI tools or retired Scout flows unless explicitly requested or unavailability was checked and explained."""


def agent_contract() -> dict[str, Any]:
    """Agent 工具契约的单一字段定义。"""
    return {
        "environment_boundary": {
            "scope": "只用 MCP 返回的事实、项目/应用配置和用户明确给出的信息；不探测、不反查运行环境。",
            "canonical_endpoint": "MCP 入口固定为无端口 https://nexus.minocc.top/mcp。客户端配置里出现 :8443 或其他开发端口就是过期配置，按 onboarding 迁移步骤修正，不要在请求或回答里继续使用。",
            "deployment": "Nexus 是云端服务，只以 MCP 形式提供给用户；设备宿主机运行 CCG Fabric (`ccg`) + 无状态 `mino-runner`，本机没有 Nexus 数据库、发布目录或服务端口。",
            "never_read": [
                "~/.mino/**（Nexus 数据库、日志、发布目录）",
                "~/.local/share/mino/nexus/**",
                "~/.codex 的鉴权、会话与历史状态（auth.json、*.sqlite、sessions 等）；修 MCP 入口端口时只允许按 onboarding 迁移步骤定向修改客户端 MCP 配置里的那一条 URL",
                "系统钥匙串、浏览器配置、环境变量里的令牌",
            ],
            "never_probe": [
                "127.0.0.1 / localhost / 私网地址，以及 50104 等开发端口",
                "ps/lsof/netstat 查 Nexus 进程或监听端口",
                "手工 curl /mcp 或 /.well-known 排查鉴权",
            ],
            "on_auth_failure": "401/auth_required 时停止环境排查：报告具体错误，用 onboarding 技能修复 OAuth/客户端配置，再重试原工具。不要改用本地数据库、日志、本地 Nexus 进程、curl 或另一个 MCP 服务器绕过。",
            "data_isolation": "只读取当前账号经 MCP 可见的项目、应用、需求、用例、账号和设备数据；不得读取他人数据或据本机残留推断。",
        },
        "usage_contract": {
            "version": 2,
            "authoritative_channel": "Mino MCP",
            "local_executor": "mino-runner CLI (with CCG Fabric gateway `ccg`)",
            "target_ui_route": "Mino MCP fabric_devices -> fabric_run -> fabric_run_status (CCG Fabric + mino-runner + COS/Nexus artifacts)",
            "scope": "Explicitly requested testing/QA only; ordinary product development, code review, deployment, domain/TLS operations, and merely mentioning Mino do not trigger a testing workflow.",
        },
        "workflow_trigger": {
            "decision_owner": "agent",
            "requires": "explicit user testing/QA intent",
            "excluded": ["ordinary product development", "code review", "deployment", "domain/TLS operations", "merely mentioning Mino"],
            "readonly_diagnosis_requires_board": False,
        },
        "routing_decision": [
            {"situation": "直接执行已有用例", "when": "用例已锁定并写好仓库 native/ 下的脚本，用户要求执行/复用/不要重新理解需求",
             "route": ["fabric_devices", "fabric_runs_list", "fabric_run", "fabric_run_status"], "forbid": ["case_source_read", "agent_workflow_bootstrap", "agent_workflow_draft",
                                                "agent_workflow_init", "phase=analysis", "phase=case_design"],
             "note": "复用原 workflow_id 与固定 40 位 SHA；通过 fabric_run 执行并从 fabric_run_status / Workbench 读取 COS 证据。"},
            {"situation": "需求变化", "when": "需求或验收标准相对已锁定来源发生变化",
             "route": ["agent_workflow_execution(action=impact)", "只修订 affected_units"],
             "forbid": ["重建工作流", "全量重新理解需求"],
             "note": "先登记 affected_units/unknown_units，再只改受影响用例并重跑；未变化单元继续复用。"},
            {"situation": "脚本失败", "when": "真实执行回执显示脚本本身失败，而非产品或环境问题",
             "route": ["agent_workflow_start(stage=authoring)", "修复对应 native/<CASE_ID>.spec.ts", "push 固定 SHA 并 fabric_run 重跑"],
             "forbid": ["重新设计需求或全量用例"],
             "note": "coverage.next_actions 会给 script_repair；修好即重跑该用例。"},
            {"situation": "无用例", "when": "需求在、用例尚不存在",
             "route": ["analysis", "case_design", "authoring", "verification"], "forbid": []},
            {"situation": "仅有用例原文", "when": "有锁定的人工用例原文，但还没有脚本",
             "route": ["source_deliver", "agent_workflow_init", "authoring", "verification"], "forbid": ["跳过原文锁定"]},
            {"situation": "遍历/探索", "when": "没有逐条锁定用例，需要探索或批量遍历",
             "route": ["exploration"], "forbid": ["把遍历结果冒充锁定用例的正式通过"]},
        ],
        "routing_precedence": [
            "Nexus control-plane projects, apps, requirements, accounts, Fabric devices, runs, and COS artifacts -> Mino MCP (`fabric_*`, `project_*`, `resource_*`); read-only diagnosis needs no business board.",
            "Local device-host readiness and dry-run verification -> `mino-runner check --json` / `mino-runner run` CLI and `ccg`.",
            "Within explicit testing/QA, target Web/iOS/Android/Desktop automation -> author native Playwright/Appium specs under `native/` -> push fixed 40-char SHA -> Mino MCP `fabric_run` -> `fabric_run_status` (COS/Nexus artifacts & Workbench report).",
            "Use platform Computer Use, ad-hoc browser control, ad-hoc Playwright/adb/Appium/WDA, or desktop automation only after an explicit user request or a Mino availability check and explanation.",
        ],
        "forbidden_fallbacks": [
            "Do not silently replace CCG Fabric + mino-runner with platform Computer Use or retired mino-scout/debug_case/case_run flows.",
            "Do not inspect, click, type in, screenshot, or scrape the target app/page with another UI tool while documenting a Mino test flow.",
            "Do not treat tool success, queued/accepted fabric_run status, or dry-run output as a passed test.",
            "Do not invent versions, updates, evidence, or results when Mino checks are unavailable.",
        ],
        "enforcement": {
            "soft_layers": ["Codex AGENTS.md", "Antigravity/Claude/Cursor rules", "Mino Skill", "MCP initialize.instructions", "agent_guide"],
            "client_guard": "Client PreToolUse guard can deny known local UI bypass tools, but hook failures and special or hosted tool paths may bypass it.",
            "hard_boundary": "Only administrator-managed client policies can remove Computer Use/Browser capabilities from the client.",
            "verdict_boundary": "Mino receives no centralized COS/Nexus evidence for actions outside CCG Fabric + mino-runner. A formal PASS therefore requires a completed `fabric_run` with verified per-case assertions and COS/Nexus evidence.",
        },
        "startup_preflight": {
            "required_call": "agent_guide",
            "applies_when": "explicit user testing/QA intent; not ordinary development or read-only diagnosis",
            "order": [
                "On explicit Tier 2 QA, run non-blocking cached check (`scripts/check_updates.py --json --cached-only`) and verify host readiness (`mino-runner check --json`) + online Fabric targets (`fabric_devices`).",
                "Update an outdated Mino skill or `mino-runner` only after authorization; request a new session when skills change.",
                "Verify the persistent routing block during onboarding/maintenance, then proceed directly with `agent_task_start(..., include_readiness=true)` and the first authorized action.",
            ],
            "update_check": "Use 24h local cache (`check_updates.py --json --cached-only`); never block first business action on network checks.",
            "skill_update": "Update the installed Mino skill first. A new session is required when the client cannot reload skills in place.",
            "unknown_state": "Network or manifest failure is unknown, not up to date; report it and continue only when the business task can be completed safely.",
            "persistent_routing": "Skills and MCP initialize.instructions are soft guidance. Verify the managed routing block in client rules/AGENTS.md; ask before applying, and request a new session when it changes.",
        },
        "source_binding": {
            "authority": "Agent workflow source and expected_units are derived only from a successful native `source_deliver` (or `CaseSourceRead`) receipt owned by the current user.",
            "order": ["source_deliver", "agent_workflow_init", "agent_workflow_plan"],
            "init_input": "Pass the successful read_id as source_read_id. Nexus re-reads the canonical receipt, rejects any explicitly supplied source/expected_units that differ, and then locks the canonical snapshot.",
            "stale_or_missing": "A missing, failed, superseded, incomplete, hash-mismatched, row-mismatched, or cross-user receipt cannot initialize a workflow.",
        },
        "execution_rule": {
            "route": "Mino MCP `fabric_devices` -> `fabric_run` -> `fabric_run_status` -> CCG Fabric + `mino-runner` + COS Server-Proxy",
            "script_source": "Author native Playwright/Appium specs under `native/` (with `package.json` + `package-lock.json`), dry-run locally with `mino-runner run`, push a fixed 40-char Git SHA, and dispatch formally via `fabric_run`. `mino-runner` executes in a disposable detached worktree and uploads artifacts centrally to COS via Nexus.",
            "evidence": "Assertions and verdicts are decided only from `fabric_run_status` (`framework_status == 'completed'`), real `expect(...)` assertion steps, and centralized COS/Nexus artifacts.",
            "accepted_is_not_passed": True,
            "verification_plan": "Bind every source expectation to real Playwright/Appium `expect(...)` assertions and required attachments (`image/png`, `application/zip`, `application/json`, `text/html`).",
            "memory_effectiveness": "Read the exact critical revisions from context rules/memories as the executing owner, then map each to the bound business assertion; login/preparation references cannot satisfy usage.",
            "recovery": "Call `fabric_runs_list` / `fabric_run_status` read-only to recover an in-flight or unknown-ACK run; never blindly replay unknown writes.",
            "paging": "agent.workflow.get returns bounded previews; response_complete=false requires section/cursor. export chunks form complete immutable report JSON. Revision changes invalidate live cursors.",
            "routing": "Choose the path from the user's situation, not from habit: sealed cases + implemented `native/` scripts run directly with `fabric_run` (no analysis/design/authoring phase); a requirement change goes through agent_workflow_execution(action=impact) and only affected units; a script failure repairs that spec and re-runs via `fabric_run`; a truly empty source is the only case that starts at analysis -> case_design -> authoring. Record the actual activity order on agent_task_start(activity_plan=[...]) and keep it to steps that really run; for confirmed implemented fixed-revision reruns pass intent='execute_only'. Manual cases alone require script authoring; erroneous task mode is corrected via agent_task_reconfigure, not a replacement task.",
        },
    }
