from __future__ import annotations

from mino_nexus.contract.execution.device import is_per_node_web_sn, is_web_slot  # noqa: F401

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from mino_nexus.core.log import SLog

TAG = "RunContext"


@dataclass(kw_only=True, slots=True)
class LoopState:
    resolved_case: Any = field(default=None, metadata={"runtime_only": True})
    execution_cleanup_active: bool = field(default=False, metadata={"runtime_only": True})
    scout_run_id: str = field(default='', metadata={"runtime_only": True})
    focus_action_ref: str = field(default='', metadata={"runtime_only": True})
    focus_action_field: str = field(default='', metadata={"runtime_only": True})
    case: Any = field(default=None, metadata={"runtime_only": True})
    focus_action_scheme: str = field(default='', metadata={"runtime_only": True})
    nav_hierarchy_nodes: Any = field(default=None, metadata={"runtime_only": True})
    allow_model_recovery: bool = field(default=False, metadata={"runtime_only": True})
    account_probe_facets: Any = field(default=None, metadata={"runtime_only": True})
    login_flow_macro_active: bool = field(default=False, metadata={"runtime_only": True})
    prep_clear_done: bool = field(default=False, metadata={"runtime_only": True})
    _login_flow_transition_emitted: bool = field(default=False, metadata={"runtime_only": True})
    login_evidence: Any = field(default=None, metadata={"runtime_only": True})
    case_deadline_ts: float = field(default=0.0, metadata={"runtime_only": True})
    case_session_scope_id: str = field(default='', metadata={"runtime_only": True})
    _step_cursor: Any = field(default=None, metadata={"runtime_only": True})
    login_account_fill_proof: Any = field(default=None, metadata={"runtime_only": True})
    login_submission_proof: Any = field(default=None, metadata={"runtime_only": True})
    display_guard_active: bool = field(default=False, metadata={"runtime_only": True})
    recovery_write_stopped: bool = field(default=False, metadata={"runtime_only": True})
    decision_screenshot_hash: str = field(default='', metadata={"runtime_only": True})
    device_session: str = field(default='', metadata={"runtime_only": True})
    device_session_source: str = field(default='', metadata={"runtime_only": True})
    _evidence_cache: Any = field(default=None, metadata={"runtime_only": True})
    app_foreground: str = field(default='', metadata={"runtime_only": True})
    locator_chain: str | None = field(default=None, metadata={"runtime_only": True})
    _fg_probe_cache: Any = field(default=None, metadata={"runtime_only": True})
    _fg_result_cache: Any = field(default=None, metadata={"runtime_only": True})
    program_block_unresolved: Any = field(default=None, metadata={"runtime_only": True})
    _nav_entry_tapped: Any = field(default=None, metadata={"runtime_only": True})
    app_launch_confirmed: bool = field(default=False, metadata={"runtime_only": True})
    web_focus: Any = field(default=None, metadata={"runtime_only": True})
    nav_localized: Any = field(default=None, metadata={"runtime_only": True})
    nav_guest_tab_fork: Any = field(default=None, metadata={"runtime_only": True})
    nav_localized_confidence: float = field(default=0.0, metadata={"runtime_only": True})
    case_seq: int = field(default=0, metadata={"runtime_only": True})
    nav_localized_state: str = field(default='', metadata={"runtime_only": True})
    nav_project_id: str = field(default='', metadata={"runtime_only": True})
    _fsm_same_page_hits: Any = field(default=None, metadata={"runtime_only": True})
    login_flow_macro_done: Any = field(default=None, metadata={"runtime_only": True})
    system_dialog_macro_done: bool = field(default=False, metadata={"runtime_only": True})
    login_macro_yielded: Any = field(default=None, metadata={"runtime_only": True})
    system_overlay: str = field(default='', metadata={"runtime_only": True})
    nav_vlm_hierarchy: Any = field(default=None, metadata={"runtime_only": True})
    last_device_execute_params: Any = field(default=None, metadata={"runtime_only": True})
    otp_fetch_fail_streak: int = field(default=0, metadata={"runtime_only": True})
    session_knowledge_hint: str = field(default='', metadata={"runtime_only": True})
    doc_query_vec: Any = field(default=None, metadata={"runtime_only": True})
    pending_result_step: Any = field(default=None, metadata={"runtime_only": True})
    prep_lease_account_done: bool = field(default=False, metadata={"runtime_only": True})
    login_flow_interrupt: bool = field(default=False, metadata={"runtime_only": True})
    case_budget_credit_sec: float = field(default=0.0, metadata={"runtime_only": True})
    login_auto_submit_attempts: int = field(default=0, metadata={"runtime_only": True})
    pending_result_cap: str = field(default='', metadata={"runtime_only": True})
    prep_signal_done_history: Any = field(default=None, metadata={"runtime_only": True})
    _run_case_step_n: int = field(default=0, metadata={"runtime_only": True})
    recovery_allow_back: bool = field(default=False, metadata={"runtime_only": True})
    nav_open_loop_active: bool = field(default=False, metadata={"runtime_only": True})
    _last_probe_diag: Any = field(default=None, metadata={"runtime_only": True})
    nav_open_loop_blocked_target: str = field(default='', metadata={"runtime_only": True})
    fsm_last_decline_key: str = field(default='', metadata={"runtime_only": True})
    fsm_decline_repeat_streak: int = field(default=0, metadata={"runtime_only": True})
    fsm_last_decline_fp: str = field(default='', metadata={"runtime_only": True})
    web_email_tap_milli: Any = field(default=None, metadata={"runtime_only": True})
    router: Any = field(default=None, metadata={"runtime_only": True})
    nav_open_loop_reason: str = field(default='', metadata={"runtime_only": True})
    launch_grace_until_mono: float = field(default=0.0, metadata={"runtime_only": True})
    web_sms_code_tap_milli: Any = field(default=None, metadata={"runtime_only": True})
    web_auth_hint: Any = field(default=None, metadata={"runtime_only": True})
    session_contradiction: Any = field(default=None, metadata={"runtime_only": True})
    allow_foreign_foreground_llm_image: bool = field(default=False, metadata={"runtime_only": True})
    _program_launched_app: bool = field(default=False, metadata={"runtime_only": True})


