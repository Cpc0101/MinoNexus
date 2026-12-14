from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from mino_nexus.casework import fabric_run_store as store
from mino_nexus.core.tls import ssl_context as _ssl_context
from mino_nexus.loop.fabric_params import TERMINAL, redact_text, release_account_lease
from mino_nexus.resources import artifact_store

logger = logging.getLogger(__name__)

_RESULT_MARKER = "MINO_RUNNER_RESULT_JSON:"
_FRAMEWORK_STATES = {
    "completed": "completed",
    "pass": "passed", "passed": "passed", "success": "passed", "succeeded": "passed",
    "fail": "failed", "failed": "failed", "failure": "failed", "error": "error",
    "timed_out": "timed_out", "timeout": "timed_out",
    "cancelled": "cancelled", "canceled": "cancelled",
}
_STATUS_BADGES = {
    "passed": ("通过", "green"),
    "failed": ("失败", "red"),
    "timed_out": ("超时", "orange"),
    "cancelled": ("已取消", "grey"),
}
_LARK_TIMEOUT_S = 8


def normalize_state(value) -> str:
    return value.strip().lower().replace("-", "_") if isinstance(value, str) else ""


def decode_receipt(raw: str | bytes, secret_values: str | list[str] | tuple[str, ...] = ()) -> dict | None:
    secrets_list = [secret_values] if isinstance(secret_values, str) else list(secret_values or ())
    try:
        receipt = json.loads(raw)
        if not isinstance(receipt, dict):
            return None
        if normalize_state(receipt.get("framework_status") or receipt.get("status")) in _FRAMEWORK_STATES:
            encoded = json.dumps(receipt, allow_nan=False)
            redacted = redact_text(encoded, secrets_list)
            return json.loads(redacted) if redacted != encoded else receipt
    except (ValueError, RecursionError):
        pass
    return None


def extract_receipt(
    run_id: str,
    job: dict,
    secret_values: str | list[str] | tuple[str, ...] = (),
) -> dict | None:
    inline = job.get("receipt")
    if isinstance(inline, dict):
        try:
            receipt = decode_receipt(json.dumps(inline, allow_nan=False), secret_values)
            if receipt:
                return receipt
        except (TypeError, ValueError):
            pass
    for key in ("stdout_tail", "stdout"):
        output = job.get(key)
        if not isinstance(output, str):
            continue
        for line in reversed(output.splitlines()):
            if line.startswith(_RESULT_MARKER):
                receipt = decode_receipt(line[len(_RESULT_MARKER):], secret_values)
                if receipt:
                    return receipt
                break
    for item in reversed(artifact_store.list_artifacts(run_id)):
        if (item["case_id"], item["name"], item["status"]) != ("_run", "_runner_result.json", "ready"):
            continue
        try:
            raw = artifact_store.read_artifact_bytes(run_id, item["artifact_id"])
            return decode_receipt(raw, secret_values)
        except (OSError, RuntimeError, ValueError):
            logger.warning("Cannot read runner receipt for %s", run_id)
            break
    return None


def build_terminal_update(
    run_id: str,
    job: dict,
    job_state: str,
    secret_values: str | list[str] | tuple[str, ...] = (),
) -> dict:
    secrets_list = [secret_values] if isinstance(secret_values, str) else list(secret_values or ())
    receipt = extract_receipt(run_id, job, secrets_list)
    framework = None
    if receipt is not None:
        framework = _FRAMEWORK_STATES.get(normalize_state(receipt.get("framework_status") or receipt.get("status")))
        reported = _FRAMEWORK_STATES.get(normalize_state(receipt.get("status")))
        if framework == "passed" and reported not in {None, "passed"}:
            framework = reported
        if framework == "passed" and any(receipt.get(key) is False for key in ("passed", "ok", "success")):
            framework = "failed"
    exit_code = job.get("exit_code")
    if job_state == "passed" and exit_code is not None and exit_code != 0:
        job_state = "failed"
    error = None
    if framework == "completed" and receipt is not None and job_state in {"passed", "failed"}:
        summary = receipt.get("summary") if isinstance(receipt.get("summary"), dict) else {}
        total = summary.get("total")
        passed = summary.get("passed")
        failed = summary.get("failed", 0)
        errors = summary.get("error", 0)
        skipped = summary.get("skipped", 0)
        all_passed = (
            isinstance(total, int) and total > 0
            and passed == total and failed == 0 and errors == 0 and skipped == 0
            and exit_code in (None, 0) and job_state == "passed"
        )
        if all_passed:
            job_state, error = "passed", None
        elif isinstance(total, int) and total == 0:
            job_state, error = "failed", "No test cases executed"
        elif isinstance(failed, int) and failed > 0 and errors == 0:
            job_state, error = "failed", None
        else:
            job_state = "failed"
            error = "Runner completed with non-passing or errored cases"
    elif job_state != "passed":
        detail = redact_text(str(job.get("error_message") or "").strip(), secrets_list)
        error = detail[:400] if detail else f"Fabric job {job_state}"
    elif framework is None:
        job_state, error = "failed", "Missing or invalid runner result receipt"
    elif framework != "passed":
        job_state = framework if framework in TERMINAL else "failed"
        error = f"Runner framework reported {framework}"
    return dict(
        status=job_state,
        framework_status=framework,
        error_message=error,
        summary=receipt.get("summary") if receipt is not None else None,
        result=receipt.get("result", receipt) if receipt is not None else None,
        finished_at=store.now(),
    )


