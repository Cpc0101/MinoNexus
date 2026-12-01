"""mino-nexus 命令行。

    mino-nexus                      监听 :50104，并注册 mino.local
    mino-nexus --port 50104 --host 0.0.0.0

**无 Scout 也必须能起**（ARCHITECTURE.md §6）—— 设备相关接口会明确报"无可用执行节点"，
而不是整个后端起不来。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from mino_nexus.core.log import SLog

import mino_nexus.startup  # noqa: F401 — 装配根：注册启动种子（必须先于 ensure_db）

TAG = "CLI"


def _catalog_cli(argv: list[str]) -> int:
    import json

    ap = argparse.ArgumentParser(prog="mino-nexus catalog", description="能力目录导出与程序能力注册")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("export", help="把 catalog_entries 打成 JSON 到 stdout")
    sub.add_parser("register-program", help="按程序声明自动注册及升级系统能力")
    args = ap.parse_args(argv)

    from mino_nexus.core.database import SessionLocal, ensure_db
    from mino_nexus.models.catalog import CatalogEntry

    ensure_db()
    if args.cmd == "register-program":
        from mino_nexus.catalog.skill_channel import register_program_capabilities
        print(json.dumps(register_program_capabilities(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd != "export":
        return 1
    db = SessionLocal()
    try:
        rows = []
        for row in db.query(CatalogEntry).order_by(CatalogEntry.sort_order).all():
            payload = dict(row.payload_json or {})
            payload.pop("trigger_phrases", None)
            impls = payload.get("implementations")
            if isinstance(impls, list):
                cleaned = []
                for it in impls:
                    if not isinstance(it, dict):
                        continue
                    item = dict(it)
                    item.pop("cost", None)
                    item.pop("requires_caps", None)
                    cleaned.append(item)
                payload["implementations"] = cleaned
            rows.append({
                "kind": row.kind,
                "id": row.id,
                "display_name": row.display_name,
                "description": row.description,
                "enabled": bool(row.enabled),
                "lifecycle": row.lifecycle,
                "provider": row.provider,
                "owner": row.owner,
                "platforms": list(row.platforms_json or []),
                "visible_to": list(row.visible_to_json or []),
                "category": row.category,
                "sort_order": row.sort_order,
                "payload": payload,
            })
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    finally:
        db.close()
    return 0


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


def _session_cli(argv: list[str]) -> int:
    import json

    ap = argparse.ArgumentParser(prog="mino-nexus session", description="Session Log Harness")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_eval = sub.add_parser("eval", help="聚合 eval 指标")
    p_eval.add_argument("session_id")
    p_audit = sub.add_parser("audit", help="审计证据链")
    p_audit.add_argument("session_id")
    p_replay = sub.add_parser("replay-plan", help="Replay 计划 JSON")
    p_replay.add_argument("session_id")
    p_replay.add_argument("--turn", type=int, default=None)
    p_fork = sub.add_parser("fork-plan", help="Fork 计划 JSON")
    p_fork.add_argument("session_id")
    p_fork.add_argument("--from-turn", type=int, required=True)
    p_fork.add_argument("--provider", default="")
    p_harvest = sub.add_parser("harvest", help="批量 harvest eval")
    p_harvest.add_argument("--app-id", default="")
    p_harvest.add_argument("--limit", type=int, default=20)
    p_harvest.add_argument("--expect-status", default="")
    p_harvest.add_argument("--menu-must", action="append", default=[])
    args = ap.parse_args(argv)

    from mino_nexus.core.database import ensure_db

    ensure_db()

    if args.cmd == "eval":
        from mino_nexus.loop.observe.session_harness import project_eval

        print(json.dumps(project_eval(args.session_id), ensure_ascii=False, indent=2))
    elif args.cmd == "audit":
        from mino_nexus.loop.observe.session_harness import project_audit

        print(json.dumps(project_audit(args.session_id), ensure_ascii=False, indent=2))
    elif args.cmd == "replay-plan":
        from mino_nexus.loop.observe.session_harness import build_replay_plan

        print(json.dumps(build_replay_plan(args.session_id, up_to_turn=args.turn), ensure_ascii=False, indent=2))
    elif args.cmd == "fork-plan":
        from mino_nexus.loop.observe.session_harness import build_fork_plan

        print(json.dumps(
            build_fork_plan(
                args.session_id,
                from_turn=args.from_turn,
                overrides={"provider_id": args.provider} if args.provider else None,
            ),
            ensure_ascii=False,
            indent=2,
        ))
    elif args.cmd == "harvest":
        from mino_nexus.loop.observe.session_harness import harvest_sessions

        expect = {}
        if args.expect_status:
            expect["status"] = args.expect_status
        if args.menu_must:
            expect["tools_must_include"] = args.menu_must
        print(json.dumps(
            harvest_sessions(app_id=args.app_id, limit=args.limit, expect=expect or None),
            ensure_ascii=False,
            indent=2,
        ))
    return 0



def _nav_cli(argv: list[str]) -> int:
    """NavFSM 配置与校准。没有 Studio 时的等价入口（docs/专题/导航图谱.md §8.4、§8.5）。"""
    from mino_nexus.resources import project_store as ps
    from mino_nexus.navigation.atlas import nav_fsm_template as tpl
    import json

    ap = argparse.ArgumentParser(prog="mino-nexus nav", description="NavFSM 配置与真机校准")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_show = sub.add_parser("show", help="看一个 app 的配置与 runtime 可用性")
    p_show.add_argument("app_id")

    sub.add_parser("list", help="列出已配导航图的应用")

    p_tpl = sub.add_parser("template", help="产一份待校准骨架 JSON 到 stdout")
    p_tpl.add_argument("app_id")

    p_start = sub.add_parser("start", help="开一批 walkthrough")
    p_start.add_argument("app_id")
    p_start.add_argument("--account-id", required=True, help="**跑批将用的租号**，不是开发机账号（§11.4）")
    p_start.add_argument("--calibration-id", default="")

    p_step = sub.add_parser("step", help="记一步 walkthrough")
    p_step.add_argument("app_id")
    p_step.add_argument("calibration_id")
    p_step.add_argument("--step-key", required=True, help="如 W1 / W2")
    p_step.add_argument("--file", default="", help="hierarchy 文本文件；缺省从 stdin 读")
    p_step.add_argument("--run-id", default="")
    p_step.add_argument("--case-id", default="")
    p_step.add_argument("--turn-id", type=int, default=0)
    p_step.add_argument("--note", default="")

    p_fin = sub.add_parser("finish", help="收工并记结论")
    p_fin.add_argument("app_id")
    p_fin.add_argument("calibration_id")
    p_fin.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                       help="结论，如 --set follow_filled_detectable=id")

    p_cl = sub.add_parser("calibrations", help="列出某 app 的校准批次")
    p_cl.add_argument("app_id")

    p_ev = sub.add_parser("evidence", help="看一批证据（manifest + walkthrough）")
    p_ev.add_argument("app_id")
    p_ev.add_argument("calibration_id")
    p_ev.add_argument("--step", type=int, default=0, help="给了就只打这一步的 hierarchy 正文")

    p_ds = sub.add_parser("draft-save", help="把 JSON 文件存成待校准草稿")
    p_ds.add_argument("app_id")
    p_ds.add_argument("path")

    p_dp = sub.add_parser("draft-promote", help="草稿校验通过后写进库")
    p_dp.add_argument("app_id")

    p_m = sub.add_parser("metrics", help="按 app / run 聚合 nav 指标（§9）")
    p_m.add_argument("app_id")
    p_m.add_argument("--run-id", default="")
    p_m.add_argument("--limit", type=int, default=50)

    p_sem = sub.add_parser("semantics", help="审计/清理 case_flow 的动作页面名与误建控件")
    p_sem.add_argument("app_id")
    p_sem.add_argument("--project-id", default="")
    p_sem.add_argument("--apply", action="store_true", help="实际写入；缺省只 dry-run")

    args = ap.parse_args(argv)

    from mino_nexus.core.database import ensure_db
    from mino_nexus.navigation.atlas import nav_calibration_store as calib
    from mino_nexus.navigation.atlas import nav_fsm_store as store

    ensure_db()

    def dump(obj) -> int:
        print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))
        return 0

    if args.cmd == "show":
        raw = store.read_raw(args.app_id)
        if raw is None:
            print(f"app_id={args.app_id} 没有 nav_fsm 配置。先 `nav template {args.app_id}` 取骨架。")
            return 1
        _, reason = store.load_with_reason(args.app_id)
        return dump({**raw, "runtime_ready": not reason, "runtime_reason": reason})

    if args.cmd == "list":
        return dump(store.list_apps())

    if args.cmd == "template":
        from mino_nexus.navigation.atlas import nav_fsm_template as tpl
        from mino_nexus.resources import project_store as ps

        app = ps.find_app(args.app_id)
        return dump(tpl.build_template(args.app_id, project_id=str((app or {}).get("project_id") or "")))

    if args.cmd == "start":
        from mino_nexus.resources import project_store as ps

        app = ps.find_app(args.app_id)
        manifest = calib.start(
            args.app_id,
            project_id=str((app or {}).get("project_id") or ""),
            account_id=args.account_id,
            calibration_id=args.calibration_id,
        )
        SLog.i(TAG, f"walkthrough 开始：{manifest['calibration_id']}（顺序即语义，跳步补采无效）")
        return dump(manifest)

    if args.cmd == "step":
        text = Path(args.file).read_text(encoding="utf-8") if args.file else sys.stdin.read()
        return dump(calib.append_step(
            args.app_id, args.calibration_id,
            step_key=args.step_key, hierarchy_text=text,
            run_id=args.run_id, case_id=args.case_id, turn_id=args.turn_id, note=args.note,
        ))

    if args.cmd == "finish":
        conclusions: dict = {}
        for item in args.set:
            key, _, val = str(item).partition("=")
            if key:
                conclusions[key.strip()] = val.strip()
        return dump(calib.finish(args.app_id, args.calibration_id, conclusions=conclusions))

    if args.cmd == "calibrations":
        return dump(calib.list_calibrations(args.app_id))

    if args.cmd == "evidence":
        if args.step:
            print(calib.read_step(args.app_id, args.calibration_id, args.step))
            return 0
        row = calib.read(args.app_id, args.calibration_id)
        if row is None:
            print("没有这批证据")
            return 1
        return dump(row)

    if args.cmd == "draft-save":
        doc = json.loads(Path(args.path).read_text(encoding="utf-8"))
        calib.save_draft(args.app_id, doc)
        from mino_nexus.navigation.atlas import nav_fsm_template as tpl

        pending = tpl.pending_marks(doc)
        print(f"草稿已存。还差 {len(pending)} 个待校准字段" if pending else "草稿已存，且没有待校准字段")
        for row in pending[:20]:
            print("  -", row)
        return 0

    if args.cmd == "draft-promote":
        try:
            saved = calib.promote_draft(args.app_id, updated_by="cli")
        except store.NavFsmInvalid as exc:
            print(f"未写库：{exc}")
            return 1
        return dump({"app_id": saved["app_id"], "states": len(saved["states"]), "edges": len(saved["edges"])})

    if args.cmd == "semantics":
        app = ps.find_app(args.app_id)
        project_id = str(args.project_id or (app or {}).get("project_id") or "")
        from mino_nexus.casework import page_semantic_repair

        return dump(page_semantic_repair.repair(project_id, args.app_id, apply=bool(args.apply)))

    if args.cmd == "metrics":
        from mino_nexus.navigation.atlas.nav_telemetry import aggregate_app

        return dump(aggregate_app(args.app_id, run_id=args.run_id, limit=args.limit))

    return 1


def _migrate_cli(argv: list[str]) -> int:
    """Offline initialization; caller must stop writers and back up first."""
    import os

    ap = argparse.ArgumentParser(prog="mino-nexus migrate")
    ap.add_argument("--data-dir", required=True, help="Explicit offline data directory")
    args = ap.parse_args(argv)
    target = Path(args.data_dir).expanduser().resolve()
    if not args.data_dir.strip():
        ap.error("--data-dir must not be empty")
    os.environ["MINO_NEXUS_DEV_DATA_DIR" if not getattr(sys, "frozen", False) else "MINO_NEXUS_DATA_DIR"] = str(target)
    os.environ["MINO_NEXUS_MDNS"] = "0"
    # No paths/database/app import before configuration above.
    from mino_nexus.core.database import ensure_db
    try:
        ensure_db()
    except Exception as exc:
        SLog.e(TAG, f"offline initialization failed: {type(exc).__name__}")
        return 1
    SLog.i(TAG, "offline initialization complete (migration and bootstrap)")
    return 0


def _credential_cli(argv: list[str]) -> int:
    """检查或迁移测试账号凭据；迁移前自动做 SQLite 一致备份。"""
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

    # paths/database 必须在设置 data root 之后导入。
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
    if argv and argv[0] == "catalog":
        return _catalog_cli(argv[1:])
    if argv and argv[0] == "session":
        return _session_cli(argv[1:])
    if argv and argv[0] == "otp":
        return _otp_cli(argv[1:])
    if argv and argv[0] == "nav":
        return _nav_cli(argv[1:])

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

    # Validate environment markers and overlap before importing application/ORM.
    from mino_nexus.core.paths import get_app_data_dir
    get_app_data_dir()

    from mino_nexus.core.platform_runtime import file_lock
    try:
        with file_lock(get_app_data_dir() / ".nexus-server.lock", blocking=False):
            return _serve(args)
    except BlockingIOError:
        SLog.e(TAG, "另一个 Nexus 进程正在使用此数据目录，拒绝并发启动")
        return 1


def _serve(args) -> int:
    import uvicorn

    from mino_nexus.catalog import registry as catalog
    from mino_nexus.core.mdns import public_urls, set_bind

    set_bind(args.host, args.port)

    health = catalog.health_summary()
    errs = catalog.list_load_errors()
    SLog.i(TAG, f"能力目录: {health}")
    for e in errs:
        SLog.e(TAG, f"目录加载错误 {e.kind} {e.path}: {e.message}")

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
        SLog.i(TAG, f"  UI → {endpoints['ui_ws_url']}    Scout → {endpoints['node_ws_url']}")
    else:
        SLog.w(TAG, "未配置有效的 MINO_NEXUS_PUBLIC_URL，不提供推测的客户端入口")
    server = uvicorn.Server(uvicorn.Config("mino_nexus.app:app", host=args.host, port=args.port, log_level="warning"))
    server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
