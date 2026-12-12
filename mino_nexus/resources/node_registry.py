"""节点登记表：node_id ↔ 连接 ↔ 设备。

这是拆分新引入的一层（docs/架构/节点与设备.md）。上游 MiniOrangeServer 只有 `sn`，
它既是设备标识又是连接端点；多节点下必须显式建 `node_id → devices[]` 的归属，
否则 Nexus 答不出"这台设备该派给哪个节点"。

**连通性是缓存，不是权威** —— 权威在 Scout 的 REGISTER / HEARTBEAT
（CLAUDE.md §6：不要把设备连通性当成本地可查的状态）。
"""
from __future__ import annotations

import threading
import uuid
from copy import deepcopy
from contextlib import contextmanager
from dataclasses import asdict
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Optional

from mino_nexus.core import protocol as P
from mino_nexus.core.callback_scope import callback_boundary
from mino_nexus.core.keyed_locks import KeyedLocks
from mino_nexus.resources.device_store import remember as remember_device, get_device, sns_for_node
from mino_nexus.core.log import SLog
from mino_nexus.resources.node_store import get_node as stored_node, sanitize_id, upsert as persist_node
from mino_nexus.contract.execution.device import (
    is_node_web_slot,
    is_physical_platform,
)

TAG = "NodeRegistry"

# 协议 §1：Scout 每 15s 心跳，Nexus 45s 未收到视为掉线
HEARTBEAT_TIMEOUT_SEC = 45.0


def _record_v1(version):
    return 1 if type(version) is int and version >= 1 else 0


def matches_dispatch_instance(node, host_instance_id, slot_generation=None) -> bool:
    """Old records may have only an instance ID; unbound work cannot move onto a managed VM."""
    if not host_instance_id:
        return not getattr(node, "slot_managed", False)
    return (host_instance_id == getattr(node, "host_instance_id", "")
            and (slot_generation is None or slot_generation == getattr(node, "slot_generation", 0)))


def new_work_blocker(node) -> str:
    if getattr(node, "_shutting_down", False):
        return "node_shutting_down"
    if getattr(node, "draining", False):
        return "node_draining"
    if getattr(node, "pending_stale_sns", ()):
        return "session_invalidation_pending"
    if getattr(node, "slot_managed", False) and not getattr(node, "slot_state_seq", 0):
        return "slot_state_unconfirmed"
    return ""


ADMISSION_REASONS = {
    "node_shutting_down": "所属 Scout 节点正在关闭",
    "node_draining": "所属 Scout 节点正在排空切换",
    "session_invalidation_pending": "所属 Scout 节点正在等待机态会话失效收敛",
    "slot_state_unconfirmed": "托管槽位已连接，正在等待当前连接的就绪确认",
    "channel_offline": "设备执行通道未连接",
}


def heartbeat_liveness_window_sec(interval_sec: Any = None) -> float:
    """节点判离线的存活窗口：至少 45s，且不少于 3 个心跳周期。

    心跳可能因为设备探测、系统调度或网络抖动晚到一两拍；按 2 拍判定会在
    正常抖动下把在线节点误判离线。放宽到 3 拍后仍然能在一个心跳周期内恢复。
    """
    try:
        interval = float(interval_sec if interval_sec is not None else P.Registered.heartbeat_interval_sec)
    except (TypeError, ValueError):
        interval = 15.0
    if interval <= 0:
        interval = 15.0
    return max(HEARTBEAT_TIMEOUT_SEC, 3.0 * interval)


@dataclass
class NodeEventContext:
    """一条 S→N 框架事件。处理函数只读它，不自己解析载荷。"""

    node_id: str
    event: str
    sn: str
    detail: str
    params: dict[str, Any] = field(default_factory=dict)
    platform: str = ""


@dataclass
class NodeEventOutcome:
    """事件处理结果。

    `handled=False` 时调用方必须回 FAIL：不能一边丢弃一边回 PASS，
    否则 Scout 以为事件已被消费，Nexus 侧其实什么都没发生。
    """

    handled: bool = True
    reason: str = ""
    interrupted: list[str] = field(default_factory=list)
    inbound: dict[str, Any] | None = None
    device_update: P.DeviceManifest | None = field(default=None, repr=False)
    persist: Callable[[], None] | None = field(default=None, repr=False)


def _channel_connected(channels: Any) -> bool:
    from mino_nexus.core.platform_contract import channel_connected
    return isinstance(channels, dict) and any(channel_connected(v) for v in channels.values())


def _device_identity_valid(device: P.DeviceManifest, node_id: str, host_platform: str) -> bool:
    from mino_nexus.core.platform_contract import device_identity
    try:
        device_identity({k:v for k,v in asdict(device).items() if k!="os" or v},node_id=node_id,host={"os":host_platform})
        return True
    except ValueError: return False


_PLUGIN_CLASSES = frozenset({"cli", "mcp", "bot", "mail", "im"})
_SECRET_MARKERS = ("secret", "password", "token", "webhook")


def _plain_values(raw: Any) -> dict[str, str]:
    """非密钥字段可以进节点列表，页面要回显。密钥值一律丢掉。"""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in raw.items():
        name = str(key or "").strip()
        if not name or any(flag in name.lower() for flag in _SECRET_MARKERS):
            continue
        text = str(value or "").strip()
        if text:
            out[name] = text[:500]
    return out


def _secret_names(raw: Any) -> list[str]:
    """只留字段名，表示保险库里有这份密钥。"""
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        name = str(item or "").strip()
        # LangBot 平台字段形如 lark.app_secret，带「平台.」前缀，所以允许点号
        if name and len(name) <= 64 and name.replace("_", "").replace(".", "").isalnum():
            out.append(name)
    return out


def _plugin_status(raw: Any) -> dict[str, Any]:
    """渠道连接状态：只留连接与否、最近收消息的时间、一句错误。不含消息正文。"""
    if not isinstance(raw, dict):
        return {}
    try:
        last = int(raw.get("last_message_at") or 0)
    except (TypeError, ValueError):
        last = 0
    out = {
        "last_message_at": last,
        "error": str(raw.get("error") or "")[:200],
    }
    # CLI message channels carry enabled in status (LangBot uses platforms).
    # Preserve the typed fact used by assistant_gateway source validation.
    if isinstance(raw.get("enabled"), bool):
        out["enabled"] = raw["enabled"]
    if isinstance(raw.get("connected"), bool):
        out["connected"] = raw["connected"]
    if isinstance(raw.get("connection_verified"), bool):
        out["connection_verified"] = raw["connection_verified"]
    if raw.get("connection_source") in ("recent_message", "unconfirmed"):
        out["connection_source"] = raw["connection_source"]
    if raw.get("instance_id"):
        out["instance_id"] = str(raw["instance_id"])[:128]
    if isinstance(raw.get("authorized_sender_id"), str) and raw["authorized_sender_id"].startswith("ou_"):
        out["authorized_sender_id"] = raw["authorized_sender_id"][:128]
    if raw.get("account_id"):
        out["account_id"] = str(raw["account_id"])[:128]
    if "holding" in raw:
        out["holding"] = bool(raw.get("holding"))
    if raw.get("state"):
        out["state"] = str(raw["state"])[:16]
        out["healthy"] = bool(raw.get("healthy"))
        out["version"] = str(raw.get("version") or "")[:32]
        out["restarts"] = int(raw.get("restarts") or 0)
    return out