@dataclass(slots=True)
class RunContext(LoopState):

    sn: str
    platform: str | None = None
    run_id: str = ""
    case_id: str = ""
    session_id: str = ""
    target_app_name: str = ""
    viewport_wh: tuple[int, int] = (0, 0)
    execution_contract_version: str = ""
    execution_binding: dict[str, Any] | None = None
    execution_binding_menu: Callable[[str], set[str]] | None = field(default=None, repr=False, compare=False)

    app_id: str = ""
    batch_id: str = ""
    project_id: str = ""

    device_type: str = ""
    model: str = ""
    os_version: str = ""
    resolution: str = ""
    role: str = ""

    remote: dict[str, Any] = field(default_factory=dict)
    adb: dict[str, Any] = field(default_factory=dict)
    vlm: dict[str, Any] = field(default_factory=dict)
    hitl: dict[str, Any] = field(default_factory=dict)
    ios: dict[str, Any] = field(default_factory=dict)
    playwright: dict[str, Any] = field(default_factory=dict)
    desktop: dict[str, Any] = field(default_factory=dict)
    desktop_os: str = ""
    desktop_capabilities: list[str] = field(default_factory=list)
    session_generation: str = ""

    provider_id: str = ""
    model_name: str = ""

    target_package: str = ""

    playbook: dict[str, Any] = field(default_factory=dict)
    accounts_brief: str = ""
    account_slot: str = ""
    picked_account: dict[str, Any] = field(default_factory=dict)
    resource_lease: dict[str, Any] = field(default_factory=dict)
    leased_accounts: list[dict[str, Any]] = field(default_factory=list)
    leased_account_leases: list[dict[str, Any]] = field(default_factory=list)
    leased_account_by_slot: dict[str, str] = field(default_factory=dict)
    resource_env: dict[str, Any] = field(default_factory=dict)
    keep_permission_prompt: bool = False
    provision_report: dict[str, Any] = field(default_factory=dict)
    session_fact: dict[str, Any] = field(default_factory=dict)
    task_session: dict[str, Any] = field(default_factory=dict)
    task_memory: list = field(default_factory=list)
    session_dirty: bool = False
    case_scene: dict[str, Any] = field(default_factory=dict)
    app_version: str = ""
    env_profile: str = ""
    env_surface: str = ""
    action_scheme: str = "dom_preferred"
    observation_mode: str = ""
    observation_fallback_reason: str = ""
    observation_fallback_milestone: str = ""
    observation_contract: dict[str, Any] = field(default_factory=dict)
    env_label: str = ""
    env_fact: dict[str, Any] = field(default_factory=dict)
    otp_sent_at: float = 0.0
    plugin_user_id: str = ""

    node_id: str = ""
    execution_mode: str = "agent"

    def remember_app_version(self, version: str) -> None:
        v = str(version or "").strip()
        if v:
            self.app_version = v

    @property
    def device_signature(self) -> str:
        bits = [self.model or self.device_type or "?", self.os_version, self.resolution]
        return " / ".join(b for b in bits if b)

    @property
    def connectivity_flags(self) -> dict[str, bool]:
        def _ok(d: dict[str, Any]) -> bool:
            from mino_nexus.core.platform_contract import channel_connected
            return channel_connected(d)

        return {
            "adb": _ok(self.adb),
            "remote": _ok(self.remote),
            "ios_wda": _ok(self.ios),
            "playwright": _ok(self.playwright),
            "desktop": _ok(self.desktop),
            "mac": _ok(self.desktop) if self.platform == "mac" else False,
            "win": _ok(self.desktop) if self.platform == "win" else False,
            "vlm": _ok(self.vlm),
            "hitl": _ok(self.hitl),
            "ai_persona": _ok(self.vlm),
            "internal": True,
        }

    @property
    def has_control_channel(self) -> bool:
        flags = self.connectivity_flags
        return any(flags.get(k) for k in ("adb", "remote", "ios_wda", "playwright", "desktop"))

    def to_prompt_brief(self, *, app_cache_cleared: bool = False) -> dict[str, Any]:
        flags = self.connectivity_flags
        return {
            "sn": self.sn,
            "platform": self.platform,
            "device": self.device_signature,
            "node_id": self.node_id,
            "channels": {k: v for k, v in flags.items() if k not in ("internal",)},
            "target_package": self.target_package,
            "app_version": self.app_version,
            "env": self.env_label or self.env_profile,
            "app_cache_cleared": app_cache_cleared,
            "session_dirty": self.session_dirty,
        }

    def to_dict(self) -> dict[str, Any]:
        from copy import deepcopy
        from dataclasses import fields

        return {item.name: deepcopy(getattr(self, item.name)) for item in fields(self)
                if not item.metadata.get("runtime_only") and item.name != "execution_binding_menu"}


