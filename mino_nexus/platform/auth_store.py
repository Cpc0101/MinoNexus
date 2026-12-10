"""账号。形状对齐 Console / Studio 的 `/auth/*`，落 users / sessions 表。"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import time
from contextlib import contextmanager
from typing import Any, Optional

from sqlalchemy import delete, literal_column, select, text
from sqlalchemy.exc import IntegrityError

from mino_nexus.core.database import session_scope
from mino_nexus.core.log import SLog
from mino_nexus.models.auth import AuthSession, AuthState, User

TAG = "Auth"

_ALG = "pbkdf2_sha256"
_ITER = 210000
_SESSION_TTL = 30 * 24 * 3600
_MAX_SESSIONS_PER_USER = 16
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_USER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{1,31}$")
_DISPOSABLE = {
    "mailinator.com", "tempmail.com", "10minutemail.com", "guerrillamail.com",
    "trashmail.com", "yopmail.com", "temp-mail.org", "sharklasers.com",
}
_CODE_TTL = 600
_SEND_COOLDOWN = 60
_MAX_SEND_HOUR = 5
_MAX_ATTEMPTS = 5
# 账号角色只有两种：管理员可进 Console；用户仅 Studio。
_ROLES = ("admin", "user")
_ROLE_ALIASES = {
    "platform_admin": "admin",
    "org_admin": "admin",
    "qa_lead": "user",
    "operator": "user",
    "viewer": "user",
}


def normalize_role(role: str = "") -> str:
    raw = str(role or "").strip()
    mapped = _ROLE_ALIASES.get(raw, raw)
    return mapped if mapped in _ROLES else "user"


def is_admin_role(role: str = "") -> bool:
    return normalize_role(role) == "admin"


def _now() -> int:
    return int(time.time())


def _hash_password(password: str, salt: str = "") -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), _ITER)
    return f"{_ALG}${_ITER}${salt}${dk.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    try:
        _alg, it, salt, hx = str(stored or "").split("$", 3)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), int(it))
        return hmac.compare_digest(dk.hex(), hx)
    except Exception:
        return False


@contextmanager
def _auth_read():
    from mino_nexus.core.database import SessionLocal, ensure_db

    ensure_db()
    with SessionLocal() as db:
        yield db


@contextmanager
def _auth_write():
    # SQLite reads do not begin a writer transaction by default.
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        yield db


def _user_view(row: User) -> dict[str, Any]:
    return dict(row.extra or {}) or {
        "user_id": row.user_id, "username": row.username, "email": row.email or "",
        "name": row.name, "role": row.role, "password_hash": row.password_hash,
    }


def _state(db):
    row = db.get(AuthState, "main")
    payload = dict(row.payload) if row is not None and isinstance(row.payload, dict) else {}
    return row, payload


def _write_state(db, row, payload):
    if row is None:
        db.add(AuthState(id="main", payload=payload))
    else:
        row.payload = payload


def _norm_email(email: str) -> str:
    return str(email or "").strip().lower()


def _norm_username(value: str) -> str:
    return str(value or "").strip().lower()


def _norm_name(name: str) -> str:
    return str(name or "").strip()


def _valid_username(username: str) -> bool:
    return bool(_USER_RE.match(username))


def _valid_email(email: str) -> bool:
    return bool(_EMAIL_RE.match(email)) and len(email) <= 120


def _email_domain(email: str) -> str:
    return email.rsplit("@", 1)[-1] if "@" in email else ""


def _hash_code(code: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}:{code}".encode("utf-8")).hexdigest()


def users() -> list[dict[str, Any]]:
    with _auth_read() as db:
        return [_user_view(row) for row in db.scalars(select(User)).all()]


def _public_user(user: dict[str, Any]) -> dict[str, Any]:
    email = _norm_email(user.get("email") or "")
    username = _norm_username(user.get("username") or "")
    name = _norm_name(user.get("name") or username or "")
    handle = username or name or (email.split("@")[0] if email else "")
    role = normalize_role(user.get("role") or "user")
    created = user.get("created_at")
    try:
        created_at = int(created) if created not in (None, "") else None
    except (TypeError, ValueError):
        created_at = None
    return {
        "user_id": str(user.get("id") or user.get("user_id") or ""),
        "email": email,
        "name": name or handle,
        "username": handle,
        "email_verified": user.get("email_verified") is not False,
        "role": role,
        "created_at": created_at,
        "status": "active",
    }


def _find_user(ident: str) -> Optional[dict[str, Any]]:
    email_key = _norm_email(ident)
    name_key = _norm_username(ident)
    if not email_key and not name_key:
        return None
    for user in users():
        if email_key and _norm_email(user.get("email") or "") == email_key:
            return user
        if name_key and _norm_username(user.get("username") or "") == name_key:
            return user
        if name_key and _norm_name(user.get("name") or "").lower() == name_key:
            return user
    return None


_SESSION_PURGE_AT = 0


def _session_view(row, now):
    if row is None or int(row.expires_at or 0) <= now:
        return None
    extra = row.extra if isinstance(row.extra, dict) else {}
    if extra:
        return dict(extra)
    return {"token": row.token, "user_id": row.user_id, "expires_at": int(row.expires_at or 0)}


def session_of(token: str) -> Optional[dict[str, Any]]:
    tok = str(token or "").strip()
    if not tok:
        return None

    global _SESSION_PURGE_AT
    now = _now()
    with session_scope() as db:
        if now - _SESSION_PURGE_AT >= 120:
            db.execute(delete(AuthSession).where(AuthSession.expires_at <= now))
            _SESSION_PURGE_AT = now
        return _session_view(db.get(AuthSession, tok), now)


def observer_session_owners(tokens: tuple[str, ...]) -> dict[str, str]:
    """Read active session owners in bounded SQL batches, without retaining tokens."""
    now = _now()
    owners = {}
    with _auth_read() as db:
        for start in range(0, len(tokens), 200):
            rows = db.execute(select(AuthSession.token, AuthSession.user_id, AuthSession.extra).where(
                AuthSession.token.in_(tokens[start:start + 200]), AuthSession.expires_at > now))
            for token, uid, extra in rows:
                if uid and (not isinstance(extra, dict) or not extra or extra.get("user_id") == uid):
                    owners[token] = uid
    return owners


def _issue_session(db, user: dict[str, Any]) -> dict[str, Any]:
    token = secrets.token_hex(24)
    pub = _public_user(user)
    uid = pub["user_id"]
    now = _now()
    sess = {
        "token": token,
        "user_id": uid,
        "email": pub["email"],
        "name": pub["name"],
        "username": pub["username"],
        "role": pub["role"],
        "email_verified": pub.get("email_verified") is not False,
        "expires_at": now + _SESSION_TTL,
    }
    db.execute(delete(AuthSession).where(AuthSession.expires_at <= now))
    # Sessions issued within the same second have equal expiry; retain the newest insertions.
    newest = select(AuthSession.token).where(AuthSession.user_id == uid).order_by(
        AuthSession.expires_at.desc(), literal_column("sessions.rowid").desc()).limit(_MAX_SESSIONS_PER_USER - 1)
    db.execute(delete(AuthSession).where(AuthSession.user_id == uid, AuthSession.token.not_in(newest)))
    db.add(AuthSession(token=token, user_id=uid, extra=sess, expires_at=sess["expires_at"]))
    return {**pub, "token": token, "ws_token": token, "expires_at": sess["expires_at"]}


def require_session(token: str = "") -> dict[str, Any]:
    sess = session_of(token)
    if not sess:
        raise PermissionError("请先登录")
    return sess


def needs_setup() -> bool:
    with session_scope() as db:
        for row in db.query(User).limit(32):
            if _norm_email(row.email or ""):
                return False
    return True


def mail_configured() -> bool:
    from mino_nexus.platform.settings_store import mail_ready
    return mail_ready()


_STATUS_META_CACHE: tuple[float, bool, bool] | None = None
_STATUS_META_TTL_SEC = 45.0


def _status_meta_cached() -> tuple[bool, bool]:
    import time

    global _STATUS_META_CACHE
    now = time.monotonic()
    if _STATUS_META_CACHE is not None and now - _STATUS_META_CACHE[0] < _STATUS_META_TTL_SEC:
        return _STATUS_META_CACHE[1], _STATUS_META_CACHE[2]
    need = needs_setup()
    mail_ok = mail_configured()
    _STATUS_META_CACHE = (now, need, mail_ok)
    return need, mail_ok


def status(token: str = "", client: str = "") -> dict[str, Any]:
    ensure_seed_users()
    sess = session_of(token)
    if sess and str(client or "").strip().lower() == "console" and not is_admin_role(sess.get("role") or ""):
        raise PermissionError("仅管理员可登录控制台")
    pub = _public_user(sess or {}) if sess else {
        "user_id": "", "email": "", "name": "", "username": "", "role": "",
    }
    need_setup, mail_ok = _status_meta_cached()
    return {
        "logged_in": bool(sess),
        "needs_setup": need_setup,
        "mail_configured": mail_ok,
        "ws_token": str(sess.get("token") or "") if sess else "",
        **pub,
    }


def bootstrap(token: str = "", client: str = "") -> dict[str, Any]:
    sess = require_session(token)
    pub = _public_user(sess)
    role = pub["role"]
    if str(client or "").strip().lower() == "console" and not is_admin_role(role):
        raise PermissionError("仅管理员可登录控制台")
    can_admin = is_admin_role(role)
    return {
        **status(token, client=client),
        "client": client or "",
        "capabilities": {
            "manage_users": can_admin,
            "write_mail": can_admin,
            "write_packs": can_admin,
            "write_keys": True,
            "write_plugins": can_admin,
            "run_cases": True,
            "install_scout": True,
        },
    }


def _code_matches(row, email, purpose):
    return (isinstance(row, dict) and _norm_email(row.get("email") or "") == email
            and row.get("purpose") == purpose)


def _live_codes(codes, now):
    return [row for row in codes if isinstance(row, dict) and int(row.get("expires_at") or 0) > now]


def send_code(email: str, purpose: str = "register") -> dict[str, Any]:
    from mino_nexus.platform.settings_store import send_mail

    em = _norm_email(email)
    purpose = str(purpose or "register").strip() or "register"
    if purpose not in ("register",):
        raise ValueError("不支持的验证码用途")
    if not _valid_email(em):
        raise ValueError("请填写有效邮箱")
    if _email_domain(em) in _DISPOSABLE:
        raise ValueError("请用常用邮箱，不要用临时邮箱")
    if purpose == "register" and any(_norm_email(u.get("email") or "") == em for u in users()):
        raise ValueError("这个邮箱已经注册")
    if not mail_configured():
        raise RuntimeError("还没有配置发信邮箱。到控制台 → 密钥 → 发信邮箱填 SMTP。")
    code = f"{secrets.randbelow(1000000):06d}"
    salt = secrets.token_hex(8)
    with _auth_write() as db:
        now = _now()
        row, state = _state(db)
        codes = state.get("codes") or []
        recent = [c for c in codes if _code_matches(c, em, purpose) and now - int(c.get("sent_at") or 0) < 3600]
        last = max((int(c.get("sent_at") or 0) for c in recent), default=0)
        if last and now - last < _SEND_COOLDOWN:
            raise ValueError(f"请 {_SEND_COOLDOWN - (now - last)} 秒后再发")
        if len(recent) >= _MAX_SEND_HOUR:
            raise ValueError("这个邮箱一小时内发得太勤，稍后再试")
        state["codes"] = [c for c in _live_codes(codes, now) if not _code_matches(c, em, purpose)]
        state["codes"].append({
            "email": em, "purpose": purpose, "salt": salt, "code_hash": _hash_code(code, salt),
            "sent_at": now, "expires_at": now + _CODE_TTL, "attempts": 0,
        })
        _write_state(db, row, state)
    send_mail(
        to=em,
        subject="Mino 邮箱验证码",
        body=f"你的验证码是 {code}，10 分钟内有效。\n如果不是你在注册，忽略这封信即可。\n",
    )
    return {"email": em, "ttl_sec": _CODE_TTL, "resend_sec": _SEND_COOLDOWN}


def _consume_code(email: str, purpose: str, code: str) -> None:
    em = _norm_email(email)
    raw = str(code or "").strip()
    if not re.fullmatch(r"\d{6}", raw):
        raise ValueError("请填写 6 位验证码")
    error = ""
    with _auth_write() as db:
        row, state = _state(db)
        codes = _live_codes(state.get("codes") or [], _now())
        idx = next((i for i, item in enumerate(codes) if _code_matches(item, em, purpose)), -1)
        if idx < 0:
            raise ValueError("请先获取验证码")
        entry = codes[idx]
        if int(entry.get("attempts") or 0) >= _MAX_ATTEMPTS:
            codes.pop(idx)
            error = "验证码试错太多次，请重新获取"
        elif not hmac.compare_digest(str(entry.get("code_hash") or ""), _hash_code(raw, str(entry.get("salt") or ""))):
            codes[idx] = {**entry, "attempts": int(entry.get("attempts") or 0) + 1}
            error = "验证码不对"
        else:
            codes.pop(idx)
        state["codes"] = codes
        _write_state(db, row, state)
    if error:
        raise ValueError(error)


def _new_user(username, password, name, email, role, *, verified):
    return {
        "id": secrets.token_hex(8), "email": email, "username": username, "name": name,
        "password_hash": _hash_password(password), "email_verified": verified, "role": role, "created_at": _now(),
    }


def _add_user(db, user):
    db.add(User(user_id=user["id"], username=user["username"], email=user["email"] or None, name=user["name"],
                role=user["role"], password_hash=user["password_hash"], extra=user))


def _user_keys(db):
    rows = [_user_view(row) for row in db.scalars(select(User)).all()]
    return ({_norm_username(row.get("username") or "") for row in rows},
            {_norm_email(row.get("email") or "") for row in rows})


def register(email: str = "", password: str = "", name: str = "", username: str = "", code: str = "") -> dict[str, Any]:
    """邮箱注册：只校验邮箱格式与是否已注册，不校验验证码 / captcha。"""
    ensure_seed_users()
    em = _norm_email(email)
    pwd = str(password or "")
    display = _norm_name(name) or (em.split("@")[0] if em else "")
    if not _valid_email(em):
        raise ValueError("请填写有效邮箱")
    if len(pwd) < 8:
        raise ValueError("密码至少 8 位")
    if len(display) > 32:
        raise ValueError("名称最多 32 个字符")
    uname = _norm_username(username) or _norm_username(em.split("@")[0])
    if not _valid_username(uname):
        uname = f"u{secrets.token_hex(3)}"
    user = _new_user(uname, pwd, display, em, "user", verified=False)
    try:
        with _auth_write() as db:
            usernames, emails = _user_keys(db)
            if em in emails:
                raise ValueError("这个邮箱已经注册")
            n = 0
            while user["username"] in usernames:
                n += 1
                user["username"] = f"{uname}{n}"
            _add_user(db, user)
            return _issue_session(db, user)
    except IntegrityError as exc:
        raise ValueError("这个邮箱已经注册") from exc


def login(email: str = "", password: str = "", username: str = "", client: str = "") -> dict[str, Any]:
    ensure_seed_users()
    ident = _norm_username(username) or _norm_email(email) or _norm_name(username or email)
    pwd = str(password or "")
    hit = _find_user(ident)
    if not hit or not _verify_password(pwd, str(hit.get("password_hash") or "")):
        raise PermissionError("账号或密码不对")
    uid = _public_user(hit)["user_id"]
    with _auth_write() as db:
        row = db.get(User, uid)
        if row is None:
            raise PermissionError("账号或密码不对")
        user = _user_view(row)
        if user.get("password_hash") != hit.get("password_hash") or _public_user(user)["user_id"] != uid:
            raise PermissionError("账号或密码不对")
        if str(client or "").strip().lower() == "console" and not is_admin_role(user.get("role") or ""):
            raise PermissionError("仅管理员可登录控制台")
        return _issue_session(db, user)


def create_local_user(
    username: str = "",
    password: str = "",
    name: str = "",
    email: str = "",
    role: str = "user",
) -> dict[str, Any]:
    uname = _norm_username(username or email)
    pwd = str(password or "")
    display = _norm_name(name) or uname
    em = _norm_email(email)
    role = normalize_role(role or "user")
    if role not in _ROLES:
        raise ValueError("未知角色")
    if em and not _valid_username(uname):
        uname = _norm_username(em.split("@")[0])
    if not _valid_username(uname):
        raise ValueError("账号用 2–32 位字母开头，可含数字、点、下划线或短横线")
    if em and not _valid_email(em):
        raise ValueError("邮箱格式不对")
    if len(pwd) < 8:
        raise ValueError("密码至少 8 位")
    if len(display) > 32:
        raise ValueError("名称最多 32 个字符")
    user = _new_user(uname, pwd, display, em, role, verified=bool(em))
    with _auth_write() as db:
        usernames, emails = _user_keys(db)
        if uname in usernames:
            raise ValueError("这个账号已经存在")
        if em and em in emails:
            raise ValueError("这个邮箱已经占用")
        _add_user(db, user)
    return _public_user(user)


def ensure_seed_users() -> None:
    with session_scope() as db:
        if db.scalar(select(User.user_id).limit(1)) is not None:
            return
    password = str(os.environ.get("MINO_BOOTSTRAP_PASSWORD") or "Mino@local")
    if len(password) < 8:
        raise ValueError("密码至少 8 位")
    user = _new_user("admin", password, "管理员", "", "admin", verified=False)
    with _auth_write() as db:
        if db.scalar(select(User.user_id).limit(1)) is not None:
            return
        _add_user(db, user)
    SLog.i(TAG, f"已写入初始账号 {user['username']}（改密码：环境变量 MINO_BOOTSTRAP_PASSWORD）")


def public_user_by_id(user_id: str) -> Optional[dict[str, Any]]:
    uid = str(user_id or "").strip()
    if not uid:
        return None
    with _auth_read() as db:
        row = db.get(User, uid)
        if row is not None:
            public = _public_user(_user_view(row))
            if public["user_id"] == uid:
                return public
    return None


def seed_admin_user() -> dict[str, Any]:
    """导入数据缺创建人时回填的默认账号：Nexus 种子用户 `admin`。"""
    ensure_seed_users()
    for user in users():
        if _norm_username(user.get("username") or "") == "admin":
            return _public_user(user)
    rows = users()
    if rows:
        return _public_user(rows[0])
    return {"user_id": "", "name": "管理员", "username": "admin", "role": "admin"}


def list_accounts() -> list[dict[str, Any]]:
    ensure_seed_users()
    return [_public_user(u) for u in users()]


def delete_account(user_id: str, *, actor_id: str = "") -> None:
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("缺少账号")
    if actor_id and uid == str(actor_id):
        raise ValueError("不能删当前登录的账号")
    with _auth_write() as db:
        if len(db.scalars(select(User.user_id).limit(2)).all()) <= 1:
            raise ValueError("至少保留一个账号")
        user = db.get(User, uid)
        if user is None:
            raise ValueError("没有这个账号")
        db.execute(delete(AuthSession).where(AuthSession.user_id == uid))
        db.delete(user)


def logout(token: str = "") -> None:
    tok = str(token or "").strip()
    if not tok:
        return
    with session_scope() as db:
        db.execute(delete(AuthSession).where(AuthSession.token == tok))


def list_agent_sessions(token: str) -> list[dict[str, Any]]:
    sess = require_session(token)
    with _auth_read() as db:
        _, state = _state(db)
        rows = (state.get("agent_sessions") or {}).get(sess["user_id"]) or []
        return [r for r in rows if isinstance(r, dict)]


def save_agent_sessions(token: str, sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    tok = str(token or "").strip()
    if not tok:
        raise PermissionError("请先登录")
    rows = [s for s in (sessions or []) if isinstance(s, dict)]
    with _auth_write() as db:
        sess = _session_view(db.get(AuthSession, tok), _now())
        if not sess:
            raise PermissionError("请先登录")
        row, state = _state(db)
        store = state.get("agent_sessions")
        store = dict(store) if isinstance(store, dict) else {}
        store[sess["user_id"]] = rows
        state["agent_sessions"] = store
        _write_state(db, row, state)
    return rows


def api_session_for(user_id: str) -> Optional[dict[str, Any]]:
    """助手 token / MCP token 对应的会话视图：只读用户资料，不落库、不占用户的登录会话名额。"""
    pub = public_user_by_id(user_id)
    if pub is None:
        return None
    return {
        "token": "",
        "user_id": pub["user_id"],
        "email": pub["email"],
        "name": pub["name"],
        "username": pub["username"],
        "role": pub["role"],
        "email_verified": pub["email_verified"],
        "expires_at": _now() + 60,
    }