def _plugin_platforms(raw: Any) -> dict[str, Any]:
    """LangBot 各平台状态：只留开关、连接与否、最近收消息时间、一句错误。"""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for pid, st in raw.items():
        key = str(pid or "").strip()
        if not key or len(key) > 32 or not isinstance(st, dict):
            continue
        try:
            last = int(st.get("last_message_at") or 0)
        except (TypeError, ValueError):
            last = 0
        out[key] = {
            **_plugin_status(st),
            **({"enabled": st["enabled"]} if isinstance(st.get("enabled"), bool) else {}),
        }
    return out


def sanitize_plugins(raw: Any) -> list[dict[str, Any]] | None:
    """状态加非密钥明文。密钥值不进节点列表。"""
    if raw is None:
        return None
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        kind = str(row.get("class") or "").strip()
        pid = str(row.get("id") or "").strip()
        if kind not in _PLUGIN_CLASSES or not pid:
            continue
        item: dict[str, Any] = {
            "class": kind,
            "id": pid,
            "installed": bool(row.get("installed")),
            "configured": bool(row.get("configured")),
        }
        from mino_nexus.contract.plugin_capabilities import public_capabilities
        capabilities = public_capabilities(kind, pid, row.get('capabilities'))
        if capabilities is not None:
            item['capabilities'] = capabilities
        status = _plugin_status(row.get("status"))
        if kind == 'cli' and pid == 'meego' and type(row.get('attachment_upload_version')) is int and row['attachment_upload_version'] == 1:
            item['attachment_upload_version'] = 1
        for field, supported in (('design_read_version', kind == 'mcp' and pid == 'figma'),
                                 ('cli_knowledge_version', kind == 'cli' and pid in {'feishu', 'meego'})):
            if supported and type(row.get(field)) is int and row[field] == 1:
                item[field] = 1
        if status:
            item["status"] = status
        values = _plain_values(row.get("values"))
        secrets = _secret_names(row.get("saved_secrets"))
        if values:
            item["values"] = values
        if secrets:
            item["saved_secrets"] = secrets
        fields = []
        for field in row.get("fields") or []:
            if not isinstance(field, dict):
                continue
            key = str(field.get("key") or "").strip()
            if not key:
                continue
            fields.append({
                "key": key,
                "label": str(field.get("label") or key),
                "placeholder": str(field.get("placeholder") or ""),
                "secret": bool(field.get("secret")),
                "optional": bool(field.get("optional")),
                **({"type": str(field["type"])[:16]} if field.get("type") else {}),
                **({"group": str(field["group"])[:32]} if field.get("group") else {}),
            })
        if fields:
            item["fields"] = fields
        if row.get("label"):
            item["label"] = str(row.get("label"))
        groups = [
            {"id": str(g.get("id") or "")[:32], "label": str(g.get("label") or "")[:40]}
            for g in (row.get("groups") or []) if isinstance(g, dict) and g.get("id")
        ]
        if groups:
            item["groups"] = groups
        platforms = _plugin_platforms(row.get("platforms"))
        if platforms:
            item["platforms"] = platforms
        out.append(item)
    return out


def _public_plugin_job(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": str(raw.get("task_id") or ""),
        "active": bool(raw.get("active")),
        "stage": str(raw.get("stage") or ""),
        "label": str(raw.get("label") or ""),
        "percent": int(raw.get("percent") or 0),
        "class": str(raw.get("class") or ""),
        "id": str(raw.get("id") or ""),
        "bytes_received": int(raw.get("bytes_received") or 0),
        "bytes_total": int(raw.get("bytes_total") or 0),
        "error": str(raw.get("error") or ""),
    }


