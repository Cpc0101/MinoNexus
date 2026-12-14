# -*-coding:utf-8 -*-
from __future__ import annotations

from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class CaseStep(BaseModel):

    model_config = ConfigDict(extra="allow")

    index: int = Field(..., description="1-based 步骤序号")
    instruction: str = Field("", description="步骤原文，如「点击一键登录」")
    expected: str = Field("", description="该步骤的预期结果（可空，整 case 可能只在最后给整体预期）")
    raw: dict[str, Any] = Field(default_factory=dict, description="原始飞书行，便于追溯")


class CaseSpec(BaseModel):

    model_config = ConfigDict(extra="allow")

    case_id: str
    name: str
    preconditions: str = ""
    steps: list[CaseStep] = Field(default_factory=list)
    expected: str = Field("", description="整条用例的最终预期")
    tags: list[str] = Field(default_factory=list)
    priority: str = ""
    source: str = Field("feishu", description="数据来源标签：feishu / manual / api ...")
    raw_row: dict[str, Any] = Field(default_factory=dict)


PREP_KIND_VALUES = (
    "clear_cache",
    "check_sim",
    "check_wechat",
    "check_no_wechat",
    "check_ios_device",
    "check_android_device",
    "check_logged_in",
    "check_not_logged_in",
    "keep_permission_prompt",
    "check_app_foreground",
    "check_app_version",
    "web_config",
    "remote_config",
    "backend_data",
    "sms_live",
    "external_channel",
    "device_mock",
    "unknown",
)
DEVICE_NEED_VALUES = ("app", "web", "app_web", "ab_pair")
from mino_nexus.core.platform_contract import TARGET_PLATFORMS, TargetPlatform

SCENE_PLATFORM_VALUES = TARGET_PLATFORMS


class CaseScene(BaseModel):

    model_config = ConfigDict(extra="allow")

    session_prep: Literal["relogin", "logout", "skip"]
    required_session: Literal["logged_in", "guest", "any"]
    auth_under_test: bool = True
    device_need: Literal["app", "web", "app_web", "ab_pair"]
    platform: TargetPlatform
    prep_items: list[dict[str, Any]]
    reason: str = ""
    how: Literal["llm", "validated"] = "llm"
    parse_warnings: list[str] = Field(default_factory=list)


class BaselineSnippet(BaseModel):

    model_config = ConfigDict(extra="allow")

    seq: int = 0
    capability_id: str = ""
    event_kind: str = ""
    status: str = Field("unknown", description="上次执行状态：pass / fail / skipped / unknown")
    params: dict[str, Any] = Field(default_factory=dict)
    summary: str = Field("", description="上次的执行总结（如『成功点中 一键登录』）")
    executor_used: str = Field("", description="上次实际选用的 executor，如 adb / remote / vlm")
    ai_reasoning: str = Field("", description="上次 AI 的 reasoning（如能找到）")
    elapsed_ms: int = 0


class BaselineContext(BaseModel):

    model_config = ConfigDict(extra="allow")

    previous: Optional[BaselineSnippet] = None
    current: Optional[BaselineSnippet] = None
    next: Optional[BaselineSnippet] = None
    case_overall_status: str = Field(
        "", description="上次整 case 是否 pass / fail / partial，让 AI 评估 baseline 可信度"
    )
    notes: str = Field("", description="补充提示：如『上次因图标位置变化失败』")


class PlanEvent(BaseModel):

    model_config = ConfigDict(extra="allow")

    seq: int = Field(..., description="本事件在 plan 中的执行顺序（1-based）")
    case_step_index: Optional[int] = Field(
        None, description="挂回哪条用例步骤的 index；前置/收尾步骤可为 null"
    )
    capability_id: str = Field(..., description="必须出现在 RunContext 的可用菜单中")
    event_kind: str = Field("", description="冗余字段（=capability.event_kind），便于 trace 检索")
    params: dict[str, Any] = Field(default_factory=dict)
    needs_vlm: bool = Field(False, description="是否需要在执行阶段附截图给 VLM；由 capability 元数据决定")
    expected_executor: str = Field(
        "", description="AI 选定的首选 executor（来自菜单 implementations[].executor）"
    )
    fallback_executors: list[str] = Field(default_factory=list)
    ai_reasoning: str = Field(..., description="必填：AI 为什么选这条 capability + 这个 executor")
    label: str = Field("", description="审计文案，例：『点击一键登录按钮』")


