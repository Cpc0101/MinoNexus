from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import math
import os
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mino_nexus.casework import fabric_run_store, patrol_store
from mino_nexus.core.public_endpoints import nexus_base, workbench_base
from mino_nexus.core.tls import ssl_context as _ssl_context
from mino_nexus.loop import fabric_dispatch, fabric_params, fabric_settlement
from mino_nexus.resources import ccg_fabric

logger = logging.getLogger(__name__)

_LARK_TIMEOUT_S = 8
_OFFLINE_STATES = frozenset({"offline", "disconnected", "down", "unavailable"})
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_OFFSET_RE = re.compile(r"^([+-])(\d{2}):?(\d{2})$")


def _is_auto_pool_device(device_id: str) -> bool:
    cleaned = str(device_id or "").strip().lower()
    return (
        cleaned == "web-auto"
        or cleaned.endswith(":web-auto")
        or cleaned == "auto"
        or cleaned.endswith(":auto")
    )


def _default_public_base_url(explicit: str = "") -> str:
    if explicit and explicit.strip():
        return explicit.strip().rstrip("/")
    env_url = (os.environ.get("MINO_NEXUS_PUBLIC_URL") or os.environ.get("MINO_PUBLIC_URL") or "").strip()
    if env_url:
        return env_url.rstrip("/")
    base = nexus_base()
    return base.rstrip("/") if base else ""


def _workbench_run_url(run_id: str) -> str:
    rid = str(run_id or "").strip()
    if not rid:
        return ""
    base = workbench_base() or (os.environ.get("MINO_WORKBENCH_PUBLIC_URL") or "").strip().rstrip("/")
    if not base:
        return ""
    return f"{base}/testing/fabric/runs/{rid}"


def _parse_hhmm_minutes(raw: str) -> int | None:
    text = str(raw or "").strip()
    if not text:
        return None
    match = _HHMM_RE.fullmatch(text)
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if (0 <= hour <= 23 and 0 <= minute <= 59) or (hour == 24 and minute == 0):
        return hour * 60 + minute
    return None


def _resolve_tz(tz_name: str):
    cleaned = str(tz_name or "").strip()
    if not cleaned:
        return None
    if cleaned.upper() in {"UTC", "Z"}:
        return UTC
    match = _OFFSET_RE.fullmatch(cleaned)
    if match:
        sign = 1 if match.group(1) == "+" else -1
        delta = timedelta(hours=int(match.group(2)), minutes=int(match.group(3)))
        return timezone(sign * delta)
    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return None


def is_quiet_hours(alert_policy: dict[str, Any] | None, now_dt: datetime | None = None) -> bool:
    if not isinstance(alert_policy, dict):
        return False
    start_min = _parse_hhmm_minutes(str(alert_policy.get("quiet_hours_start") or ""))
    end_min = _parse_hhmm_minutes(str(alert_policy.get("quiet_hours_end") or ""))
    if start_min is None or end_min is None or start_min == end_min:
        return False
    ref = now_dt if now_dt is not None else datetime.now(UTC)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=UTC)
    tz_override = _resolve_tz(str(alert_policy.get("quiet_hours_tz") or alert_policy.get("timezone") or ""))
    local_dt = ref.astimezone(tz_override) if tz_override is not None else ref
    now_min = local_dt.hour * 60 + local_dt.minute
    if start_min < end_min:
        return start_min <= now_min < end_min
    return now_min >= start_min or now_min < end_min


def _probe_device_online(device_id: str) -> tuple[bool, str]:
    target = str(device_id or "").strip()
    if not target:
        return False, "No device_id configured in patrol run_template"
    if not ccg_fabric.is_configured():
        return False, "CCG Fabric is not configured"
    try:
        devices = ccg_fabric.list_devices()
    except Exception as exc:
        return False, f"CCG Fabric device probe failed: {exc}"
    for dev in devices:
        if not isinstance(dev, dict):
            continue
        candidates = {
            str(dev.get("device_id") or "").strip(),
            str(dev.get("id") or "").strip(),
            str(dev.get("sn") or "").strip(),
        }
        if target not in candidates:
            continue
        online_flag = dev.get("online", True)
        status_str = str(dev.get("status") or "").strip().lower()
        if bool(online_flag) and status_str not in _OFFLINE_STATES:
            return True, ""
        return False, f"Device {target} is currently offline"
    return False, f"Device {target} not found online in CCG Fabric"