@dataclass
class NodeSession:
    node_id: str
    platform: str = ""
    arch: str = ""
    scout_version: str = ""
    executors: dict[str, P.ExecutorManifest] = field(default_factory=dict)
    devices: dict[str, P.DeviceManifest] = field(default_factory=dict)
    last_seen: float = field(default_factory=time.time)
    busy: bool = False
    active_runs: list[str] = field(default_factory=list)
    device_workload: list[P.DeviceWorkload] = field(default_factory=list)
    draining: bool = False
    slot_state_seq: int = 0
    slot_state_request: str = ""
    _shutting_down: bool = False
    slot_managed: bool = False
    slot_generation: int = 0
    host_instance_id: str = ""
    image_digest: str = ""
    pending_stale_sns: list[str] = field(default_factory=list)
    update_job: dict[str, Any] = field(default_factory=dict)
    hostname: str = ""
    studio_id: str = ""
    owner_user_id: str = ""
    host: dict[str, Any] = field(default_factory=dict)
    # None：这台 Scout 还没报插件状态。列表只含 class/id/installed/configured。
    plugins: Optional[list[dict[str, Any]]] = None
    plugins_ready: Optional[bool] = None
    tool_tasks_version: int = 0
    record_api_version: int = 0
    plugin_warning: str = ""
    runtime_environment: str = ""
    plugins_reported: threading.Event = field(default_factory=threading.Event, repr=False, compare=False)
    runtime_capabilities: Optional[list[dict[str, Any]]] = None
    node_connection_generation: str = ""
    scout_process_generation: str = ""
    capability_revision: str = ""
    execution_binding_version: int = 0
    binding_unavailable_reason: str = "execution_binding_unsupported"
    plugin_job: dict[str, Any] = field(default_factory=dict)
    # 发一条消息并等应答；由 websocket/node.py 注入
    send: Optional[Callable[..., Any]] = None

    @property
    def alive(self) -> bool:
        return (time.time() - self.last_seen) < heartbeat_liveness_window_sec()

    def available_executors(self) -> list[str]:
        return sorted(k for k, v in self.executors.items() if v.available)

    def provides(self) -> set[str]:
        """该节点所有可用 executor 提供的 abstract cap 全集。"""
        out: set[str] = set()
        for ex in self.executors.values():
            if ex.available:
                out.update(ex.provides or [])
        return out

    def connectivity_flags(self) -> dict[str, bool]:
        """喂给 catalog.registry.filter_capabilities。"""
        return {ex_id: True for ex_id in self.available_executors()}

    def brief(self) -> dict[str, Any]:
        from mino_nexus.core.platform_contract import registration_shadow
        platform_audit = registration_shadow(
            self.host, [asdict(device) for device in self.devices.values()], self.runtime_capabilities)
        platform_audit.update(mode="enforced", activated=True)
        return {
            "platform_contract_version": 1,
            "platform_contract_audit": platform_audit,
            "node_id": self.node_id,
            "scout_id": self.node_id,
            "platform": self.platform,
            "arch": self.arch,
            "hostname": self.hostname,
            "studio_id": self.studio_id,
            "owner_user_id": self.owner_user_id,
            "scout_version": self.scout_version,
            "alive": self.alive,
            "busy": self.busy,
            "draining": self.draining,
            "admission_blocker": new_work_blocker(self),
            "slot_managed": self.slot_managed,
            "slot_generation": self.slot_generation,
            "host_instance_id": self.host_instance_id,
            "image_digest": self.image_digest,
            "session_invalidation_pending": bool(self.pending_stale_sns),
            "active_runs": list(self.active_runs),
            "device_workload": [
                {
                    "sn": w.sn,
                    "run_id": w.run_id,
                    "step_idx": w.step_idx,
                    "capability_id": w.capability_id,
                    "lanes_total": w.lanes_total,
                    "lanes_free": w.lanes_free,
                    "lanes_quarantined": w.lanes_quarantined,
                }
                for w in (self.device_workload or [])
            ],
            "executors": {
                k: {"available": v.available, "provides": len(v.provides or []), "reason": v.reason}
                for k, v in sorted(self.executors.items())
            },
            "devices": sorted(self.devices),
            "device_count": len(self.devices),
            "last_seen": self.last_seen,
            "last_seen_ago_sec": round(time.time() - self.last_seen, 1),
            "update_job": dict(self.update_job or {}),
            "host": dict(self.host or {}),
            "plugins": None if self.plugins is None else [dict(row) for row in self.plugins],
            "plugins_ready": self.plugins_ready,
            "tool_tasks_version": self.tool_tasks_version,
            "plugin_warning": self.plugin_warning,
            "runtime_environment": self.runtime_environment,
            "plugin_job": dict(self.plugin_job or {}),
        }

    def persist_snapshot(self) -> None:
        persist_node(
            self.node_id,
            hostname=self.hostname,
            platform=self.platform,
            arch=self.arch,
            scout_version=self.scout_version,
            studio_id=self.studio_id,
            owner_user_id=self.owner_user_id,
            device_count=len(self.devices),
            last_seen=self.last_seen,
            host=dict(self.host or {}),
            slot_managed=self.slot_managed,
            slot_generation=self.slot_generation,
            host_instance_id=self.host_instance_id,
            image_digest=self.image_digest,
            pending_stale_sns=list(self.pending_stale_sns),
        )


