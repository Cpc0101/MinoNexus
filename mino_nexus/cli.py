from __future__ import annotations

import argparse
import sys
from pathlib import Path

from mino_nexus.core.log import SLog

import mino_nexus.startup  # noqa: F401 — 装配根：注册启动种子（必须先于 ensure_db）

TAG = "CLI"


def _otp_cli(argv: list[str]) -> int:
    import json

    ap = argparse.ArgumentParser(prog="mino-nexus otp", description="统一取验证码")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("get", help="按账号取验证码；固定码优先，其次 Gmail，最后人工")
    p.add_argument("project_id")
    p.add_argument("account_id")
    p.add_argument("--user-id", default="", help="Gmail 插件归属用户；不填则不走 Gmail")
    p.add_argument("--app-id", required=True, help="账号所属应用；取码前校验生效应用范围")
    p.add_argument("--env-profile", default="")
    p.add_argument("--env-surface", default="")
    p.add_argument("--node-id", default="")
    p.add_argument("--sn", default="")
    p.add_argument("--since-ts", type=float, default=None)
    p.add_argument("--lookback-seconds", type=int, default=600)
    p.add_argument("--max-wait-ms", type=int, default=15000)
    p.add_argument("--poll-interval-ms", type=int, default=200)
    p.add_argument("--from-allowlist", action="append", default=[])
    p.add_argument("--subject-contains", default="")
    p.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    from mino_nexus.core.database import ensure_db

    ensure_db()
    from mino_nexus.resources.resource_view import account_otp

    data = account_otp(
        args.project_id, args.account_id,
        app_id=args.app_id, env_profile=args.env_profile, env_surface=args.env_surface,
        node_id=args.node_id, sn=args.sn, plugin_user_id=args.user_id,
        from_allowlist=args.from_allowlist or None,
        subject_contains=args.subject_contains,
    )
    if data is None:
        print("账号不存在", file=sys.stderr)
        return 2
    if data.get("source") == "gmail":
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.resources.gmail_otp import NodeUnavailable, OtpError, fetch_otp

        gmail = data.get("gmail") if isinstance(data.get("gmail"), dict) else {}
        try:
            with execution_user(str(args.user_id or "")):
                res = fetch_otp(
                    node_id=args.node_id,
                    to_address=str(data.get("recipient") or ""),
                    since_ts=args.since_ts,
                    lookback_seconds=args.lookback_seconds,
                    max_wait_ms=args.max_wait_ms,
                    poll_interval_ms=args.poll_interval_ms,
                    subject_contains=args.subject_contains or str(gmail.get("subject_contains") or ""),
                    from_allowlist=args.from_allowlist or list(gmail.get("from_allowlist") or []),
                )
        except (NodeUnavailable, OtpError) as exc:
            print(json.dumps({"ok": False, "error": exc.code, "message": exc.message}, ensure_ascii=False, indent=2), file=sys.stderr)
            return 2
        data["code"] = str(res.get("code") or "")
        data["source"] = "gmail"
        data["requires_human"] = False
        data["hint"] = "已从 Gmail 取到验证码"
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    elif data.get("code"):
        print(data["code"])
    else:
        print(data.get("hint") or "未取到验证码", file=sys.stderr)
    return 0 if data.get("code") else 2






def _migrate_cli(argv: list[str]) -> int:
    import os

    ap = argparse.ArgumentParser(prog="mino-nexus migrate")
    ap.add_argument("--data-dir", required=True, help="Explicit offline data directory")
    args = ap.parse_args(argv)
    target = Path(args.data_dir).expanduser().resolve()
    if not args.data_dir.strip():
        ap.error("--data-dir must not be empty")
    os.environ["MINO_NEXUS_DEV_DATA_DIR" if not getattr(sys, "frozen", False) else "MINO_NEXUS_DATA_DIR"] = str(target)
    os.environ["MINO_NEXUS_MDNS"] = "0"
    from mino_nexus.core.database import ensure_db
    try:
        ensure_db()
    except Exception as exc:
        SLog.e(TAG, f"offline initialization failed: {type(exc).__name__}")
        return 1
    SLog.i(TAG, "offline initialization complete (migration and bootstrap)")
    return 0


