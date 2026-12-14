from __future__ import annotations

from urllib.request import urlopen

from mino_nexus.loop import fabric_lifecycle, fabric_params, fabric_settlement
from mino_nexus.loop.fabric_lifecycle import (
    FabricReconciler,
    cancel_run,
    fetch_run_secrets,
    handle_job_callback,
    owned_run,
    reconciler_stats,
    recover_in_flight_runs,
    start_reconciler,
    start_run,
    stop_reconciler,
    verify_callback_signature,
)
from mino_nexus.loop.fabric_params import (
    ALLOWED_DESKTOP_DRIVERS,
    ALLOWED_PLATFORMS,
    CASE_PATTERN,
    FABRIC_PREFIX,
    REVISION_PATTERN,
    RUN_PATH,
    TERMINAL,
    RunConflict,
    acquire_account_lease,
    build_runner_argv,
    normalize_run_payload,
    redact_text,
    release_account_lease,
    validate_repo_url,
)
from mino_nexus.loop.fabric_settlement import (
    build_lark_card,
    build_terminal_update,
    decode_receipt,
    extract_receipt,
    is_clean_terminal,
    is_lark_configured,
    normalize_state,
    on_run_settled,
    resolve_lark_webhook_config,
    resolve_lark_webhook_url,
    send_lark_notification,
)


def project_defaults(project_id: str, app_id: str = "", user_id: str = "") -> dict:
    return fabric_params.project_defaults(
        project_id,
        app_id,
        user_id,
        lark_configured=fabric_settlement.is_lark_configured(user_id),
    )


__all__ = [
    "ALLOWED_DESKTOP_DRIVERS",
    "ALLOWED_PLATFORMS",
    "CASE_PATTERN",
    "FABRIC_PREFIX",
    "FabricReconciler",
    "REVISION_PATTERN",
    "RUN_PATH",
    "RunConflict",
    "TERMINAL",
    "acquire_account_lease",
    "build_lark_card",
    "build_runner_argv",
    "build_terminal_update",
    "cancel_run",
    "decode_receipt",
    "extract_receipt",
    "fabric_lifecycle",
    "fabric_params",
    "fabric_settlement",
    "fetch_run_secrets",
    "handle_job_callback",
    "is_clean_terminal",
    "is_lark_configured",
    "normalize_run_payload",
    "normalize_state",
    "on_run_settled",
    "owned_run",
    "project_defaults",
    "reconciler_stats",
    "recover_in_flight_runs",
    "redact_text",
    "release_account_lease",
    "resolve_lark_webhook_config",
    "resolve_lark_webhook_url",
    "send_lark_notification",
    "start_reconciler",
    "start_run",
    "stop_reconciler",
    "urlopen",
    "validate_repo_url",
    "verify_callback_signature",
]