class NodeRegistry:
    """进程内单例。Nexus 重启后等 Scout 重新 REGISTER 恢复（ARCHITECTURE.md §7）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._nodes: dict[str, NodeSession] = {}
        self._callback_locks = KeyedLocks()
        self._device_locks = tuple(threading.Lock() for _ in range(64))
        # sn -> node_id 归属
        self._owner: dict[str, str] = {}

    def _callback_lock(self, node_id):
        return self._callback_locks.get(node_id)

    @contextmanager
    def callback_scope(self, *, node_id, send, owner_user_id, connection_generation,
                       process_generation, revoked, deadline):
        def require_current():
            if revoked() or time.monotonic() >= deadline:
                raise PermissionError("callback_scope_expired")
            node = self._nodes.get(node_id)
            if (node is None or node.send != send or node.owner_user_id != owner_user_id
                    or node.node_connection_generation != connection_generation
                    or node.scout_process_generation != process_generation):
                raise PermissionError("callback_connection_retired")
        # Registration and a callback transaction use the same lock before any DB lock.
        lock = self._callback_lock(node_id)
        while True:
            require_current()
            if lock.acquire(timeout=min(0.05, max(0.0, deadline - time.monotonic()))):
                break
        try:
            require_current()
            yield
            require_current()
        finally:
            lock.release()

    # ---------------- 注册 ----------------

    def register(
        self,
        reg: P.Register,
        send: Callable[..., Any],
        *,
        owner_user_id: str = "",
    ) -> list[str]:
        _, warnings = self.register_connection(reg, send, owner_user_id=owner_user_id)
        return warnings

    def register_connection(
        self, reg: P.Register, send: Callable[..., Any], *, owner_user_id: str = "",
        on_replaced: Callable[[NodeSession], None] | None = None,
        can_publish: Callable[[], bool] | None = None,
    ) -> tuple[NodeSession, list[str]]:
        """Return the published generation, never a later registry lookup."""
        with self._callback_lock(reg.node_id):
            return self._register_connection(reg, send, owner_user_id, on_replaced, can_publish)

    def _register_connection(self, reg, send, owner_user_id, on_replaced, can_publish):
        """处理 REGISTER，返回要放进 REGISTERED.warnings 的提示。"""
        from mino_nexus.core.platform_contract import validate_platform_announcement
        validate_platform_announcement(reg)
        warnings: list[str] = []
        stored = stored_node(reg.node_id) or {}
        accepted_devices = [d for d in reg.devices if _device_identity_valid(d, reg.node_id, reg.host["os"])]
        if len(accepted_devices) != len(reg.devices):
            warnings.append("已拒绝与节点身份或宿主系统不匹配的设备槽")
        incoming = {d.sn for d in accepted_devices}
        with self._lock:
            prev = self._nodes.get(reg.node_id)
            if prev is not None:
                SLog.i(TAG, f"节点 {reg.node_id} 重新注册（覆盖上一次会话）")

            devices = {}
            if prev is not None:
                for sn, old in prev.devices.items():
                    if sn in devices:
                        continue
                    if self._owner.get(sn, reg.node_id) != reg.node_id:
                        continue
                    stale = replace(old, channels={ch: "disconnected" for ch in (old.channels or {})})
                    devices[sn] = stale

            studio_id = sanitize_id(getattr(reg, "studio_id", "") or "")
            hostname = str(getattr(reg, "hostname", "") or "").strip()
            owner = sanitize_id(owner_user_id)
            if prev is not None:
                studio_id = studio_id or prev.studio_id
                hostname = hostname or prev.hostname
                owner = owner or prev.owner_user_id
            studio_id = studio_id or sanitize_id(str(stored.get("studio_id") or ""))
            hostname = hostname or str(stored.get("hostname") or "").strip()
            owner = owner or sanitize_id(str(stored.get("owner_user_id") or ""))
            node_state = str(getattr(reg, "node_state", "") or "").strip().lower()
            slot_managed = bool(getattr(reg, "slot_managed", False))
            raw_slot_gen = getattr(reg, "slot_generation", 0)
            if isinstance(raw_slot_gen, bool) or not isinstance(raw_slot_gen, int) or raw_slot_gen < 0:
                raise PermissionError("slot_generation_invalid")
            slot_generation = int(raw_slot_gen)
            host_instance_id = str(getattr(reg, "host_instance_id", "") or "").strip()[:128]
            image_digest = str(getattr(reg, "image_digest", "") or "").strip()[:128]
            is_managed_slot = bool(
                slot_managed or (prev is not None and prev.slot_managed) or stored.get("slot_managed")
            )
            if is_managed_slot and not slot_managed:
                raise PermissionError("slot_managed_required")
            if type(reg.slot_managed) is not bool or (slot_managed != (slot_generation > 0)):
                raise PermissionError("slot_generation_invalid")
            if slot_managed and not host_instance_id:
                raise PermissionError("slot_host_instance_id_required")
            if slot_managed and node_state not in {"", "online", "draining"}:
                raise PermissionError("slot_node_state_invalid")
            prev_instance_id = (
                (prev.host_instance_id if prev is not None else "")
                or str(stored.get("host_instance_id") or "")
            )
            prev_generation = max(
                int(prev.slot_generation if prev is not None else 0),
                int(stored.get("slot_generation") or 0),
            )
            if prev_generation > 0:
                if slot_generation < prev_generation:
                    raise PermissionError("slot_generation_stale")
                if (
                    slot_generation == prev_generation
                    and prev_instance_id
                    and host_instance_id
                    and host_instance_id != prev_instance_id
                ):
                    raise PermissionError("slot_instance_conflict")
            effective_generation = max(slot_generation, prev_generation)
            instance_rotated = bool(
                is_managed_slot
                and host_instance_id
                and prev_instance_id
                and host_instance_id != prev_instance_id
            )
            carried_pending = set(
                str(s or "").strip()
                for s in ((prev.pending_stale_sns if prev is not None else None) or stored.get("pending_stale_sns") or [])
                if str(s or "").strip()
            )
        # The per-node callback lock keeps prev stable while SQLite is read.
        historical_sns = sns_for_node(reg.node_id) if instance_rotated else set()
        with self._lock:
            stale_sns = (
                sorted(carried_pending | (set(prev.devices) if prev is not None else set()) | incoming | historical_sns)
                if (instance_rotated or carried_pending)
                else []
            )
            session = NodeSession(
                node_id=reg.node_id,
                platform=reg.host["os"],
                arch=reg.arch,
                scout_version=reg.scout_version,
                record_api_version=_record_v1(reg.record_api_version),
                executors={e.id: e for e in reg.executors},
                devices=devices,
                draining=(node_state == "draining"),
                slot_managed=slot_managed,
                slot_generation=effective_generation,
                host_instance_id=host_instance_id,
                image_digest=image_digest,
                pending_stale_sns=list(stale_sns),
                send=send,
                hostname=hostname,
                studio_id=studio_id,
                owner_user_id=owner,
                host=dict(getattr(reg, "host", {}) or {}),
                plugins=sanitize_plugins(getattr(reg, "plugins", None)),
                tool_tasks_version=getattr(reg, "tool_tasks_version", 0) if getattr(reg, "tool_tasks_version", 0) in (1, 2) else 0,
                plugins_ready=getattr(reg, "plugins_ready", None) if type(getattr(reg, "plugins_ready", None)) is bool else None,
                plugin_warning=str(getattr(reg, "plugin_warning", "") or "")[:200] if getattr(reg, "plugins_ready", None) is False else "",
                runtime_environment=getattr(reg, "runtime_environment", "") if getattr(reg, "runtime_environment", "") in {"development", "production"} else "",
                runtime_capabilities=getattr(reg, "runtime_capabilities", None),
                node_connection_generation=uuid.uuid4().hex,
                scout_process_generation=reg.scout_process_generation,
            )
            self._update_binding_epoch(session, reg)
            if can_publish is not None and not can_publish():
                raise ConnectionError("registration_connection_closed")
        # Persist the epoch and outstanding invalidations before it becomes routable.
        # The per-node registration lock also serializes disconnects and heartbeats.
        if slot_managed:
            session.persist_snapshot()
        with self._lock:
            self._nodes[reg.node_id] = session
            if session.plugins:
                session.plugins_reported.set()
        if prev is not None and on_replaced is not None:
            on_replaced(prev)
        if stale_sns:
            try:
                from mino_nexus.resources.device_app_session_store import mark_sessions_stale_for_sns
                marked = mark_sessions_stale_for_sns(stale_sns, reason="slot_host_instance_changed")
                with self._lock:
                    session.pending_stale_sns = []
                SLog.i(TAG, f"逻辑槽位 {reg.node_id} 切换实例 {prev_instance_id} → {host_instance_id}，已标脏 {marked} 条机态会话")
            except Exception as exc:
                warnings.append("机态会话标脏暂未完成，已暂缓派单等待重试")
                SLog.w(TAG, f"逻辑槽位 {reg.node_id} 标脏机态会话失败（已阻塞新派单待重试）: {exc!r}")
        stale_incumbent = False
        for device in accepted_devices:
            stale_incumbent |= not self._place_device(session, device)
        session.persist_snapshot()
        if stale_incumbent:
            warnings.append("部分设备仍挂在其他节点，已忽略迟到的离线上报")

        avail = session.available_executors()
        SLog.i(
            TAG,
            f"REGISTER node={reg.node_id} scout=v{reg.scout_version} "
            f"executors={avail} devices={sorted(session.devices)}",
        )
        if not avail:
            warnings.append("该节点没有任何可用 executor，无法承接任务")
        return session, warnings



    def _record_device(self, session: NodeSession, device: P.DeviceManifest, *, status: str = "") -> None:
        owner_name = ""
        uid = session.owner_user_id
        if is_physical_platform(device.platform) and str(getattr(device, "device_kind", "") or "") != "virtual_slot":
            # 实体手机不归属账号；只落位置和硬件事实。虚拟槽位仍按节点账号隔离。
            uid = ""
        elif uid:
            try:
                from mino_nexus.platform import auth_store
                pub = auth_store.public_user_by_id(uid)
                if pub:
                    owner_name = str(pub.get("name") or pub.get("username") or "")
            except Exception:
                owner_name = ""
        remember_device(
            device.sn,
            platform=device.platform,
            model=device.model,
            scout_id=session.node_id,
            studio_id=session.studio_id,
            owner_user_id=uid,
            owner_name=owner_name,
            channels=dict(device.channels or {}),
            status=status,
            metadata={
                k: getattr(device, k)
                for k in ("os", "session_key", "session_generation", "desktop_state",
                          "blocked_reason", "capabilities", "readiness", "device_kind", "pool_tags")
            },
        )

    def _place_device(self, node: NodeSession, device: P.DeviceManifest) -> bool:
        """Serialize this SN's ownership projection without holding the registry lock over I/O."""
        sn, node_id = device.sn, node.node_id
        lock = self._device_locks[hash(sn) % len(self._device_locks)]
        with lock:
            return self._persist_placement(node, device, sn, node_id)

    def _persist_placement(self, node, device, sn, node_id):
        node_web_slot = bool(
            node.owner_user_id and is_node_web_slot(sn, device.platform, node_id)
        )
        persisted = get_device(sn) or {}
        with self._lock:
            prev = self._owner.get(sn)
            current = prev or str(persisted.get("current_scout_id") or "")
            if current and current != node_id and not _channel_connected(device.channels):
                previous = self._nodes.get(current)
                previous_device = previous.devices.get(sn) if previous is not None else None
                if (previous is not None and previous.alive and previous_device is not None
                        and _channel_connected(previous_device.channels)):
                    node.devices.pop(sn, None)
                    return False
        # The stripe keeps a later report for this SN from overtaking this commit.
        self._record_device(node, device)
        with self._lock:
            if prev and prev != node_id:
                other = self._nodes.get(prev)
                if other is not None:
                    other.devices.pop(sn, None)
            self._owner[sn] = node_id
            node.devices[sn] = device
        if prev and prev != node_id:
            SLog.i(TAG, f"设备 {sn} 当前位置 {prev} → {node_id}")
        previous_owner = str(persisted.get("owner_user_id") or "")
        if is_physical_platform(device.platform) and str(getattr(device, "device_kind", "") or "") != "virtual_slot" and previous_owner:
            SLog.i(TAG, f"实体设备不归属账号，已清除历史归属 sn={sn}")
        elif node.owner_user_id and previous_owner != node.owner_user_id:
            SLog.i(TAG, f"{'Web 槽位' if node_web_slot else '设备'} {sn} 归属随所在节点更新")
        return True

    def acknowledge_slot_state(self, node_id: str, params: dict) -> dict:
        from mino_nexus.core.callback_scope import current_connection
        binding = current_connection()
        if not binding or binding["node_id"] != node_id:
            raise PermissionError("slot_callback_connection_required")
        with callback_boundary(), self._lock:
            node = self._nodes.get(node_id)
            if (node is None or node._shutting_down
                    or node.node_connection_generation != binding["connection_generation"]
                    or params.get("node_connection_generation") != binding["connection_generation"]
                    or params.get("host_instance_id") != node.host_instance_id
                    or type(params.get("slot_generation")) is not int
                    or params["slot_generation"] != node.slot_generation):
                raise PermissionError("slot_callback_identity_mismatch")
            seq, state, request = (params.get(k) for k in ("state_seq", "node_state", "drain_request_id"))
            if (type(seq) is not int or not 0 < seq < 2**63 or state not in ("online", "draining")
                    or not isinstance(request, str) or len(request) > 160 or state == "draining" and not request):
                raise ValueError("slot_state_invalid")
            if seq < node.slot_state_seq or (seq == node.slot_state_seq and (
                    (state == "draining") != node.draining or request != node.slot_state_request)):
                raise ValueError("slot_state_stale")
            if state == "online" and node.draining and node.slot_state_request and request != node.slot_state_request:
                raise ValueError("slot_drain_request_mismatch")
            if state == "online" and node.pending_stale_sns:
                raise ValueError("slot_sessions_invalidation_pending")
            node.slot_state_seq, node.slot_state_request, node.draining = seq, request, state == "draining"
            return {"host_instance_id": node.host_instance_id, "slot_generation": node.slot_generation,
                    "node_state": state, "state_seq": seq, "drain_request_id": request,
                    "node_connection_generation": node.node_connection_generation}

    def heartbeat(self, hb: P.Heartbeat, *, send=None) -> None:
        with callback_boundary(), self._callback_lock(hb.node_id):
            with self._lock:
                from mino_nexus.core.callback_scope import require_callback_current
                require_callback_current()
                node = self._nodes.get(hb.node_id)
                if node is None:
                    SLog.w(TAG, f"收到未注册节点的心跳: {hb.node_id}")
                    return
                if send is not None and node.send != send:
                    return  # A retired connection cannot mutate its replacement.
                if hb.node_connection_generation and hb.node_connection_generation != node.node_connection_generation:
                    return
                from mino_nexus.core.platform_contract import validate_platform_announcement
                validate_platform_announcement(hb, fallback_host=node.host)
                if hb.host and hb.host.get("os") != node.host.get("os"):
                    raise ValueError("host_os_changed_requires_registration")
                if type(hb.executor_snapshot_version) is not int or hb.executor_snapshot_version != 1 or hb.executors is None:
                    raise ValueError("executor_snapshot_version_required")
                if (type(hb.slot_managed) is not bool or hb.slot_managed != node.slot_managed or type(hb.slot_generation) is not int
                        or hb.slot_generation != node.slot_generation
                        or node.slot_managed and hb.host_instance_id != node.host_instance_id):
                    raise ValueError("slot_identity_changed_requires_registration")
                node.last_seen = time.time()
                node.busy = hb.busy
                if not node.slot_state_seq and not node._shutting_down:
                    if hb.node_state in ("online", "draining"):
                        node.draining = hb.node_state == "draining"
                hb_digest = str(getattr(hb, "image_digest", "") or "").strip()[:128]
                if hb_digest:
                    node.image_digest = hb_digest
                pending_stale = list(node.pending_stale_sns)
                node.record_api_version = _record_v1(hb.record_api_version)
                node.active_runs = list(hb.active_runs or [])
                node.device_workload = list(hb.device_workload or [])
                node.executors = {executor.id: executor for executor in hb.executors}
                host = getattr(hb, "host", None)
                if isinstance(host, dict) and host:
                    node.host = dict(host)
                node.tool_tasks_version = getattr(hb, "tool_tasks_version", 0) if getattr(hb, "tool_tasks_version", 0) in (1, 2) else 0
                ready = getattr(hb, "plugins_ready", None)
                node.plugins_ready = ready if type(ready) is bool else None
                warning = getattr(hb, "plugin_warning", "")
                node.plugin_warning = str(warning or "")[:200] if ready is False else ""
                environment = getattr(hb, "runtime_environment", "")
                node.runtime_environment = environment if environment in {"development", "production"} else ""
                reported = getattr(hb, "plugins", None)
                if reported is not None:
                    node.plugins = sanitize_plugins(reported)
                    node.plugins_reported.set()
                caps = getattr(hb, "runtime_capabilities", None)
                if caps is not None:
                    node.runtime_capabilities = list(caps)
                self._update_binding_epoch(node, hb)
                ver = str(getattr(hb, "scout_version", "") or "").strip()
                if ver:
                    node.scout_version = ver
            for device in hb.device_delta or []:
                if not _device_identity_valid(device, hb.node_id, node.host.get("os", "")):
                    SLog.w(TAG, "拒绝心跳中与节点身份不匹配的设备槽")
                    continue
                self._place_device(node, device)
            if pending_stale:
                try:
                    from mino_nexus.resources.device_app_session_store import mark_sessions_stale_for_sns
                    marked = mark_sessions_stale_for_sns(pending_stale, reason="slot_host_instance_changed")
                    with self._lock:
                        if self._nodes.get(hb.node_id) is node:
                            node.pending_stale_sns = []
                    SLog.i(TAG, f"逻辑槽位 {hb.node_id} 重试标脏 {marked} 条机态会话成功，恢复可派单")
                except Exception as exc:
                    SLog.w(TAG, f"逻辑槽位 {hb.node_id} 重试标脏机态会话仍失败: {exc!r}")
            node.persist_snapshot()

    def _update_binding_epoch(self, node, announcement):
        from mino_nexus.core.capability_epoch import capability_revision
        node.execution_binding_version = 0
        node.capability_revision = ""
        reason = "execution_binding_unsupported"
        version = announcement.execution_binding_version
        if type(version) is int and version == 1:
            reason = "capability_snapshot_inconsistent"
            try:
                expected = capability_revision(list(node.executors.values()), node.runtime_capabilities)
                valid = (bool(node.scout_process_generation)
                    and announcement.scout_process_generation == node.scout_process_generation
                    and announcement.capability_revision == expected
                    and (not isinstance(announcement, P.Heartbeat)
                         or announcement.node_connection_generation == node.node_connection_generation
                         and (announcement.executors is None or announcement.executor_snapshot_version == 1)))
                if valid:
                    node.execution_binding_version = 1
                    node.capability_revision = expected
                    reason = ""
            except (ValueError, TypeError, KeyError):
                pass
        node.binding_unavailable_reason = reason

    def execution_snapshot(self, sn: str):
        """One connection/manifest view for the caller's authenticated binding input."""
        with self._lock:
            owner = self._owner.get(sn)
            node = self._nodes.get(owner) if owner else None
            device = node.devices.get(sn) if node else None
            if node is None or device is None:
                return None
            return deepcopy({"node_id": node.node_id, "owner_user_id": node.owner_user_id,
                "online": node.alive and node.send is not None, "device": asdict(device),
                "executors": [asdict(row) for row in node.executors.values()],
                "runtime_capabilities": node.runtime_capabilities,
                "node_connection_generation": node.node_connection_generation,
                "scout_process_generation": node.scout_process_generation,
                "capability_revision": node.capability_revision,
                "execution_binding_version": node.execution_binding_version,
                "binding_unavailable_reason": node.binding_unavailable_reason})

    def note_seen(self, node_id: str, *, send=None) -> None:
        """Update only this published connection; no DB or mutation lock on the receive pump."""
        node = self._nodes.get(str(node_id or "").strip())
        if node is not None and (send is None or node.send == send):
            node.last_seen = time.time()

    def note_host_mode(self, node_id: str, mode: str) -> None:
        """休眠/启动的回执先于下一次心跳。立刻改 mode，避免列表还显示旧状态。"""
        nid = str(node_id or "").strip()
        want = "asleep" if str(mode or "") == "asleep" else "running"
        with self._lock:
            node = self._nodes.get(nid)
            if node is None:
                return
            host = dict(node.host or {})
            host["mode"] = want
            if want == "asleep":
                host["inhibit"] = False
            node.host = host
            node.last_seen = time.time()

    def note_plugins(self, node_id: str, plugins: Any) -> None:
        nid = str(node_id or "").strip()
        with self._lock:
            node = self._nodes.get(nid)
            if node is None:
                return
            node.plugins = sanitize_plugins(plugins)
            node.plugins_reported.set()
            node.last_seen = time.time()

    def node_event(self, req: P.Execute, *, node_id: str = "") -> "NodeEventOutcome":
        """处理 S→N 框架 EXECUTE。

        事件名按 `_NODE_EVENT_HANDLERS` 查表分发，不再在这里堆 if/elif 链：
        新增 Scout 事件只需在表里登记一个处理函数，Nexus 不需要改判定逻辑。
        表里没有的事件返回 `handled=False`，调用方必须回 FAIL —— 以前这里静默
        丢弃却回 PASS，导致事件「收到了、丢掉了、还告诉 Scout 成功」。
        """
        params = dict(req.params or {})
        nid = str(node_id or params.get("node_id") or "").strip()
        cap = str(req.capability_id or "")
        event = cap.split(".", 1)[-1] if cap.startswith("node.") else cap
        ctx = NodeEventContext(
            node_id=nid,
            event=event,
            sn=str(req.sn or req.device_id or params.get("sn") or "").strip(),
            detail=str(params.get("detail") or ""),
            params=params,
            platform=str(req.platform or ""),
        )
        handler = _NODE_EVENT_HANDLERS.get(event)
        with callback_boundary(), self._callback_lock(nid):
            with self._lock:
                from mino_nexus.core.callback_scope import require_callback_current
                require_callback_current()
                node = self._nodes.get(nid)
                if node is None:
                    return NodeEventOutcome(handled=False, reason="node_unknown")
                outcome = handler(self, node, ctx) if handler is not None else NodeEventOutcome(
                    handled=False, reason=f"nexus 不认识事件 {event or cap}",
                )
            if outcome.device_update is not None:
                self._place_device(node, outcome.device_update)
            if outcome.persist is not None:
                outcome.persist()
            node.persist_snapshot()
        if event == "device_lost" and outcome.handled:
            # The callback/registry locks must not be held while taking the run lock.
            from mino_nexus.contract.runs import running_run_ids_for_sn

            interrupted = running_run_ids_for_sn(ctx.sn)
            with self._lock:
                device = node.devices.get(ctx.sn)
                still_lost = (self._nodes.get(nid) is node and self._owner.get(ctx.sn) == nid
                              and device is not None and not _channel_connected(device.channels))
            if still_lost:
                outcome.interrupted = list(interrupted)
        SLog.i(TAG, f"EXECUTE {cap} node={nid} sn={ctx.sn} {ctx.detail}")
        return outcome

    def disconnect(self, node_id: str, *, send: Callable[..., Any] | None = None) -> list[str]:
        """连接断了。**不清除设备归属** —— 否则 UI 上的设备会闪现闪灭
        （NODE_REGISTRY.md §2）。只把连通性标为不可用。

        返回断开时仍挂在该节点上的 run_id，调用方应立刻判失败，不要干等超时。
        """
        with self._callback_lock(node_id):
            with self._lock:
                current = self._nodes.get(node_id)
                if send is not None and current is not None and current.send != send:
                    return []
                node = self._nodes.pop(node_id, None)
                runs = list(node.active_runs) if node is not None else []
                devices = tuple(node.devices) if node is not None else ()
            if node is not None:
                node.persist_snapshot()
        if node is not None:
            from mino_nexus.contract.runs import running_run_ids_for_sns
            runs.extend(running_run_ids_for_sns(devices))
            if self.get_node(node_id) is not None:
                return []  # A fresh registration must not inherit old-socket interruption.
            runs = list(dict.fromkeys(runs))
            SLog.i(
                TAG,
                f"节点 {node_id} 断开，名下 {len(node.devices)} 台设备置为离线"
                + (f"，中断 {len(runs)} 条在途 run" if runs else ""),
            )
        return runs

    # ---------------- 查询 / 派单 ----------------

    def nodes(self) -> list[NodeSession]:
        with self._lock:
            return [n for n in self._nodes.values()]

    def get_node(self, node_id: str) -> Optional[NodeSession]:
        # Registration publishes a new object; identity rechecks fence stale snapshots.
        return self._nodes.get(node_id)

    def resolve_inflight(self, sn: str) -> tuple[Optional[NodeSession], str]:
        """已在途任务回调/收尾解析：允许 draining（排空中）节点，仍拒绝 offline 与 shutting_down。"""
        return self.resolve(sn, allow_draining=True)

    def resolve(self, sn: str, *, allow_draining: bool = False) -> tuple[Optional[NodeSession], str]:
        """sn → 该设备所在的活节点。

        返回 (session, 拒绝原因)。session 为 None 时原因非空且**必须说清是哪一种**
        —— 派单失败时立刻明说，不要静默排队（NODE_REGISTRY.md §4）。
        `allow_draining=True` 仅用于已在途任务的回调与收尾，新任务准入必须保持默认 False。
        """
        owner = self._owner.get(sn)
        if owner is None:
            known = sorted(self._owner.copy())
            return None, (
                f"设备 {sn} 未登记到任何节点"
                + (f"（已知设备：{known}）" if known else "（当前没有任何节点在线）")
            )
        node = self._nodes.get(owner)
        if node is None:
            return None, f"设备 {sn} 所属节点 {owner} 离线"
        if not node.alive:
            ago = round(time.time() - node.last_seen, 1)
            return None, f"设备 {sn} 所属节点 {owner} 心跳超时（{ago}s 未上报）"
        if node._shutting_down:
            return None, f"设备 {sn} 所属节点 {owner} 正在关闭"
        if not allow_draining:
            blocker = new_work_blocker(node)
            device = node.devices.get(sn)
            if not blocker and (device is None or not _channel_connected(device.channels)):
                blocker = "channel_offline"
            if blocker:
                return None, f"设备 {sn}: {ADMISSION_REASONS[blocker]}"
        if self._owner.get(sn) != owner or self._nodes.get(owner) is not node:
            return None, "设备所在节点正在变更"
        return node, ""

    def resolve_pool(
        self,
        pool_tags: list[str],
        *,
        platform: str = "",
        owner_user_id: str = "",
    ) -> list[dict[str, Any]]:
        """Find online, non-draining devices whose pool_tags satisfy all requested tags."""
        required = {str(t or "").strip() for t in (pool_tags or []) if str(t or "").strip()}
        want_plat = str(platform or "").strip().lower()
        want_owner = sanitize_id(owner_user_id)
        candidates: list[tuple[int, int, str, dict[str, Any]]] = []
        with self._lock:
            for sn, node_id in sorted(self._owner.items()):
                node = self._nodes.get(node_id)
                if node is None or not node.alive or new_work_blocker(node) or node.send is None:
                    continue
                d = node.devices.get(sn)
                if d is None or not _channel_connected(d.channels):
                    continue
                if want_plat and str(d.platform or "").lower() != want_plat:
                    continue
                is_virtual = str(getattr(d, "device_kind", "") or "") == "virtual_slot"
                if want_owner and (is_virtual or not is_physical_platform(d.platform)) and node.owner_user_id != want_owner:
                    continue
                tags = {str(t or "").strip() for t in (getattr(d, "pool_tags", None) or []) if str(t or "").strip()}
                if required and not required.issubset(tags):
                    continue
                active_on_sn = sum(1 for w in (node.device_workload or []) if w.sn == sn and w.run_id)
                candidates.append((
                    0 if active_on_sn == 0 else 1,
                    len(node.active_runs or []),
                    sn,
                    {
                        "sn": sn,
                        "node_id": node_id,
                        "platform": d.platform,
                        "device_kind": str(getattr(d, "device_kind", "") or ""),
                        "pool_tags": sorted(tags),
                        "slot_managed": bool(node.slot_managed),
                        "host_instance_id": node.host_instance_id,
                        "image_digest": node.image_digest,
                        "active_on_device": active_on_sn,
                    },
                ))
        candidates.sort(key=lambda item: (item[0], item[1], item[2]))
        return [item[3] for item in candidates]

    def devices(self) -> list[dict[str, Any]]:
        """给 UI / 调试接口用的设备清单。连通性来自 Scout 上报。"""
        out: list[dict[str, Any]] = []
        with self._lock:
            for sn, node_id in sorted(self._owner.items()):
                node = self._nodes.get(node_id)
                d = node.devices.get(sn) if node else None
                out.append(
                    {
                        "sn": sn,
                        "node_id": node_id,
                        "node_alive": bool(node and node.alive),
                        "admission_blocker": new_work_blocker(node) if node else "",
                        "node_draining": bool(node and node.draining),
                        "slot_managed": bool(node and node.slot_managed),
                        "slot_generation": int(node.slot_generation if node else 0),
                        "host_instance_id": str(node.host_instance_id if node else ""),
                        "image_digest": str(node.image_digest if node else ""),
                        "session_invalidation_pending": bool(node and node.pending_stale_sns),
                        "platform": d.platform if d else "",
                        "model": d.model if d else "",
                        "channels": dict(d.channels) if d else {},
                        "last_seen": node.last_seen if node else 0,
                        **({k: getattr(d, k) for k in ("os", "session_key", "session_generation", "desktop_state", "blocked_reason", "capabilities", "readiness", "device_kind", "pool_tags")} if d else {}),
                    }
                )
        return out