def is_clean_terminal(run: dict) -> bool:
    return (
        run.get("status") == "passed"
        or (
            run.get("status") == "failed"
            and run.get("framework_status") in {"completed", "failed"}
            and not run.get("error_message")
        )
    )


def resolve_lark_webhook_config(user_id: str = "") -> tuple[str, str]:
    env_url = (os.environ.get("MINO_LARK_WEBHOOK_URL") or "").strip()
    env_secret = (os.environ.get("MINO_LARK_WEBHOOK_SECRET") or "").strip()
    if env_url:
        return env_url, env_secret
    try:
        from mino_nexus.assistant.connectors import plugins_store

        creds = plugins_store.resolve_lark_credentials(user_id=user_id)
        if not creds and user_id:
            creds = plugins_store.resolve_lark_credentials()
        webhook = str((creds or {}).get("webhook_url") or "").strip()
        if webhook:
            secret = str(
                (creds or {}).get("webhook_secret")
                or (creds or {}).get("secret")
                or env_secret
            ).strip()
            return webhook, secret
        cfg = plugins_store._merged_plugin_config("feishu", "")
        notify = cfg.get("notify") if isinstance(cfg.get("notify"), dict) else {}
        notify_secret = str(notify.get("webhook_secret") or notify.get("secret") or "").strip()
        bot_id = str(notify.get("bot_id") or "").strip()
        if bot_id:
            bot_creds = plugins_store.resolve_lark_credentials(bot_id=bot_id)
            webhook = str((bot_creds or {}).get("webhook_url") or "").strip()
            if webhook:
                secret = str(
                    (bot_creds or {}).get("webhook_secret")
                    or (bot_creds or {}).get("secret")
                    or notify_secret
                    or env_secret
                ).strip()
                return webhook, secret
        webhook = str(notify.get("webhook_url") or "").strip()
        if webhook:
            return webhook, notify_secret or env_secret
    except Exception:
        logger.debug("Could not resolve Feishu webhook config", exc_info=True)
    return "", ""


def resolve_lark_webhook_url(user_id: str = "") -> str:
    webhook_url, _ = resolve_lark_webhook_config(user_id)
    return webhook_url


def is_lark_configured(user_id: str = "") -> bool:
    return bool(resolve_lark_webhook_url(user_id))


def _short_repo(repo_url: str) -> str:
    text = str(repo_url or "").strip()
    parsed = urlsplit(text)
    path = parsed.path.strip("/") if parsed.scheme else text.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return path or text


def _duration_text(run: dict) -> str:
    try:
        start = datetime.fromisoformat(str(run.get("created_at") or ""))
        end = datetime.fromisoformat(str(run.get("finished_at") or store.now()))
        secs = max(0, int((end - start).total_seconds()))
    except (ValueError, TypeError):
        return "-"
    mins, rem = divmod(secs, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}h {mins}m {rem}s"
    if mins:
        return f"{mins}m {rem}s"
    return f"{rem}s"


def _summary_counts(run: dict) -> tuple[int, int, int]:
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
    if not summary and run.get("status") == "failed" and failed_total == 0:
        failed_total = total
    return passed, failed_total, total


def _workbench_run_url(run_id: str) -> str:
    from mino_nexus.core.public_endpoints import workbench_base

    base = workbench_base() or (os.environ.get("MINO_WORKBENCH_PUBLIC_URL") or "").strip().rstrip("/")
    if not base:
        return ""
    return f"{base}/testing/fabric/runs/{run_id}"