def _summary_counts(run: dict[str, Any]) -> tuple[int, int, int]:
    summary = run.get("summary") if isinstance(run.get("summary"), dict) else {}
    cases = run.get("cases") if isinstance(run.get("cases"), list) else []
    passed = summary.get("passed") if isinstance(summary.get("passed"), int) else 0
    failed = summary.get("failed") if isinstance(summary.get("failed"), int) else 0
    errors = summary.get("error") if isinstance(summary.get("error"), int) else 0
    skipped = summary.get("skipped") if isinstance(summary.get("skipped"), int) else 0
    total = summary.get("total") if isinstance(summary.get("total"), int) else 0
    failed_total = failed + errors
    if total <= 0:
        total = max(len(cases), passed + failed_total + skipped)
    if not summary and str(run.get("status") or "").lower() == "failed" and failed_total == 0:
        failed_total = total
    return passed, failed_total, total


def _run_summary_text(run: dict[str, Any]) -> str:
    passed, failed, total = _summary_counts(run)
    parts: list[str] = []
    if total > 0:
        parts.append(f"passed={passed}, failed={failed}, total={total}")
    err = str(run.get("error_message") or "").strip()
    if err:
        parts.append(err[:300])
    if not parts:
        parts.append(f"Run settled with status={run.get('status') or 'unknown'}")
    return "; ".join(parts)


def build_patrol_infra_offline_card(
    schedule: dict[str, Any],
    *,
    device_id: str,
    platform: str,
    reason: str,
) -> dict[str, Any]:
    name = str(schedule.get("name") or schedule.get("id") or "Patrol")
    stage = str(schedule.get("stage_tag") or "patrol")
    lines = [
        "**告警类型**：基础设施 / 设备离线（非业务用例失败）",
        f"**巡检任务**：{name} (`{stage}`)",
        f"**平台 / 设备**：{platform or '-'} / {device_id or '-'}",
        f"**原因**：{str(reason or 'Device offline')[:300]}",
        "**说明**：本次未计入业务连续失败次数，请检查执行节点或设备连接状态。",
    ]
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "yellow",
                "title": {"tag": "plain_text", "content": f"7×24 巡检设备离线 · {name}"},
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
            ],
        },
    }


def build_patrol_failure_card(
    schedule: dict[str, Any],
    run: dict[str, Any],
    *,
    consecutive_failures: int,
    fail_threshold: int,
) -> dict[str, Any]:
    name = str(schedule.get("name") or schedule.get("id") or "Patrol")
    stage = str(schedule.get("stage_tag") or "patrol")
    run_id = str(run.get("run_id") or "")
    platform = str(run.get("platform") or (schedule.get("run_template") or {}).get("platform") or "-")
    device_id = str(run.get("device_id") or (schedule.get("run_template") or {}).get("device_id") or "-")
    passed, failed, total = _summary_counts(run)
    run_url = _workbench_run_url(run_id)
    lines = [
        f"**告警级别**：连续失败 {consecutive_failures} 次（告警阈值 {fail_threshold}）",
        f"**巡检任务**：{name} (`{stage}`)",
        f"**平台 / 设备**：{platform} / {device_id}",
        f"**运行 ID**：`{run_id}`",
        f"**用例结果**：通过 {passed} / 失败 {failed} / 总计 {total}",
    ]
    err = str(run.get("error_message") or "").strip()
    if err:
        lines.append(f"**摘要**：{err[:240]}")
    if run_url:
        lines.append(f"[查看运行详情]({run_url})")
    elements: list[dict[str, Any]] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
    ]
    if run_url:
        elements.append({
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "查看运行详情"},
                    "type": "danger",
                    "url": run_url,
                },
            ],
        })
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "red",
                "title": {"tag": "plain_text", "content": f"7×24 巡检失败告警 · {name}"},
            },
            "elements": elements,
        },
    }