_registry: Optional[NodeRegistry] = None
_registry_lock = threading.Lock()


# ---------------- S→N 事件处理表 ----------------
# 每个处理函数只做「把这一个事件落到 node 上」。新增 Scout 事件 = 在这里加一行，
# 不再改 node_event 的判定逻辑，也不需要在多张白名单里同步登记。


def _ev_device_lost(reg: "NodeRegistry", node: "NodeSession", ctx: NodeEventContext) -> NodeEventOutcome:
    if not ctx.sn:
        return NodeEventOutcome(handled=False, reason="device_lost 缺少 sn")
    device = node.devices.get(ctx.sn)
    if device is None:
        return NodeEventOutcome(handled=False, reason=f"节点 {ctx.node_id} 名下没有设备 {ctx.sn}")
    for channel in device.channels:
        device.channels[channel] = "disconnected"
    return NodeEventOutcome()


def _ev_device_found(reg: "NodeRegistry", node: "NodeSession", ctx: NodeEventContext) -> NodeEventOutcome:
    if not ctx.sn:
        return NodeEventOutcome(handled=False, reason="device_found 缺少 sn")
    device = node.devices.get(ctx.sn) or P.DeviceManifest(sn=ctx.sn, platform=ctx.platform, channels={})
    if not _device_identity_valid(device, ctx.node_id, node.host.get("os", "")):
        return NodeEventOutcome(handled=False, reason="device_identity_invalid")
    return NodeEventOutcome(device_update=device)