def _channel(state: str, **meta: Any) -> dict[str, Any]:
    return {"state": state, **meta}


def from_node(
    session: Any,
    sn: str,
    *,
    run_id: str = "",
    app_id: str = "",
    batch_id: str = "",
    provider_id: str = "",
    model_name: str = "",
    target_package: str = "",
) -> RunContext:
    dev = (session.devices or {}).get(sn)
    channels = dict(getattr(dev, "channels", None) or {})

    platform = getattr(dev, "platform", None) or None
    ctx = RunContext(
        sn=sn,
        platform=platform,
        run_id=run_id,
        app_id=app_id,
        batch_id=batch_id or run_id,
        provider_id=provider_id,
        model_name=model_name,
        target_package=(target_package or "").strip(),
        node_id=session.node_id,
        model=str(getattr(dev, "model", "") or ""),
        device_type=platform,
    )

    def _state_for(channel: str, executor: str) -> dict[str, Any]:
        raw = channels.get(channel)
        if raw is None and channel in {"mac", "win"}:
            raw = channels.get("desktop")
        if isinstance(raw, dict):
            state = str(raw.get("state") or raw.get("status") or "").strip()
            if state:
                return _channel(state, source="scout_manifest")
        else:
            state = str(raw or "").strip()
            if state:
                return _channel(state, source="scout_manifest")
        return _channel("not_applicable", reason=f"该设备未上报 {channel} 通道")

    ctx.adb = _state_for("adb", "adb")
    ctx.remote = _state_for("remote", "remote")
    ctx.ios = _state_for("ios", "ios_wda")
    ctx.playwright = _state_for("playwright", "playwright")
    ctx.desktop = _state_for(platform if platform in {"mac", "win"} else "desktop", platform)
    ctx.desktop_os = platform if platform in {"mac", "win"} else str(getattr(dev, "os", "") or "")
    ctx.desktop_capabilities = list(getattr(dev, "capabilities", None) or [])
    ctx.session_generation = str(getattr(dev, "session_generation", "") or "")

    if platform in {"web", "api"}:
        ctx.remote = _channel("not_applicable", reason="web slot")
        ctx.adb = _channel("not_applicable", reason="web slot")
        ctx.ios = _channel("not_applicable", reason="web slot")
        if platform == "api":
            ctx.playwright = _channel("not_applicable", reason="API target has no browser")
            ctx.desktop = _channel("not_applicable", reason="API target has no desktop")
        if not ctx.model:
            ctx.model = "API runner" if platform == "api" else "本机浏览器"

    ctx.vlm = _probe_vlm(provider_id, model_name)
    ctx.hitl = _probe_hitl()

    SLog.i(
        TAG,
        f"RunContext from node={session.node_id} sn={sn} platform={platform} "
        f"channels={ {k: v.get('state') for k, v in (('adb', ctx.adb), ('remote', ctx.remote), ('ios', ctx.ios), ('playwright', ctx.playwright)) } } "
        f"vlm={ctx.vlm.get('state')} hitl={ctx.hitl.get('state')}",
    )
    return ctx


