from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import time
from typing import Any, NoReturn
from urllib.parse import urlsplit
import urllib.request

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from mino_nexus.api.deps import current_session, require_project_read, require_project_write
from mino_nexus.casework import requirement_board
from mino_nexus.core.http_util import ok
from mino_nexus.core.public_endpoints import workbench_base
from mino_nexus.core.tls import ssl_context as _ssl_context
from mino_nexus.loop import fabric_settlement

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/delivery-board", tags=["DeliveryBoard"])

_LARK_TIMEOUT_S = 8
_VERDICT_CARD_STYLES = {
    "go": ("建议发布 (GO)", "green"),
    "conditional": ("有条件发布 (CONDITIONAL)", "orange"),
    "no_go": ("暂缓发布 (NO-GO)", "red"),
}


class BoardRequirementCreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    requirement_id: str = Field(default="", max_length=64)
    app_ids: list[str] = Field(default_factory=list, max_length=100)
    source_url: str = Field(default="", max_length=2000)
    cases_url: str = Field(default="", max_length=2000)
    owner: str = Field(default="", max_length=120)


class StageUpdateRequest(BaseModel):
    status: str | None = Field(default=None, max_length=32)
    owner: str | None = Field(default=None, max_length=120)
    note: str | None = Field(default=None, max_length=4000)
    verification_mode: str | None = Field(default=None, max_length=32)
    sub_state: dict[str, Any] | None = None
    evidence_run_id: str | None = Field(default=None, max_length=128)
    reject_handover: bool = False


class DeliveryEventCreateRequest(BaseModel):
    event_type: str = Field(default="note", max_length=32)
    summary: str = Field(min_length=1, max_length=4000)
    stage_key: str = Field(default="", max_length=32)
    actor_name: str = Field(default="", max_length=120)
    actor_role: str = Field(default="", max_length=64)
    source_ref: dict[str, Any] = Field(default_factory=dict)


class BugCreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    severity: str = Field(default="P2", max_length=16)
    status: str = Field(default="open", max_length=32)
    external_url: str = Field(default="", max_length=2000)
    source_message_id: str = Field(default="", max_length=200)
    verify_run_id: str = Field(default="", max_length=128)
    assignee: str = Field(default="", max_length=120)
    note: str = Field(default="", max_length=4000)


class BugUpdateRequest(BaseModel):
    title: str | None = Field(default=None, max_length=300)
    severity: str | None = Field(default=None, max_length=16)
    status: str | None = Field(default=None, max_length=32)
    external_url: str | None = Field(default=None, max_length=2000)
    verify_run_id: str | None = Field(default=None, max_length=128)
    assignee: str | None = Field(default=None, max_length=120)
    note: str | None = Field(default=None, max_length=4000)


class ReportGenerateRequest(BaseModel):
    verdict: str = Field(default="", max_length=32)
    summary_note: str = Field(default="", max_length=4000)
    residual_risks: list[str] = Field(default_factory=list, max_length=50)
    push_lark: bool = False


def _actor_label(sess: dict[str, Any]) -> str:
    return str(sess.get("name") or sess.get("username") or sess.get("email") or sess.get("user_id") or "").strip()


def _raise_domain_error(exc: Exception) -> NoReturn:
    if isinstance(exc, LookupError):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, ValueError):
        detail = str(exc)
        status_code = 409 if detail.endswith("_conflict") else 400
        raise HTTPException(status_code=status_code, detail=detail) from exc
    raise HTTPException(status_code=500, detail=str(exc)) from exc


def _report_public_url(report_id: str) -> str:
    base = workbench_base() or (os.environ.get("MINO_WORKBENCH_PUBLIC_URL") or "").strip().rstrip("/")
    if not base or not report_id:
        return ""
    return f"{base}/testing/delivery-board/reports/{report_id}"


