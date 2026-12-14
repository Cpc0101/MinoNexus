from __future__ import annotations

import os
from pathlib import Path


def get_app_data_dir() -> Path:
    from mino_nexus.core.runtime_mode import is_development
    development = is_development()
    home = Path.home()
    prod_default = home / ".mino" / "nexus"
    dev_default = home / ".mino-dev" / "nexus"
    variable = "MINO_NEXUS_DEV_DATA_DIR" if development else "MINO_NEXUS_DATA_DIR"
    default = dev_default if development else prod_default
    p = Path(os.environ.get(variable) or default).expanduser().resolve()
    forbidden = ([prod_default, home / ".mino-nexus", home / "Mino" / "nexus",
                  home / "Library" / "Application Support" / "Mino" / "nexus",
                  Path(os.environ.get("APPDATA") or home) / "MinoNexus"]
                 if development else [dev_default])
    for other in forbidden:
        other = other.resolve()
        if p == other or p in other.parents or other in p.parents:
            raise ValueError("开发与正式 Nexus 数据目录必须完全独立，不能相同或互相包含")
    p.mkdir(parents=True, exist_ok=True)
    marker = p / ".nexus-environment"
    expected = "development" if development else "production"
    try:
        with marker.open("x", encoding="utf-8") as stream:
            stream.write(expected)
    except FileExistsError:
        if marker.read_text(encoding="utf-8").strip() != expected:
            raise ValueError("Nexus 数据目录属于另一环境，禁止共用")
    return p


def data_dir() -> Path:
    return get_app_data_dir()


APP_DATA_DIR = str(get_app_data_dir())


def nav_calibration_dir(app_id: str, calibration_id: str = "") -> Path:
    base = data_dir() / "nav" / "calibration" / _safe_seg(app_id)
    return base / _safe_seg(calibration_id) if calibration_id else base


def nav_capture_dir(app_id: str, session_id: str = "") -> Path:
    base = data_dir() / "nav" / "capture" / _safe_seg(app_id)
    return base / _safe_seg(session_id) if session_id else base


def nav_candidates_dir(app_id: str, batch_id: str = "") -> Path:
    base = data_dir() / "nav" / "candidates" / _safe_seg(app_id)
    return base / f"{_safe_seg(batch_id)}.json" if batch_id else base


def _safe_seg(raw: str) -> str:
    seg = str(raw or "").strip().replace("\\", "/").split("/")[-1]
    seg = "".join(ch for ch in seg if ch.isalnum() or ch in "-_.")
    return "_" if seg in ("", ".", "..") else seg