def _ev_channel_changed(reg: "NodeRegistry", node: "NodeSession", ctx: NodeEventContext) -> NodeEventOutcome:
    """通道上下线。Scout 已经对比出变化才发这条，Nexus 只需把缓存对齐。

    以前的实现没有这个分支：事件进了白名单、回 PASS、然后被丢掉，
    只能等下一次心跳兜底。这里按 Scout 随事件带来的 channels 覆盖缓存。
    """
    if not ctx.sn:
        return NodeEventOutcome(handled=False, reason="channel_changed 缺少 sn")
    device = node.devices.get(ctx.sn)
    if device is None:
        return NodeEventOutcome(handled=False, reason=f"节点 {ctx.node_id} 名下没有设备 {ctx.sn}")
    raw = ctx.params.get("channels")
    if not isinstance(raw, dict) or not raw:
        # 没带明细时不能假装已收敛；让调用方回 FAIL，由心跳兜底。
        SLog.w(TAG, f"channel_changed 未带 channels 明细 node={ctx.node_id} sn={ctx.sn}")
        return NodeEventOutcome(handled=False, reason="channel_changed 缺少 channels 明细")
    device.channels = {str(k): str(v) for k, v in raw.items()}
    return NodeEventOutcome()


def _ev_shutting_down(reg: "NodeRegistry", node: "NodeSession", ctx: NodeEventContext) -> NodeEventOutcome:
    node._shutting_down = True
    node.draining = True
    node.busy = False
    interrupted = list(node.active_runs or [])
    node.active_runs = []
    return NodeEventOutcome(interrupted=interrupted)


