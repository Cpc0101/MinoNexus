from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field

from mino_nexus.core.protocol import EventStatus

__all__ = ["EventStatus", "PlanEvent", "EventResult", "CapturedScreen"]


class PlanEvent(BaseModel):

    model_config = ConfigDict(extra="allow")

    seq: int = Field(..., description="本事件在 plan 中的执行顺序（1-based）")
    capability_id: str = Field(..., description="要执行的能力 id")
    event_kind: str = Field("", description="冗余字段（=capability.event_kind），便于 trace 检索")
    params: dict[str, Any] = Field(default_factory=dict, description="坐标为 0-1000 千分比")
    case_step_index: Optional[int] = Field(None, description="挂回哪条用例步骤；前置/收尾可为 null")
    needs_vlm: bool = Field(False, description="上游语义：是否需附截图给 VLM。Scout 只透传")
    expected_executor: str = Field("", description="Nexus 选定的首选 executor")
    fallback_executors: list[str] = Field(default_factory=list)
    ai_reasoning: str = Field("", description="Nexus 为什么选这条；Scout 原样回填进 EventResult")
    label: str = Field("", description="审计文案，例：『点击一键登录按钮』")

    executor_order: list[str] = Field(default_factory=list, description="严格按此顺序尝试")
    low_level: dict[str, Any] = Field(default_factory=dict, description="抄自 catalog_entries implementations")
    selected_impl: dict[str, Any] = Field(default_factory=dict, description="impl 元数据")
    device_hint: dict[str, Any] = Field(default_factory=dict, description="含凭据，禁止入日志")


class EventResult(BaseModel):

    model_config = ConfigDict(extra="allow")

    seq: int
    capability_id: str
    event_kind: str = ""
    lane: str = Field("", description="prep | do | check：服务用例哪一列。Scout 原样透传")
    status: EventStatus
    executor_used: str = Field("", description="实际执行的 executor id。不可省略")
    elapsed_ms: int = 0
    summary: str = Field("", description="一句话总结，写入 UI / trace")
    error: str = Field("", description="非 pass 时的错误原文。不得含凭据")

    ai_reasoning: str = Field("", description="原 PlanEvent 的 reasoning，便于一并审计")
    plan_event: dict[str, Any] = Field(default_factory=dict, description="原 PlanEvent 序列化")

    vlm_meta: dict[str, Any] = Field(default_factory=dict, description="上游用于 LOCATE/ASSERT 细节")
    screenshot_path: str = Field("", description="若抓了截图，Scout 本地路径")
    thumb: str = Field("", description="步骤缩略图 JPEG base64。由本仓的 make_thumb 填（Scout 回原图）")

    raw_response: dict[str, Any] = Field(default_factory=dict, description="执行器原始返回，debug 用")

    started_at: str = ""
    finished_at: str = ""

    attempts: list[dict[str, Any]] = Field(default_factory=list)


class CapturedScreen(BaseModel):

    model_config = ConfigDict(extra="allow")

    ok: bool = False
    source: str = Field("", description="adb / remote / ios_wda / playwright / remote_cached")
    image_base64: str = ""
    image_mime: str = ""
    width: int = 0
    height: int = 0
    path: str = Field("", description="Scout 本地落盘路径（Nexus 拿不到该文件，仅作排障线索）")
    error: str = ""
    elapsed_ms: int = 0
    remote_detail: dict[str, Any] = Field(default_factory=dict)

    def has_image(self) -> bool:
        return bool(self.ok and self.image_base64)