class PlanResult(BaseModel):

    model_config = ConfigDict(extra="allow")

    mode: Literal["plan", "decline"] = "plan"
    case_id: str = ""
    ai_reasoning: str = Field(..., description="AI 对整条 case 的总体思考")
    confidence: float = Field(0.0, ge=0.0, le=1.0)
    events: list[PlanEvent] = Field(default_factory=list)
    decline_reason: str = ""
    open_questions: list[str] = Field(default_factory=list, description="AI 想问人的问题（不阻塞）")

    raw_llm: dict[str, Any] = Field(default_factory=dict, description="原始 LLM JSON，便于 trace")
    parse_warnings: list[str] = Field(default_factory=list)


class ReplanResult(BaseModel):

    model_config = ConfigDict(extra="allow")

    mode: Literal["replan", "decline", "give_up"] = "replan"
    ai_reasoning: str = Field(..., description="AI 为什么这样改 / 拒绝 / 放弃")
    events: list[PlanEvent] = Field(default_factory=list, description="新的事件队列（覆盖剩余事件）")
    drop_remaining: bool = Field(
        True,
        description="True=丢弃 baseline 中尚未执行的所有事件，按 events 走；False=只插入 events 然后回到原 baseline",
    )
    decline_reason: str = ""
    needs_human: bool = Field(False, description="是否建议触发 HITL 介入")
    raw_llm: dict[str, Any] = Field(default_factory=dict)
    parse_warnings: list[str] = Field(default_factory=list)


class LocateResult(BaseModel):

    model_config = ConfigDict(extra="allow")

    found: bool = Field(..., description="是否在截图上找到目标")
    x: int = Field(0, description="目标中心点 x（preview 像素或归一化 0~1000，由 coord_mode 标记）")
    y: int = Field(0, description="目标中心点 y")
    coord_mode: Literal["preview_pixels", "normalized_1000"] = "preview_pixels"
    bbox: list[int] = Field(
        default_factory=list,
        description="可选 bounding box [x1, y1, x2, y2]，找不到时为空",
    )
    confidence: float = Field(0.0, ge=0.0, le=1.0)
    ai_reasoning: str = Field(..., description="VLM 给出的判断依据")
    label_seen: str = Field("", description="VLM 在截图上观察到的文案/特征")
    raw_llm: dict[str, Any] = Field(default_factory=dict)
    parse_warnings: list[str] = Field(default_factory=list)


class HitlComposerResult(BaseModel):

    model_config = ConfigDict(extra="allow")

    title: str = Field(..., description="弹框标题（≤30 字）")
    body: str = Field(..., description="详细问句正文，可换行")
    options: list[dict[str, Any]] = Field(
        default_factory=list,
        description="单/多选时的选项 [{id, label, hint?}, ...]；其它类型为空数组",
    )
    constraints: dict[str, Any] = Field(
        default_factory=dict,
        description="约束条件：input_text 用 regex/min_len/max_len；upload_image 用 accept_mime/max_size_kb",
    )
    default_timeout_sec: int = Field(300, ge=1, le=3600, description="默认超时（秒）；prompt 建议 60~900")
    ai_reasoning: str = Field(..., description="AI 为什么这么问，便于审计")
    raw_llm: dict[str, Any] = Field(default_factory=dict)
    parse_warnings: list[str] = Field(default_factory=list)


class PersonaExpandResult(BaseModel):

    model_config = ConfigDict(extra="allow")

    mode: Literal["expand", "decline"] = "expand"
    ai_reasoning: str = Field(..., description="为什么这么展开 / 为什么拒绝")
    sub_events: list[PlanEvent] = Field(
        default_factory=list,
        description="展开后的子事件序列（capability_id 必须出现在菜单中）",
    )
    confidence: float = Field(0.5, ge=0.0, le=1.0)
    decline_reason: str = ""
    needs_human: bool = Field(False, description="是否需要 HITL 介入；展开时无法独立完成时为 true")
    raw_llm: dict[str, Any] = Field(default_factory=dict)
    parse_warnings: list[str] = Field(default_factory=list)