def build_report_lark_card(report: dict[str, Any]) -> dict[str, Any]:
    verdict = str(report.get("verdict") or "go").strip().lower()
    verdict_label, color = _VERDICT_CARD_STYLES.get(verdict, (verdict, "blue"))
    version = int(report.get("version") or 1)
    snapshot = report.get("snapshot") if isinstance(report.get("snapshot"), dict) else {}
    req = snapshot.get("requirement") if isinstance(snapshot.get("requirement"), dict) else {}
    stages = snapshot.get("stages") if isinstance(snapshot.get("stages"), list) else []
    auto = snapshot.get("automation_summary") if isinstance(snapshot.get("automation_summary"), dict) else {}
    bugs = snapshot.get("bug_summary") if isinstance(snapshot.get("bug_summary"), dict) else {}

    req_title = str(req.get("title") or report.get("requirement_uid") or "需求").strip()
    req_id = str(req.get("id") or "").strip()
    done_stages = sum(1 for st in stages if isinstance(st, dict) and st.get("status") in {"passed", "skipped"})
    total_stages = len(stages) or len(requirement_board.DELIVERY_STAGES)
    reject_count = int(snapshot.get("handover_reject_count") or 0)

    lines = [
        f"**发布结论**：{verdict_label}",
        f"**需求**：{req_title}" + (f" (`{req_id}`)" if req_id else ""),
        f"**阶段进度**：已完成 {done_stages}/{total_stages} · 提测打回 {reject_count} 次",
        (
            f"**自动化执行**：共 {int(auto.get('total_runs') or 0)} 次"
            f"（断言通过 {int(auto.get('assertions_passed') or 0)} / "
            f"失败 {int(auto.get('assertions_failed') or 0)} / "
            f"总计 {int(auto.get('assertions_total') or 0)}）"
        ),
        (
            f"**缺陷收敛**：共 {int(bugs.get('total') or 0)} 个"
            f"（未闭环 {int(bugs.get('unresolved') or 0)} / "
            f"P0·P1 阻塞 {int(bugs.get('blocker_open') or 0)}）"
        ),
    ]
    summary_note = str(snapshot.get("summary_note") or "").strip()
    if summary_note:
        lines.append(f"**测试说明**：{summary_note[:300]}")
    risks = snapshot.get("residual_risks") if isinstance(snapshot.get("residual_risks"), list) else []
    if risks:
        risk_text = "；".join(str(r) for r in risks[:5])
        lines.append(f"**遗留风险**：{risk_text[:300]}")

    report_url = _report_public_url(str(report.get("id") or ""))
    elements: list[dict[str, Any]] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
    ]
    if report_url:
        elements.append({
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "查看完整测试报告"},
                    "type": "primary",
                    "url": report_url,
                },
            ],
        })

    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": color,
                "title": {
                    "tag": "plain_text",
                    "content": f"测试报告 v{version} · {verdict_label} · {req_title[:48]}",
                },
            },
            "elements": elements,
        },
    }