def _ev_engine_crashed(reg: "NodeRegistry", node: "NodeSession", ctx: NodeEventContext) -> NodeEventOutcome:
    """执行引擎崩溃：在途 run 必须立刻判失败，不能等超时。"""
    node.busy = False
    SLog.e(TAG, f"节点 {ctx.node_id} 上报执行引擎崩溃：{ctx.detail[:200]}")
    return NodeEventOutcome(interrupted=list(node.active_runs or []))


def _ev_update_progress(reg: "NodeRegistry", node: "NodeSession", ctx: NodeEventContext) -> NodeEventOutcome:
    raw = ctx.params.get("progress")
    if isinstance(raw, dict):
        node.update_job = dict(raw)
    else:
        node.update_job = {
            "active": bool(ctx.params.get("active", True)),
            "stage": str(ctx.params.get("stage") or ""),
            "label": str(ctx.params.get("label") or ctx.detail),
            "percent": int(ctx.params.get("percent") or 0),
            "layer": str(ctx.params.get("layer") or ""),
            "error": str(ctx.params.get("error") or ""),
        }
    return NodeEventOutcome()


def _ev_plugin_progress(reg: "NodeRegistry", node: "NodeSession", ctx: NodeEventContext) -> NodeEventOutcome:
    raw = ctx.params.get("progress")
    if not isinstance(raw, dict):
        return NodeEventOutcome(handled=False, reason="plugin_progress 缺少 progress")
    node.plugin_job = _public_plugin_job(raw)
    from mino_nexus.resources.node_tools import note_progress

    owner, progress = node.owner_user_id, dict(node.plugin_job)
    return NodeEventOutcome(persist=lambda: note_progress(ctx.node_id, owner, progress))