def _credential_cli(argv: list[str]) -> int:
    import json
    import os

    ap = argparse.ArgumentParser(prog="mino-nexus credential")
    sub = ap.add_subparsers(dest="cmd", required=True)
    status = sub.add_parser("status", help="统计密码/OTP 密文状态，不输出凭据")
    migrate = sub.add_parser("migrate", help="把历史明文凭据原地加密")
    for parser in (status, migrate):
        parser.add_argument("--data-dir", required=True, help="Explicit offline data directory")
        parser.add_argument(
            "--mode",
            choices=("development", "production"),
            default="development" if not getattr(sys, "frozen", False) else "production",
        )
    migrate.add_argument("--dry-run", action="store_true", help="只统计待迁移字段，不写库")
    args = ap.parse_args(argv)
    if not args.data_dir.strip():
        ap.error("--data-dir must not be empty")

    target = Path(args.data_dir).expanduser().resolve()
    os.environ["MINO_NEXUS_MODE"] = args.mode
    os.environ["MINO_NEXUS_DEV_DATA_DIR" if args.mode == "development" else "MINO_NEXUS_DATA_DIR"] = str(target)
    os.environ["MINO_NEXUS_MDNS"] = "0"

    from mino_nexus.core.paths import get_app_data_dir
    from mino_nexus.core.platform_runtime import file_lock

    data_root = get_app_data_dir()
    try:
        with file_lock(data_root / ".nexus-server.lock", blocking=False):
            from mino_nexus.core.database import ensure_db
            from mino_nexus.resources.credential_cipher import credential_encryption_status
            from mino_nexus.resources.credential_migration import (
                backup_sqlite_database,
                credential_database_status,
                migrate_plaintext_credentials,
            )

            encryption = credential_encryption_status()
            if args.cmd == "status":
                ensure_db()
                print(json.dumps({
                    "encryption": encryption,
                    "database": credential_database_status(),
                }, ensure_ascii=False, indent=2))
                return 0

            backup = None if args.dry_run else backup_sqlite_database(data_root)
            ensure_db()
            before = credential_database_status()
            result = migrate_plaintext_credentials(dry_run=args.dry_run)
            after = credential_database_status()
            print(json.dumps({
                "encryption": encryption,
                "backup": str(backup) if backup else "",
                "before": before,
                "result": result,
                "after": after,
            }, ensure_ascii=False, indent=2))
            return 0
    except BlockingIOError:
        print(json.dumps({"ok": False, "error": "server_running", "message": "请先停止 Nexus 再迁移凭据"}, ensure_ascii=False), file=sys.stderr)
        return 2
    except Exception as exc:
        from mino_nexus.resources.credential_cipher import CredentialCipherError
        if isinstance(exc, CredentialCipherError):
            print(json.dumps({"ok": False, "error": exc.code}, ensure_ascii=False), file=sys.stderr)
            return 2
        SLog.e(TAG, f"credential command failed: {type(exc).__name__}")
        print(json.dumps({"ok": False, "error": "credential_command_failed"}, ensure_ascii=False), file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "service":
        from mino_nexus.core.service_cli import main as service_main
        return service_main(argv[1:])
    if argv and argv[0] == "probe":
        from mino_nexus.assistant.maintenance_probe import main as probe_main
        return probe_main(argv[1:])
    if argv and argv[0] == "migrate":
        return _migrate_cli(argv[1:])
    if argv and argv[0] == "credential":
        return _credential_cli(argv[1:])
    if argv and argv[0] == "otp":
        return _otp_cli(argv[1:])

    ap = argparse.ArgumentParser(prog="mino-nexus", description="MinoNexus 服务端")
    ap.add_argument("--host", default=None, help="监听地址；局域网要 0.0.0.0 才能解析 mino.local")
    ap.add_argument("--port", type=int, default=None, help="监听端口（正式默认 50104）")
    ap.add_argument("--data-dir", help="Set data root before loading the application")
    from mino_nexus.core.runtime_mode import is_development
    ap.set_defaults(dev=is_development())
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dev", dest="dev", action="store_true", help="Local development: 50101 and isolated data")
    mode.add_argument("--prod", dest="dev", action="store_false", help="Production: 50104 and production data")
    ap.add_argument("--no-mdns", action="store_true", help="Disable mDNS advertisement")
    args = ap.parse_args(argv)
    if args.host is None:
        args.host = "127.0.0.1" if args.dev else "0.0.0.0"
    if args.dev and args.host not in {"127.0.0.1", "localhost", "::1"}:
        ap.error("source development must listen on localhost")
    if args.port is None:
        args.port = 50101 if args.dev else 50104
    if args.dev and args.port != 50101:
        ap.error("source development uses port 50101")

    import os
    os.environ["MINO_NEXUS_MODE"] = "development" if args.dev else "production"
    if not 1 <= args.port <= 65535:
        ap.error("port must be between 1 and 65535")
    raw_dir = args.data_dir or os.environ.get("MINO_NEXUS_DEV_DATA_DIR" if args.dev else "MINO_NEXUS_DATA_DIR", "")
    if args.dev and not raw_dir.strip():
        raw_dir = str(Path.home() / ".mino-dev" / "nexus")
    if args.data_dir is not None and not args.data_dir.strip():
        ap.error("--data-dir must not be empty")
    if raw_dir:
        target = Path(raw_dir).expanduser().resolve()
        home = Path.home()
        production_roots = [
            (home / ".mino" / "nexus").resolve(),
            (home / ".mino-nexus").resolve(),
            (home / "Mino" / "nexus").resolve(),
            (home / "Library/Application Support/Mino/nexus").resolve(),
            (Path(os.environ.get("APPDATA", home)) / "MinoNexus").resolve(),
        ]
        if args.dev and any(target == root or root in target.parents or target in root.parents for root in production_roots):
            ap.error("development data root must not overlap the default production root")
        os.environ["MINO_NEXUS_DEV_DATA_DIR" if args.dev else "MINO_NEXUS_DATA_DIR"] = str(target)
    if args.dev or args.no_mdns:
        os.environ["MINO_NEXUS_MDNS"] = "0"

    from mino_nexus.core.paths import get_app_data_dir
    get_app_data_dir()

    return _serve(args)


def _serve(args) -> int:
    import uvicorn

    from mino_nexus.core.mdns import public_urls, set_bind

    set_bind(args.host, args.port)

    try:
        import pypdf  # noqa: F401
    except ImportError:
        SLog.w(
            TAG,
            "文档库 PDF 不可用：当前 Python 未安装 pypdf，请在本环境执行 pip install -e . 后重启",
        )

    endpoints = public_urls(args.port)
    SLog.i(TAG, f"MinoNexus 内部监听 {args.host}:{args.port}")
    if endpoints["http_url"]:
        SLog.i(TAG, f"MinoNexus 对外 {endpoints['http_url']}")
        SLog.i(TAG, f"  UI → {endpoints['ui_ws_url']}")
    else:
        SLog.w(TAG, "未配置有效的 MINO_NEXUS_PUBLIC_URL，不提供推测的客户端入口")
    server = uvicorn.Server(uvicorn.Config("mino_nexus.app:app", host=args.host, port=args.port,
        log_level="warning", lifespan="on", timeout_graceful_shutdown=25))
    server.run()
    return 0 if server.started else 1


if __name__ == "__main__":
    sys.exit(main())
