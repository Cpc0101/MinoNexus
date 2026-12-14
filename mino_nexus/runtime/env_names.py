from __future__ import annotations


_CANON = {
    "test": "test",
    "testing": "test",
    "qa": "test",
    "dev": "dev",
    "pre": "pre",
    "staging": "pre",
    "stg": "pre",
    "prod": "prod",
    "production": "prod",
    "live": "prod",
    "测试": "test",
    "开发": "dev",
    "预发": "pre",
    "正式": "prod",
    "生产": "prod",
}


def canon_run_env(raw: str) -> str:
    s = str(raw or "").strip()
    if not s or s.lower() == "unknown":
        return ""
    return _CANON.get(s.lower(), _CANON.get(s, s.lower() if s.lower() in _CANON.values() else ""))


def env_matches(observed: str, wanted: str) -> bool:
    a, b = canon_run_env(observed), canon_run_env(wanted)
    return bool(a and b and a == b)