class AssertResult(BaseModel):

    model_config = ConfigDict(extra="allow")

    passed: bool = Field(..., description="预期是否达成")
    confidence: float = Field(0.0, ge=0.0, le=1.0)
    ai_reasoning: str = Field(..., description="判断依据")
    evidence: str = Field("", description="截图中观察到的关键证据描述")
    checkpoint_results: list[dict[str, Any]] = Field(default_factory=list)
    error_kind: str = Field("", description="校验本身无法完成的原因；空值表示有效的通过或不通过判定")
    screen_layout: dict[str, Any] = Field(
        default_factory=dict,
        description="断言时的屏面布局线框（归一化坐标）",
    )
    raw_llm: dict[str, Any] = Field(default_factory=dict)
    parse_warnings: list[str] = Field(default_factory=list)


class EventStatus(str, Enum):

    PASS = "pass"
    FAIL = "fail"
    SKIPPED = "skipped"
    BLOCKED = "blocked"
    DECLINED = "declined"


class EventResult(BaseModel):

    model_config = ConfigDict(extra="allow")

    seq: int
    capability_id: str
    event_kind: str = ""
    lane: str = Field("", description="prep | do | check：这条事件服务用例哪一列")
    status: EventStatus
    executor_used: str = Field("", description="实际跑这事件的 executor id（adb / remote / vlm / hitl / ai_persona）")
    elapsed_ms: int = 0
    summary: str = Field("", description="一句话总结，写入 UI / trace")
    error: str = Field("", description="非 PASS 时的错误原文")

    ai_reasoning: str = Field("", description="原 PlanEvent 的 reasoning，便于一并审计")
    plan_event: dict[str, Any] = Field(default_factory=dict, description="原 PlanEvent 序列化")

    vlm_meta: dict[str, Any] = Field(default_factory=dict, description="LOCATE/ASSERT 的细节，含坐标/证据")
    screenshot_path: str = Field("", description="若抓了截图，本地路径")
    thumb: str = Field("", description="步骤缩略图 JPEG base64（无 data: 前缀），供时间线展示")

    raw_response: dict[str, Any] = Field(default_factory=dict)

    started_at: str = ""
    finished_at: str = ""


class RunReport(BaseModel):

    model_config = ConfigDict(extra="allow")

    run_id: str
    case_id: str = ""
    sn: str = ""
    overall_status: Literal["pass", "fail", "partial", "declined", "blocked", "untestable", "unverifiable"] = "pass"

    total_events: int = 0
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    blocked: int = 0
    declined: int = 0

    replan_count: int = 0
    replans: list[dict[str, Any]] = Field(
        default_factory=list,
        description="每次 replan 的摘要：触发事件、AI 决策、产生的新事件数",
    )

    events: list[EventResult] = Field(default_factory=list)
    final_plan_events: list[PlanEvent] = Field(
        default_factory=list,
        description="最终执行序列（含 replan 插入的部分），用于落 case_memory baseline",
    )

    elapsed_ms: int = 0
    started_at: str = ""
    finished_at: str = ""

    decline_reason: str = ""
    blocked_reason: str = ""


class CaseCheckpoint(BaseModel):

    model_config = ConfigDict(extra="allow")

    id: str = Field(..., description="稳定短 id，如 cp1")
    description: str = Field(..., description="可在屏幕上观测的状态，如『进入一键登录页』")
    kind: str = Field(
        "terminal",
        description="process=加载/占位/切换中等过程态，须中途验证；terminal=完成后的稳定屏",
    )
    done: bool = Field(False, description="运行时标记是否已达成")


class CaseGoal(BaseModel):

    model_config = ConfigDict(extra="allow")

    case_id: str = ""
    goal: str = Field(..., description="整条用例要达成的总体目标（自然语言）")
    checkpoints: list[CaseCheckpoint] = Field(default_factory=list)
    success_criteria: str = Field("", description="最终成功判定标准，供 VLM 断言")
    ai_reasoning: str = Field("", description="抽取思路")
    raw_llm: dict[str, Any] = Field(default_factory=dict)
    parse_warnings: list[str] = Field(default_factory=list)