def build_run_context(sn: str, *, inflight: bool = False, **kwargs: Any) -> RunContext:
    from mino_nexus.resources.node_registry import get_registry

    registry = get_registry()
    node, why = (registry.resolve_inflight if inflight else registry.resolve)(sn)
    if node is None:
        SLog.w(TAG, f"构造 RunContext 失败：{why}")
        ctx = RunContext(sn=sn, platform=kwargs.get("platform") or None,
                         run_id=str(kwargs.get("run_id") or ""),
                         app_id=str(kwargs.get("app_id") or ""),
                         batch_id=str(kwargs.get("batch_id") or kwargs.get("run_id") or ""))
        ctx.adb = _channel("disconnected", reason=why)
        ctx.remote = _channel("disconnected", reason=why)
        ctx.ios = _channel("disconnected", reason=why)
        ctx.playwright = _channel("disconnected", reason=why)
        ctx.vlm = _probe_vlm(str(kwargs.get("provider_id") or ""), str(kwargs.get("model_name") or ""))
        ctx.hitl = _probe_hitl()
        return ctx
    kwargs.pop("platform", None)
    return from_node(node, sn, **{k: v for k, v in kwargs.items() if k in {
        "run_id", "app_id", "batch_id", "provider_id", "model_name", "target_package"}})


def bind_case_project(ctx: RunContext, case: dict[str, Any]) -> str:
    from mino_nexus.resources import project_store

    app_id = str(ctx.app_id or "").strip()
    if not app_id:
        raise ValueError("运行应用归属缺失，无法确定控件所属项目")
    try:
        app = project_store.require_app(app_id)
    except KeyError:
        raise ValueError("运行应用不存在，无法确定控件所属项目") from None
    project_id = str(app.get("project_id") or "").strip()
    if not project_id:
        raise ValueError("运行应用尚未关联项目，请在 Workbench 修正应用归属")
    case_project_id = str(case.get("project_id") or "").strip()
    if case_project_id and case_project_id != project_id:
        raise ValueError("用例所属项目与运行应用所属项目不一致，请在 Workbench 核对归属")
    context_project_id = str(ctx.project_id or "").strip()
    if context_project_id and context_project_id != project_id:
        raise ValueError("运行上下文项目与应用所属项目不一致，已停止执行")
    ctx.target_app_name = str(app.get("name") or "").strip()
    ctx.project_id = project_id
    ctx.case = case
    return project_id


def _probe_vlm(provider_id: str = "", model_name: str = "") -> dict[str, Any]:
    try:
        from mino_nexus.platform import settings

        provider = settings.get_ai_provider_credentials(provider_id or None)
        if provider.get("configured") and provider.get("api_key"):
            if provider.get("enabled") is False:
                return _channel("disabled", reason=f"provider disabled: {provider.get('id')}")
            return _channel("available", provider_id=provider.get("id"),
                            model=model_name or provider.get("model") or "")
        return _channel("unavailable", reason="未配置 AI provider 的 api_key")
    except Exception as exc:  # pragma: no cover
        return _channel("unavailable", reason=f"读取 provider 失败: {exc}")


def _probe_hitl() -> dict[str, Any]:
    return _channel("unavailable", reason="UI observers 尚未搬迁（websocket/observers.py）")


def _looks_ios_token(value: str) -> bool:
    t = str(value or "").lower()
    return "ios" in t or "iphone" in t or "ipad" in t


from mino_nexus.core.slots import WEB_PLAYWRIGHT_PARALLEL_LANES, version_string_looks_invalid  # noqa: F401,E402


def device_platform_kind(device_type: str = "", channels: Any = None, sn: str = "") -> str:
    if is_web_slot(sn, device_type):
        return "web"
    dt = str(device_type or "").lower()
    if dt == "api":
        return "api"
    if dt in ("web", "browser", "playwright"):
        return "web"
    if dt in {"desktop", "mac", "win"}:
        return dt
    if _looks_ios_token(dt) or _looks_ios_token(sn):
        return "ios"
    ios_channel = (channels or {}).get("ios") if isinstance(channels, dict) else None
    if isinstance(ios_channel, dict) and str(ios_channel.get("state") or "") == "connected":
        return "ios"
    return "android" if dt in ("android", "adb") else "unknown"


def version_from_execute_result(raw: dict[str, Any] | None) -> str:
    if not isinstance(raw, dict):
        return ""
    for key in ("app_version", "version", "version_name", "versionName", "name"):
        val = str(raw.get(key) or "").strip()
        if val and not val.startswith("{") and not version_string_looks_invalid(val):
            return val[:64]
    data = raw.get("data")
    if isinstance(data, dict):
        return version_from_execute_result(data)
    extra = raw.get("extra")
    if isinstance(extra, dict):
        return version_from_execute_result(extra)
    return ""


def execute_result_ok(result: Any) -> bool:
    st = getattr(getattr(result, "status", None), "value", None) or getattr(result, "status", "")
    return str(st or "").lower() in ("pass", "passed", "ok", "success")


def stamp_app_version(ctx: Any, version: str) -> None:
    try:
        ctx.remember_app_version(version)
    except Exception:
        pass