def _ev_im_message(reg: "NodeRegistry", node: "NodeSession", ctx: NodeEventContext) -> NodeEventOutcome:
    return NodeEventOutcome(handled=True, reason="im_removed")


_NODE_EVENT_HANDLERS: dict[str, Callable[[NodeRegistry, NodeSession, NodeEventContext], NodeEventOutcome]] = {
    "device_lost": _ev_device_lost,
    "device_found": _ev_device_found,
    "channel_changed": _ev_channel_changed,
    "engine_crashed": _ev_engine_crashed,
    "shutting_down": _ev_shutting_down,
    "update_progress": _ev_update_progress,
    "plugin_progress": _ev_plugin_progress,
    "plugin_im_message": _ev_im_message,
    "plugin_wechat_message": _ev_im_message,
}


def register_node_event(name: str, handler: Callable[..., NodeEventOutcome]) -> None:
    """新事件从这里登记，协议白名单不再需要手工同步。"""
    key = str(name or "").strip()
    if not key:
        raise ValueError("事件名不能为空")
    _NODE_EVENT_HANDLERS[key] = handler


def known_node_events() -> tuple[str, ...]:
    return tuple(sorted(_NODE_EVENT_HANDLERS))


def get_registry() -> NodeRegistry:
    global _registry
    with _registry_lock:
        if _registry is None:
            _registry = NodeRegistry()
    return _registry