def build_patrol_recovery_card(
    schedule: dict[str, Any],
    run: dict[str, Any],
    *,
    previous_failures: int,
) -> dict[str, Any]:
    name = str(schedule.get("name") or schedule.get("id") or "Patrol")
    stage = str(schedule.get("stage_tag") or "patrol")
    run_id = str(run.get("run_id") or "")
    platform = str(run.get("platform") or (schedule.get("run_template") or {}).get("platform") or "-")
    device_id = str(run.get("device_id") or (schedule.get("run_template") or {}).get("device_id") or "-")
    passed, failed, total = _summary_counts(run)
    run_url = _workbench_run_url(run_id)
    lines = [
        f"**状态**：已恢复通过（此前连续失败 {previous_failures} 次）",
        f"**巡检任务**：{name} (`{stage}`)",
        f"**平台 / 设备**：{platform} / {device_id}",
        f"**运行 ID**：`{run_id}`",
        f"**用例结果**：通过 {passed} / 失败 {failed} / 总计 {total}",
    ]
    if run_url:
        lines.append(f"[查看运行详情]({run_url})")
    elements: list[dict[str, Any]] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
    ]
    if run_url:
        elements.append({
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "查看运行详情"},
                    "type": "primary",
                    "url": run_url,
                },
            ],
        })
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "green",
                "title": {"tag": "plain_text", "content": f"7×24 巡检已恢复 · {name}"},
            },
            "elements": elements,
        },
    }


def resolve_patrol_webhook(alert_policy: dict[str, Any] | None, owner_user_id: str) -> tuple[str, str]:
    policy = alert_policy if isinstance(alert_policy, dict) else {}
    custom_url = str(policy.get("webhook_url") or "").strip()
    if custom_url:
        custom_secret = str(policy.get("webhook_secret") or policy.get("secret") or "").strip()
        return custom_url, custom_secret
    return fabric_settlement.resolve_lark_webhook_config(str(owner_user_id or ""))


