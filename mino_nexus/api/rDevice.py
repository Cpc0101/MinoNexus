"""设备清单与锁屏密码。权威连通性来自 Scout，密码存在本地 json。"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from mino_nexus.resources import device_ime as dim
from mino_nexus.resources.device_secrets import set_lock_password
from mino_nexus.core.http_util import http_error, ok
from mino_nexus.api.deps import current_session
from mino_nexus.resources.ui_devices import ui_devices
from mino_nexus.resources.access_scope import require_owned_device

router = APIRouter(prefix="/device", tags=["Device"])


class SetPasswordBody(BaseModel):
    sn: str = ""
    password: str = ""


@router.get("/list")
def get_device_list(_sess: dict = Depends(current_session)):
    return ui_devices()


@router.get("/pool")
def get_device_pool(tags: str = "", platform: str = "", sess: dict = Depends(current_session)):
    """按能力标签返回在线、未排空的可用槽位列表（空闲优先）。"""
    from mino_nexus.resources.node_registry import get_registry

    wanted = [t.strip() for t in str(tags or "").split(",") if t.strip()]
    uid = str((sess or {}).get("user_id") or "").strip()
    items = get_registry().resolve_pool(wanted, platform=platform, owner_user_id=uid)
    return ok({"count": len(items), "items": items})


@router.post("/command")
def send_command(_sess: dict = Depends(current_session)):
    raise HTTPException(status_code=501, detail="设备指令经 Scout 执行，HTTP /device/command 已不再提供。")


@router.post("/set_password")
def set_password(body: SetPasswordBody, _sess: dict = Depends(current_session)):
    require_owned_device(body.sn)
    try:
        return ok(set_lock_password(body.sn, body.password), msg="已保存")
    except ValueError as exc:
        http_error(exc)


@router.post("/{sn}/ime/adbkeyboard")
async def switch_adb_keyboard(sn: str, _sess: dict = Depends(current_session)):
    """经 Scout 将 Android 设备默认输入法切到 ADB Keyboard。"""
    await asyncio.to_thread(require_owned_device, sn)
    try:
        data = await dim.ensure_adb_keyboard(sn)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        msg = str(exc)
        code = 409 if "离线" in msg or "未应答" in msg else 404
        raise HTTPException(status_code=code, detail=msg) from exc
    if not data.get("ok"):
        raise HTTPException(
            status_code=502,
            detail=data.get("error") or data.get("summary") or "切换失败",
        )
    return ok(data, msg=data.get("summary") or "已切换为 ADB Keyboard")


@router.post("/{sn}/ime/system")
async def restore_system_ime(sn: str, _sess: dict = Depends(current_session)):
    """经 Scout 关闭 ADB Keyboard，切回系统输入法。"""
    await asyncio.to_thread(require_owned_device, sn)
    try:
        data = await dim.restore_system_input_method(sn)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        msg = str(exc)
        code = 409 if "离线" in msg or "未应答" in msg else 404
        raise HTTPException(status_code=code, detail=msg) from exc
    if not data.get("ok"):
        raise HTTPException(
            status_code=502,
            detail=data.get("error") or data.get("summary") or "关闭失败",
        )
    return ok(data, msg=data.get("summary") or "已关闭 ADB Keyboard")
