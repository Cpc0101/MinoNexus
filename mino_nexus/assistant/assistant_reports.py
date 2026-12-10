"""IM 报告链接仅指向 Workbench 的登录保护详情页。"""
from __future__ import annotations

import os
from contextlib import nullcontext
from urllib.parse import quote, urlencode

from mino_nexus.core.database import session_scope
from mino_nexus.models.assistant import AssistantProfile


def normalize_base(value: str) -> str:
    from mino_nexus.core.public_endpoints import public_base
    base = public_base(value, allow_path=True)
    if value and not base:
        raise ValueError('Workbench 公网入口必须是有效的无开发端口 HTTPS 地址')
    return base


def agent_board_url(task_id: str, *, base_url: str) -> str:
    base = normalize_base(base_url)
    return f'{base}/testing/agents?{urlencode({"agentTask": task_id})}' if base and task_id else ''


def configuration(uid: str, *, db=None) -> dict:
    with (nullcontext(db) if db is not None else session_scope()) as db:
        row = db.get(AssistantProfile, uid)
        saved = str((row.extra or {}).get('workbench_url') or '') if row else ''
    value = saved or os.environ.get('MINO_WORKBENCH_PUBLIC_URL', '')
    try:
        base = normalize_base(value) if value else ""
    except ValueError:
        base = ''
    return {'workbench_url': saved, 'effective_url': base,
            'source': 'configured' if saved else 'environment' if value else 'unconfigured',
            'available': bool(base)}


def configure(uid: str, value: str) -> dict:
    base = normalize_base(value)
    with session_scope() as db:
        row = db.get(AssistantProfile, uid)
        if row is None:
            row = AssistantProfile(user_id=uid, extra={})
            db.add(row)
        row.extra = {**(row.extra or {}), 'workbench_url': base}
    return configuration(uid)


def report_url(doc: dict, task_id: str, *, base_url: str, case_id: str = '') -> str:
    base = normalize_base(base_url)
    app_id = str(doc.get('app_id') or '')
    if not base or not app_id or not task_id:
        return ''
    query = {'tab': 'tasks', 'run': str(task_id)}
    if case_id:
        query['tcase'] = case_id
    return f'{base}/testing/{quote(app_id, safe="")}?{urlencode(query)}'


def case_edit_url(app_id: str, case_id: str, *, base_url: str) -> str:
    base = normalize_base(base_url)
    if not base or not app_id or not case_id:
        return ''
    return f'{base}/testing/{quote(app_id, safe="")}?{urlencode({"tab": "cases", "case": case_id})}'
