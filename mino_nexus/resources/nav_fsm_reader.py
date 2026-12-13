"""NavFSM 的共享读路径。原始草稿不校验，正式读取执行作用域与校准门禁。"""
from __future__ import annotations

from typing import Any, Optional

from mino_nexus.contract.nav_landmarks import drop_volatile_landmark_states
from mino_nexus.models.nav_fsm import NavFsm, NavFsmEdge, NavFsmState

CALIBRATE_MARK = "__CALIBRATE__"
DEFAULT_VERSION = "v1"
DRAFT_VERSION = "draft"


class NavFsmInvalid(ValueError):
    """配置不合法。PUT 侧转 422，seed 侧直接中止。"""


# ---------------- 校验 ----------------


def validate_nav_fsm(obj: Any, path: str = "") -> None:
    """递归查残留占位符（§10.5）。seed 草稿可以有，进 runtime 的不许有。"""
    if isinstance(obj, str):
        if CALIBRATE_MARK in obj:
            raise NavFsmInvalid(f"nav_fsm 未校准：{path or '<root>'} 仍是 {CALIBRATE_MARK}")
        return
    if isinstance(obj, dict):
        for key, val in obj.items():
            validate_nav_fsm(key, f"{path}.{key}" if path else str(key))
            validate_nav_fsm(val, f"{path}.{key}" if path else str(key))
        return
    if isinstance(obj, (list, tuple)):
        for i, val in enumerate(obj):
            validate_nav_fsm(val, f"{path}[{i}]")


# ---------------- 形状转换 ----------------


def _state_public(row: NavFsmState) -> dict[str, Any]:
    out = {
        "id": row.state_id or "",
        "kind": row.kind or "page",
        "identify": dict(row.identify or {}),
        "guards": dict(row.guards or {}),
        "wiki_ref": row.wiki_ref or "",
    }
    if int(getattr(row, "entry", 0) or 0):
        out["entry"] = True
    role = str(getattr(row, "role", "") or "").strip()
    if role:
        out["role"] = role
    meta = getattr(row, "meta", None)
    if isinstance(meta, dict) and meta:
        out["meta"] = {k: v for k, v in meta.items() if k not in {"knowledge_reviews", "knowledge_revision"}}
    return out


def _edge_public(row: NavFsmEdge) -> dict[str, Any]:
    return {
        "id": row.edge_id or "",
        "kind": row.kind or "nav",
        "from": row.from_state or "",
        "to": row.to_state or "",
        "guard": dict(row.guard or {}),
        "execute": dict(row.execute or {}),
        "effect_assert": dict(row.effect_assert or {}),
        "on_fail": dict(row.on_fail or {}),
        "scroll_into_view": dict(row.scroll_into_view or {}),
    }


def _doc_public(fsm: NavFsm, states: list[NavFsmState], edges: list[NavFsmEdge]) -> dict[str, Any]:
    return {
        "app_id": fsm.app_id or "",
        "project_id": fsm.project_id or "",
        "version": fsm.version or DEFAULT_VERSION,
        "meta": dict(fsm.meta or {}),
        "test_data": dict(fsm.test_data or {}),
        "updated_by": fsm.updated_by or "",
        "updated_at": int(fsm.updated_at or 0),
        "states": [_state_public(s) for s in states],
        "edges": [_edge_public(e) for e in edges],
    }


# ---------------- 读 ----------------


def read_raw(app_id: str, *, version: str = DEFAULT_VERSION) -> Optional[dict[str, Any]]:
    """原样读一行，**不做任何校验**。Studio 要能打开还带 `__CALIBRATE__` 的草稿去补录，
    所以编辑口不能用 `load()` —— 那是 runtime 门禁，草稿本来就该被它拒。"""
    aid = str(app_id or "").strip()
    if not aid:
        return None
    from mino_nexus.core.database import SessionLocal, ensure_db

    ensure_db()
    db = SessionLocal()
    try:
        fsm = (
            db.query(NavFsm)
            .filter(NavFsm.app_id == aid, NavFsm.version == (version or DEFAULT_VERSION))
            .one_or_none()
        )
        if fsm is None:
            return None
        states = db.query(NavFsmState).filter(NavFsmState.fsm_id == fsm.id).all()
        edges = db.query(NavFsmEdge).filter(NavFsmEdge.fsm_id == fsm.id).all()
        return _doc_public(fsm, states, edges)
    finally:
        db.close()


def load_with_reason(
    app_id: str,
    *,
    version: str = DEFAULT_VERSION,
    expected_account_id: str = "",
) -> tuple[Optional[dict[str, Any]], str]:
    """读一份可用配置。返回 `(doc, reason)`；`doc is None` 时 reason 说明为什么不可用。"""
    aid = str(app_id or "").strip()
    if not aid:
        return None, "app_id 为空"

    doc = read_raw(aid, version=version)
    if doc is None:
        return None, f"app_id={aid} 没有 nav_fsm 配置"

    # NavFSM 写入已停用；运行时仅过滤当前副本，不尝试回写噪声清理。
    doc, _ = drop_volatile_landmark_states(doc)
    reason = _scope_reason(doc, expected_account_id=expected_account_id)
    if reason:
        return None, reason
    try:
        validate_nav_fsm(doc)
    except NavFsmInvalid as exc:
        return None, str(exc)
    return doc, ""


def load(
    app_id: str,
    *,
    version: str = DEFAULT_VERSION,
    expected_account_id: str = "",
) -> Optional[dict[str, Any]]:
    doc, _ = load_with_reason(app_id, version=version, expected_account_id=expected_account_id)
    return doc


def account_scope_reason(doc: dict[str, Any], *, expected_account_id: str = "") -> str:
    """跑批租号 / project 与 nav_fsm 文档是否一致（§11.4）。"""
    return _scope_reason(doc, expected_account_id=expected_account_id)


def _scope_reason(doc: dict[str, Any], *, expected_account_id: str = "") -> str:
    """§11.4 三元绑定：project_id 对得上 apps、account_id 对得上跑批租号。"""
    aid = str(doc.get("app_id") or "")
    want_project = str(doc.get("project_id") or "").strip()
    try:
        from mino_nexus.resources import project_store as ps

        app = ps.find_app(aid)
    except Exception:  # noqa: BLE001 — 查不到项目表不该让跑批崩
        app = None
    if app is not None:
        actual = str(app.get("project_id") or "").strip()
        if want_project and actual and want_project != actual:
            return (
                f"nav_fsm.project_id={want_project} 与 apps.project_id={actual} 不一致，"
                "配置挂错了 app"
            )

    want_account = str(expected_account_id or "").strip()
    if not want_account:
        return ""
    calib = doc.get("meta") or {}
    calib = calib.get("hierarchy_calibration") if isinstance(calib, dict) else {}
    got = str((calib or {}).get("account_id") or "").strip()
    if got and got != want_account:
        return (
            f"校准账号 {got} 与本次租号 {want_account} 不一致："
            "hierarchy 是另一个账号采的，须重新 walkthrough 并重录配置（§11.4）"
        )
    return ""


def read_draft(app_id: str) -> Optional[dict[str, Any]]:
    return read_raw(app_id, version=DRAFT_VERSION)