def _push_report_to_lark(report: dict[str, Any], user_id: str) -> tuple[bool, str]:
    try:
        webhook_url, secret = fabric_settlement.resolve_lark_webhook_config(user_id)
        if not webhook_url:
            return False, "lark_webhook_not_configured"
        parsed = urlsplit(webhook_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return False, "lark_webhook_url_invalid"

        payload_doc = build_report_lark_card(report)
        if secret:
            ts = str(int(time.time()))
            string_to_sign = f"{ts}\n{secret}".encode("utf-8")
            sign = base64.b64encode(hmac.new(string_to_sign, digestmod=hashlib.sha256).digest()).decode("ascii")
            payload_doc = {"timestamp": ts, "sign": sign, **payload_doc}

        body = json.dumps(payload_doc, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            webhook_url,
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        kwargs: dict[str, Any] = {"timeout": _LARK_TIMEOUT_S}
        if parsed.scheme == "https":
            kwargs["context"] = _ssl_context()
        with urllib.request.urlopen(req, **kwargs) as resp:
            resp.read(1024)
        requirement_board.mark_report_lark_pushed(str(report["id"]))
        return True, ""
    except Exception as exc:
        logger.warning("Failed to push delivery board report %s to Lark (%s)", report.get("id"), type(exc).__name__)
        return False, f"{type(exc).__name__}: {exc}"[:200]


@router.get("/projects/{project_id}")
def get_project_board(project_id: str, sess: dict[str, Any] = Depends(current_session)):
    require_project_read(project_id, sess)
    return ok(requirement_board.get_project_board(project_id))


@router.post("/projects/{project_id}/requirements")
def create_board_requirement(
    project_id: str,
    body: BoardRequirementCreateRequest,
    sess: dict[str, Any] = Depends(current_session),
):
    require_project_write(project_id, sess)
    try:
        result = requirement_board.create_board_requirement(
            project_id,
            title=body.title,
            requirement_id=body.requirement_id,
            app_ids=body.app_ids,
            source_url=body.source_url,
            cases_url=body.cases_url,
            owner=body.owner,
            actor=_actor_label(sess),
        )
    except (LookupError, ValueError) as exc:
        _raise_domain_error(exc)
    return ok(result)


@router.get("/projects/{project_id}/requirements/{requirement_uid}")
def get_requirement_detail(
    project_id: str,
    requirement_uid: str,
    sess: dict[str, Any] = Depends(current_session),
):
    require_project_read(project_id, sess)
    try:
        detail = requirement_board.get_requirement_detail(project_id, requirement_uid)
    except (LookupError, ValueError) as exc:
        _raise_domain_error(exc)
    return ok(detail)


@router.put("/projects/{project_id}/requirements/{requirement_uid}/stages/{stage_key}")
def update_requirement_stage(
    project_id: str,
    requirement_uid: str,
    stage_key: str,
    body: StageUpdateRequest,
    sess: dict[str, Any] = Depends(current_session),
):
    require_project_write(project_id, sess)
    try:
        result = requirement_board.update_stage(
            project_id,
            requirement_uid,
            stage_key,
            status=body.status,
            actor=_actor_label(sess),
            owner=body.owner,
            note=body.note,
            verification_mode=body.verification_mode,
            sub_state=body.sub_state,
            evidence_run_id=body.evidence_run_id,
            reject_handover=body.reject_handover,
        )
    except (LookupError, ValueError) as exc:
        _raise_domain_error(exc)
    return ok(result)


@router.post("/projects/{project_id}/requirements/{requirement_uid}/events")
def create_requirement_event(
    project_id: str,
    requirement_uid: str,
    body: DeliveryEventCreateRequest,
    sess: dict[str, Any] = Depends(current_session),
):
    require_project_write(project_id, sess)
    actor_name = body.actor_name.strip() or _actor_label(sess)
    try:
        event = requirement_board.append_event(
            project_id,
            requirement_uid,
            event_type=body.event_type,
            summary=body.summary,
            stage_key=body.stage_key,
            actor_name=actor_name,
            actor_role=body.actor_role,
            source_ref=body.source_ref,
        )
    except (LookupError, ValueError) as exc:
        _raise_domain_error(exc)
    return ok({"event": event})


@router.post("/projects/{project_id}/requirements/{requirement_uid}/bugs")
def create_requirement_bug(
    project_id: str,
    requirement_uid: str,
    body: BugCreateRequest,
    sess: dict[str, Any] = Depends(current_session),
):
    require_project_write(project_id, sess)
    try:
        result = requirement_board.create_bug(
            project_id,
            requirement_uid,
            title=body.title,
            severity=body.severity,
            status=body.status,
            external_url=body.external_url,
            source_message_id=body.source_message_id,
            verify_run_id=body.verify_run_id,
            assignee=body.assignee,
            note=body.note,
            actor=_actor_label(sess),
        )
    except (LookupError, ValueError) as exc:
        _raise_domain_error(exc)
    return ok(result)


@router.patch("/projects/{project_id}/requirements/{requirement_uid}/bugs/{bug_id}")
def update_requirement_bug(
    project_id: str,
    requirement_uid: str,
    bug_id: str,
    body: BugUpdateRequest,
    sess: dict[str, Any] = Depends(current_session),
):
    require_project_write(project_id, sess)
    try:
        result = requirement_board.update_bug(
            project_id,
            requirement_uid,
            bug_id,
            title=body.title,
            severity=body.severity,
            status=body.status,
            external_url=body.external_url,
            verify_run_id=body.verify_run_id,
            assignee=body.assignee,
            note=body.note,
            actor=_actor_label(sess),
        )
    except (LookupError, ValueError) as exc:
        _raise_domain_error(exc)
    return ok(result)


@router.post("/projects/{project_id}/requirements/{requirement_uid}/reports")
def generate_requirement_report(
    project_id: str,
    requirement_uid: str,
    body: ReportGenerateRequest,
    sess: dict[str, Any] = Depends(current_session),
):
    require_project_write(project_id, sess)
    try:
        report = requirement_board.generate_report(
            project_id,
            requirement_uid,
            actor=_actor_label(sess),
            verdict=body.verdict,
            summary_note=body.summary_note,
            residual_risks=body.residual_risks,
        )
    except (LookupError, ValueError) as exc:
        _raise_domain_error(exc)

    lark_push_error = ""
    if body.push_lark:
        pushed, err = _push_report_to_lark(report, str(sess.get("user_id") or ""))
        report["lark_pushed"] = pushed
        lark_push_error = err

    return ok({
        "report": report,
        "lark_pushed": bool(report["lark_pushed"]),
        "lark_push_error": lark_push_error,
    })


@router.get("/reports/{report_id}")
def get_requirement_report(
    report_id: str,
    sess: dict[str, Any] = Depends(current_session),
):
    report = requirement_board.get_report(report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")
    require_project_read(report["project_id"], sess)
    return ok({"report": report})