def send_patrol_lark_card(card: dict[str, Any], webhook_url: str, secret: str = "") -> bool:
    try:
        parsed = urlsplit(str(webhook_url or "").strip())
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            logger.warning("Skipping patrol Lark alert with invalid webhook URL")
            return False
        payload_doc = dict(card)
        if secret:
            ts = str(int(time.time()))
            string_to_sign = f"{ts}\n{secret}".encode("utf-8")
            sign = base64.b64encode(hmac.new(string_to_sign, digestmod=hashlib.sha256).digest()).decode("ascii")
            payload_doc = {"timestamp": ts, "sign": sign, **payload_doc}
        body = json.dumps(payload_doc, ensure_ascii=False).encode("utf-8")
        req = Request(
            webhook_url,
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        kwargs: dict[str, Any] = {"timeout": _LARK_TIMEOUT_S}
        if parsed.scheme == "https":
            kwargs["context"] = _ssl_context()
        with urlopen(req, **kwargs) as resp:
            resp.read(1024)
        return True
    except Exception as exc:
        err = fabric_params.redact_text(f"{type(exc).__name__}: {exc}", (secret, webhook_url))
        logger.warning("Patrol Lark alert delivery failed (%s)", err)
        return False


def _dispatch_patrol_alert(
    alert_policy: dict[str, Any] | None,
    owner_user_id: str,
    card: dict[str, Any],
) -> bool:
    try:
        webhook_url, webhook_secret = resolve_patrol_webhook(alert_policy, owner_user_id)
        if not webhook_url:
            return False
        return send_patrol_lark_card(card, webhook_url, webhook_secret)
    except Exception:
        logger.warning("Patrol alert dispatch raised unexpected error", exc_info=True)
        return False


def trigger_schedule(
    schedule_id: str,
    *,
    trigger_source: str = "schedule",
    public_base_url: str = "",
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    sched = patrol_store.get_schedule(schedule_id)
    if sched is None:
        raise LookupError(f"Patrol schedule not found: {schedule_id}")

    now = now_dt if now_dt is not None else datetime.now(UTC)
    now_str = patrol_store.format_utc(now)
    template = dict(sched.get("run_template") or {})
    alert_policy = dict(sched.get("alert_policy") or {})

    # 1. Overlap Guard: prevent concurrent overlapping runs for the same schedule
    active_run_id = str(sched.get("active_run_id") or "").strip()
    if active_run_id:
        active_run = fabric_run_store.get_run(active_run_id)
        if active_run and str(active_run.get("status") or "").strip().lower() not in fabric_params.TERMINAL:
            summary = f"Previous patrol run still active ({active_run_id}, status={active_run.get('status')})"
            log = patrol_store.record_execution_log(
                schedule_id=schedule_id,
                project_id=sched["project_id"],
                run_id=active_run_id,
                trigger_source=trigger_source,
                status="skipped_overlap",
                summary=summary,
                alert_sent=False,
                created_at=now_str,
                finished_at=now_str,
            )
            updated_sched = patrol_store.update_schedule_runtime(
                schedule_id,
                last_status="skipped_overlap",
                last_triggered_at=now_str,
            )
            return {
                "dispatched": False,
                "status": "skipped_overlap",
                "reason": summary,
                "alert_sent": False,
                "run": None,
                "log": log,
                "schedule": updated_sched or sched,
            }

    # 2. Device Health Pre-Triage: distinguish infra/device offline from product failures
    device_id = str(template.get("device_id") or "").strip()
    platform = str(template.get("platform") or "").strip()
    skip_probe = bool(template.get("skip_device_probe"))
    if not skip_probe and not _is_auto_pool_device(device_id):
        online, offline_reason = _probe_device_online(device_id)
        if not online:
            notify_infra = bool(alert_policy.get("notify_infra_offline", True))
            quiet = is_quiet_hours(alert_policy, now)
            p0_bypass = bool(alert_policy.get("p0_bypass_quiet", False))
            alert_sent = False
            if notify_infra and (not quiet or p0_bypass):
                card = build_patrol_infra_offline_card(
                    sched,
                    device_id=device_id,
                    platform=platform,
                    reason=offline_reason,
                )
                alert_sent = _dispatch_patrol_alert(alert_policy, sched["owner_user_id"], card)
            updated_sched = patrol_store.update_schedule_runtime(
                schedule_id,
                active_run_id="",
                last_status="infra_offline",
                last_triggered_at=now_str,
            )
            log = patrol_store.record_execution_log(
                schedule_id=schedule_id,
                project_id=sched["project_id"],
                run_id="",
                trigger_source=trigger_source,
                status="infra_offline",
                summary=offline_reason,
                alert_sent=alert_sent,
                created_at=now_str,
                finished_at=now_str,
            )
            return {
                "dispatched": False,
                "status": "infra_offline",
                "reason": offline_reason,
                "alert_sent": alert_sent,
                "run": None,
                "log": log,
                "schedule": updated_sched or sched,
            }

    # 3. Dispatch FabricRun (patrol owns alerting, so disable generic per-run Lark card)
    run_payload = dict(template)
    run_payload.pop("skip_device_probe", None)
    template_base_url = str(run_payload.pop("public_base_url", "") or "").strip()
    run_payload["project_id"] = str(sched.get("project_id") or run_payload.get("project_id") or "").strip()
    if sched.get("requirement_uid"):
        run_payload["requirement_uid"] = str(sched["requirement_uid"]).strip()
    if sched.get("stage_tag"):
        run_payload["stage_tag"] = str(sched["stage_tag"]).strip()
    run_payload["client_request_id"] = f"patrol-{schedule_id}-{uuid4().hex[:12]}"
    run_payload["notify_lark"] = False

    resolved_base_url = _default_public_base_url(public_base_url or template_base_url)
    try:
        run = fabric_dispatch.start_run(sched["owner_user_id"], run_payload, resolved_base_url)
    except Exception as exc:
        err_msg = str(exc).strip()[:400] or type(exc).__name__
        logger.warning("Patrol dispatch failed for schedule %s: %s", schedule_id, err_msg)
        updated_sched = patrol_store.update_schedule_runtime(
            schedule_id,
            active_run_id="",
            last_status="failed",
            last_triggered_at=now_str,
        )
        log = patrol_store.record_execution_log(
            schedule_id=schedule_id,
            project_id=sched["project_id"],
            run_id="",
            trigger_source=trigger_source,
            status="error",
            summary=err_msg,
            alert_sent=False,
            created_at=now_str,
            finished_at=now_str,
        )
        return {
            "dispatched": False,
            "status": "error",
            "reason": err_msg,
            "alert_sent": False,
            "run": None,
            "log": log,
            "schedule": updated_sched or sched,
        }

    run_id = str(run.get("run_id") or "")
    run_is_terminal = str(run.get("status") or "").strip().lower() in fabric_params.TERMINAL
    updated_sched = patrol_store.update_schedule_runtime(
        schedule_id,
        active_run_id="" if run_is_terminal else run_id,
        last_run_id=run_id,
        last_status="running" if not run_is_terminal else str(run.get("status") or "failed"),
        last_triggered_at=now_str,
    )
    log = patrol_store.record_execution_log(
        schedule_id=schedule_id,
        project_id=sched["project_id"],
        run_id=run_id,
        trigger_source=trigger_source,
        status="dispatched",
        summary=f"Dispatched Fabric run {run_id}",
        alert_sent=False,
        created_at=now_str,
    )
    return {
        "dispatched": True,
        "status": "dispatched",
        "reason": "",
        "alert_sent": False,
        "run": run,
        "log": log,
        "schedule": updated_sched or sched,
    }


def _find_schedule_for_run(run: dict[str, Any]) -> dict[str, Any] | None:
    run_id = str(run.get("run_id") or "").strip()
    if run_id:
        sched = patrol_store.find_schedule_by_active_run(run_id)
        if sched is not None:
            return sched
        sched = patrol_store.find_schedule_by_run_log(run_id)
        if sched is not None:
            return sched
    client_req = str(run.get("client_request_id") or "").strip()
    if client_req.startswith("patrol-"):
        rest = client_req[len("patrol-"):]
        candidates = [rest.rsplit("-", 1)[0]] if "-" in rest else []
        candidates.append(rest)
        for candidate in candidates:
            sched = patrol_store.get_schedule(candidate)
            if sched is not None:
                return sched
    return None


def on_patrol_run_settled(
    run: dict[str, Any] | None,
    *,
    now_dt: datetime | None = None,
) -> dict[str, Any] | None:
    if not isinstance(run, dict):
        return None
    run_id = str(run.get("run_id") or "").strip()
    if not run_id:
        return None

    sched = _find_schedule_for_run(run)
    if sched is None:
        return None

    existing_log = patrol_store.get_execution_log_by_run(run_id)
    if (
        existing_log is not None
        and existing_log.get("status") in {"passed", "failed", "error"}
        and bool(existing_log.get("finished_at"))
    ):
        return None

    now = now_dt if now_dt is not None else datetime.now(UTC)
    finished_at = str(run.get("finished_at") or patrol_store.format_utc(now))
    run_status = str(run.get("status") or "").strip().lower()
    alert_policy = dict(sched.get("alert_policy") or {})
    prev_failures = int(sched.get("consecutive_failures") or 0)
    prev_alert_state = str(sched.get("alert_state") or "ok")
    summary = _run_summary_text(run)

    alert_sent = False
    alert_action = "none"

    if run_status == "passed":
        log_status = "passed"
        last_status = "passed"
        new_failures = 0
        new_alert_state = "ok"
        if prev_alert_state == "alerting" and bool(alert_policy.get("notify_recovery", True)):
            card = build_patrol_recovery_card(sched, run, previous_failures=prev_failures)
            alert_sent = _dispatch_patrol_alert(alert_policy, sched["owner_user_id"], card)
            alert_action = "recovery"
    elif run_status == "cancelled":
        log_status = "error"
        last_status = "idle"
        new_failures = prev_failures
        new_alert_state = prev_alert_state
        alert_action = "cancelled"
    else:
        log_status = "failed"
        last_status = "failed"
        new_failures = prev_failures + 1
        fail_threshold = max(1, int(alert_policy.get("fail_threshold") or 1))
        new_alert_state = prev_alert_state
        if new_failures >= fail_threshold:
            quiet = is_quiet_hours(alert_policy, now)
            p0_bypass = bool(alert_policy.get("p0_bypass_quiet", False))
            if quiet and not p0_bypass:
                alert_action = "suppressed_quiet_hours"
            else:
                card = build_patrol_failure_card(
                    sched,
                    run,
                    consecutive_failures=new_failures,
                    fail_threshold=fail_threshold,
                )
                alert_sent = _dispatch_patrol_alert(alert_policy, sched["owner_user_id"], card)
                new_alert_state = "alerting"
                alert_action = "failure_alert"
        else:
            alert_action = "suppressed_threshold"

    updated_sched = patrol_store.update_schedule_runtime(
        sched["id"],
        clear_active_run_if=run_id,
        last_run_id=run_id,
        last_status=last_status,
        consecutive_failures=new_failures,
        alert_state=new_alert_state,
    )
    updated_log = patrol_store.update_execution_log_by_run(
        run_id,
        status=log_status,
        summary=summary,
        alert_sent=alert_sent,
        finished_at=finished_at,
    )
    if updated_log is None:
        updated_log = patrol_store.record_execution_log(
            schedule_id=sched["id"],
            project_id=sched["project_id"],
            run_id=run_id,
            trigger_source="schedule",
            status=log_status,
            summary=summary,
            alert_sent=alert_sent,
            created_at=finished_at,
            finished_at=finished_at,
        )

    return {
        "schedule_id": sched["id"],
        "run_id": run_id,
        "status": log_status,
        "consecutive_failures": new_failures,
        "alert_state": new_alert_state,
        "alert_sent": alert_sent,
        "alert_action": alert_action,
        "schedule": updated_sched or sched,
        "log": updated_log,
    }


def run_due_schedules(
    *,
    now_dt: datetime | None = None,
    limit: int = 20,
    public_base_url: str = "",
) -> list[dict[str, Any]]:
    now = now_dt if now_dt is not None else datetime.now(UTC)
    now_str = patrol_store.format_utc(now)
    due = patrol_store.list_due_schedules(now_str, limit=limit)
    results: list[dict[str, Any]] = []
    for sched in due:
        sid = sched["id"]
        try:
            new_next = patrol_store.compute_next_run_at(
                now,
                interval_sec=int(sched.get("interval_sec") or 0),
                cron_expr=str(sched.get("cron_expr") or ""),
            )
            claimed = patrol_store.claim_schedule_tick(
                sid,
                str(sched.get("next_run_at") or ""),
                new_next,
                now_str,
            )
            if not claimed:
                continue
            outcome = trigger_schedule(
                sid,
                trigger_source="schedule",
                public_base_url=public_base_url,
                now_dt=now,
            )
            results.append(outcome)
        except Exception:
            logger.exception("Patrol scheduler failed processing due schedule %s", sid)
    return results


class _PatrolDaemon:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._poll_interval = 15.0
        self._ticks = 0
        self._last_tick_at = ""
        self._last_error = ""

    def start(self, poll_interval: float = 15.0) -> None:
        interval = float(poll_interval)
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("poll_interval must be a positive finite number")
        with self._lock:
            self._poll_interval = max(0.05, interval)
            if self._thread is not None and self._thread.is_alive() and not self._stop.is_set():
                self._wake.set()
                return
            stop_evt = threading.Event()
            wake_evt = threading.Event()
            self._stop = stop_evt
            self._wake = wake_evt
            thread = threading.Thread(
                target=self._run_loop,
                args=(stop_evt, wake_evt),
                name="patrol-scheduler",
                daemon=True,
            )
            self._thread = thread
            thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        with self._lock:
            self._stop.set()
            self._wake.set()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        with self._lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None

    def stats(self) -> dict[str, Any]:
        with self._lock:
            alive = bool(self._thread and self._thread.is_alive())
            return {
                "running": alive and not self._stop.is_set(),
                "thread_alive": alive,
                "poll_interval": self._poll_interval,
                "ticks": self._ticks,
                "last_tick_at": self._last_tick_at,
                "last_error": self._last_error,
            }

    def _run_loop(self, stop_evt: threading.Event, wake_evt: threading.Event) -> None:
        try:
            while True:
                with self._lock:
                    if stop_evt.is_set():
                        return
                try:
                    run_due_schedules()
                    err = ""
                except Exception as exc:
                    err = f"{type(exc).__name__}: {exc}"
                    logger.exception("Patrol daemon tick failed")
                with self._lock:
                    self._ticks += 1
                    self._last_tick_at = patrol_store.now_iso()
                    self._last_error = err
                    if stop_evt.is_set():
                        return
                    wake_evt.clear()
                    interval = self._poll_interval
                wake_evt.wait(timeout=interval)
        finally:
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None


_daemon = _PatrolDaemon()


def start_patrol_scheduler(poll_interval: float = 15.0) -> None:
    _daemon.start(poll_interval=poll_interval)


def stop_patrol_scheduler(timeout: float = 3.0) -> None:
    _daemon.stop(timeout=timeout)


def patrol_scheduler_stats() -> dict[str, Any]:
    return _daemon.stats()