class AgentAction(BaseModel):

    model_config = ConfigDict(extra="allow")

    capability_id: str = Field("", description="必须来自 capability_menu")
    params: dict[str, Any] = Field(default_factory=dict, description="含绝对像素坐标等")


class VisionPlanDecision(BaseModel):

    model_config = ConfigDict(extra="allow")

    thought: str = ""
    blocked_error: dict[str, Any] = Field(default_factory=dict)
    milestones: list[dict[str, Any]] = Field(
        default_factory=list,
        description="兼容：新 id 视为 milestones_append",
    )
    milestones_append: list[dict[str, Any]] = Field(default_factory=list)
    screen_obstacle: dict[str, Any] = Field(default_factory=dict)
    flow_block_ops: list[dict[str, Any]] = Field(default_factory=list)
    hook_calls: list[dict[str, Any]] = Field(default_factory=list)
    checkpoints_plan: list[dict[str, Any]] = Field(default_factory=list)
    plan_digest: dict[str, Any] = Field(default_factory=dict)
    failure_verdict: dict[str, Any] = Field(
        default_factory=dict,
        description="复核模式：blocking=true 表示 program failed 不可翻案",
    )
    step_requirements_complete: bool = Field(
        False,
        description="兼容字段：为 true 时等同 exit_allowed",
    )
    exit_allowed: bool = Field(
        False,
        description="准出。默认 false；仅当本回合判断执行完剩余列表即可离开本步时为 true。false 表示不改已有值。",
    )
    insert_before: bool = Field(
        False,
        description="为 true 时把 milestones_append 插到当前 in_progress 之前，当前行改回 pending，本回合不执行。",
    )
    raw_llm: dict[str, Any] = Field(default_factory=dict)
    parse_warnings: list[str] = Field(default_factory=list)


class AgentDecision(BaseModel):

    model_config = ConfigDict(extra="allow")

    thought: str = Field("", description="当前屏幕分析 + 为什么选这一步")
    action: Optional[AgentAction] = Field(None, description="status=continue/ask_human 时必填")
    expected_after: str = Field("", description="执行后预期出现的状态，供下一步自检")
    status: Literal["continue", "done", "give_up", "ask_human", "skip"] = "continue"
    confidence: float = Field(0.0, ge=0.0, le=1.0)
    remember: list[str] = Field(default_factory=list, description="本步要写入短期记忆的事实")
    checkpoint_ids: list[str] = Field(default_factory=list, description="本步正在验证/已达成的检查点 id")
    knowledge_ids: list[str] = Field(default_factory=list, description="本步要点名展开的知识 id，不点名则不展开正文")
    subflow: str = Field("none", description="none | create_publish，创作发布子流程中不占主预算")
    published: dict[str, Any] = Field(default_factory=dict, description="发布成功时的内容指纹")
    screen_layout: dict[str, Any] = Field(
        default_factory=dict,
        description="本屏布局线框（归一化坐标），与 hierarchy 并行采集",
    )
    vlm_hierarchy: dict[str, Any] = Field(
        default_factory=dict,
        description="v10：弱 hierarchy 时 VLM 补全的 accessibility_json 形节点树",
    )
    allow_foreign_foreground_llm_image: Optional[bool] = Field(
        None,
        description="前台非被测 App 时：true 申请本回合送截图重决策；false 保持 withhold",
    )
    milestones: list[dict[str, Any]] = Field(
        default_factory=list,
        description="首轮本步子里程碑草案（写入 success_criteria）",
    )
    step_outcome: str = Field(
        "",
        description="pass|give_up|ask_human|skip，绑定当前用例步+phase",
    )
    prior_status: str = Field(
        "",
        description="pass|fail。看图执行判断上一回合的动作是否达成。没有第三种。",
    )
    raw_llm: dict[str, Any] = Field(default_factory=dict)
    parse_warnings: list[str] = Field(default_factory=list)