def build_lark_card(run: dict) -> dict:
    status = str(run.get("status") or "failed").strip().lower()
    badge, color = _STATUS_BADGES.get(status, (status or "未知", "grey"))
    short_sha = str(run.get("revision") or "")[:8]
    repo_label = _short_repo(str(run.get("repo_url") or ""))
    project_label = str(run.get("project_id") or "").strip()
    if project_label:
        try:
            from mino_nexus.resources import project_store

            proj = project_store.find_project(project_label)
            if proj and proj.get("name"):
                project_label = str(proj["name"])
        except Exception:
            pass
    repo_ref = f"{repo_label}@{short_sha}" if short_sha else repo_label
    target_line = f"{project_label} · `{repo_ref}`" if project_label else f"`{repo_ref}`"
    passed, failed, total = _summary_counts(run)
    duration = _duration_text(run)
    run_url = _workbench_run_url(str(run.get("run_id") or ""))

    lines = [
        f"**状态**：{badge}",
        f"**项目 / 仓库**：{target_line}",
        f"**平台 / 设备**：{run.get('platform') or '-'} / {run.get('device_id') or '-'}",
        f"**用例结果**：通过 {passed} / 失败 {failed} / 总计 {total}",
        f"**耗时**：{duration}",
    ]
    if run.get("error_message"):
        lines.append(f"**摘要**：{str(run['error_message'])[:200]}")
    if run_url:
        lines.append(f"[查看运行详情]({run_url})")

    elements: list[dict] = [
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
                "template": color,
                "title": {"tag": "plain_text", "content": f"Fabric 测试{badge} · {repo_ref}"},
            },
            "elements": elements,
        },
    }


def _resolve_urlopen():
    facade = sys.modules.get("mino_nexus.loop.fabric_dispatch")
    fn = getattr(facade, "urlopen", None)
    return fn if callable(fn) else urlopen


def send_lark_notification(run: dict, webhook_url: str, secret: str = "") -> None:
    try:
        parsed = urlsplit(webhook_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            logger.warning("Skipping Lark notification with invalid webhook URL for run %s", run.get("run_id"))
            return
        payload_doc = build_lark_card(run)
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
        kwargs = {"timeout": _LARK_TIMEOUT_S}
        if parsed.scheme == "https":
            kwargs["context"] = _ssl_context()
        opener = _resolve_urlopen()
        with opener(req, **kwargs) as resp:
            resp.read(1024)
    except Exception as exc:
        err = redact_text(f"{type(exc).__name__}: {exc}", (secret, webhook_url))
        logger.warning("Lark notification failed for Fabric run %s (%s)", run.get("run_id"), err)


def on_run_settled(run: dict | None, *, release_account: bool) -> None:
    if not run:
        return
    run_id = str(run.get("run_id") or "")
    project_id = str(run.get("project_id") or "").strip()

    if run.get("account_id") and project_id:
        if release_account:
            release_account_lease(project_id, run_id)
        else:
            logger.warning(
                "Holding account lease isolation for Fabric run %s (account=%s, status=%s)",
                run_id, run.get("account_id"), run.get("status"),
            )

    if project_id:
        try:
            store.record_case_results(project_id, run)
        except Exception:
            logger.warning("Case coverage writeback failed for Fabric run %s", run_id, exc_info=True)
        try:
            from mino_nexus.casework import requirement_board

            requirement_board.record_fabric_run_settlement(run)
        except Exception:
            logger.warning("Delivery board writeback failed for Fabric run %s", run_id, exc_info=True)

    try:
        from mino_nexus.loop import patrol_scheduler

        patrol_scheduler.on_patrol_run_settled(run)
    except Exception:
        logger.warning("Patrol settlement callback failed for Fabric run %s", run_id, exc_info=True)

    if run.get("notify_lark", True):
        try:
            webhook_url, webhook_secret = resolve_lark_webhook_config(str(run.get("owner_user_id") or ""))
            if webhook_url:
                threading.Thread(
                    target=send_lark_notification,
                    args=(dict(run), webhook_url, webhook_secret),
                    name=f"fabric-notify-{run_id}",
                    daemon=True,
                ).start()
        except Exception:
            logger.warning("Could not schedule Lark notification for Fabric run %s", run_id, exc_info=True)
