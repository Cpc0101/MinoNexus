"""跑批结束后，把结果推回登记过订阅的 IM 会话。"""
from __future__ import annotations


import hashlib
import json
import threading
import time
from uuid import uuid4
from typing import Any

from mino_nexus.core.log import SLog
from mino_nexus.assistant import store as store
from mino_nexus.casework import run_store

TAG = "AssistantNotify"
_WAKE = threading.Event()
_PAGE_SIZE = 8
_TICK_BUDGET = 3.0
_STATUS = {"pass": "通过", "fail": "失败", "blocked": "阻断", "declined": "拒绝", "cancelled": "取消", "skip": "跳过", "skipped": "跳过", "untestable": "不可测", "unverifiable": "不可验证", "unexecutable": "不可执行"}
_RUN_STATUS = {"done": "完成", "failed": "失败", "cancelled": "已取消"}


def _case_detail(case: dict[str, Any]) -> tuple[str, str]:
    """只根据实际错误给建议；没有错误证据时不猜测根因。"""
    import re
    from mino_nexus.assistant.assistant_errors import explain
    text = str(case.get("summary") or case.get("error") or "").strip()
    advice = ""
    if "flow_block:fuse_repeat_tap" in text:
        text = "重复点击保护已停止执行，尚不能确认原操作是否成功。"
        advice = "查看报告中的最后一次点击位置和前后截图，确认目标后重试。"
    elif "credential" in text or "缺少槽" in text:
        text, hints = explain(text)
        advice = "；".join(hints)
    elif any(key in text for key in ("model_no_tool_calls", "没有返回 tool_calls", "没有 function call")):
        text = "模型未提供可执行的操作指令，本轮没有下发设备操作。"
        advice = "在报告中查看模型调用结果，修复模型响应或工具解析后重试。"
    elif "capture_black=yes" in text or "截图不可用或全黑" in text:
        text = "设备截图为黑屏或不可用，屏幕恢复后仍未取得可用画面，测试尚未继续。"
        advice = "确认设备屏幕已亮起且可正常截图，并查看报告中的恢复动作是否成功。"
    if not text:
        text = "未记录具体原因，当前无法判断问题发生在哪一步。"
    text = re.sub(r'步骤\s*(\d+)\s*操作', r'操作步骤 \1', text)
    # 原始执行摘要可能包含账号字段，通知不展示凭据。
    text = re.sub(r'(?i)(password|passwd|token|otp|验证码|密码)\s*[:=：]\s*[^\s,，;；]+', r'\1：[已隐藏]', text)
    text = re.sub(r'(?<!\d)1[3-9]\d{9}(?!\d)', '[手机号已隐藏]', text)
    return text, advice


def _measure(text: str, unit: str) -> int:
    return len(text.encode("utf-16-le")) // 2 if unit == "utf16" else len(text)


def _clip(text: str, budget: int, unit: str) -> str:
    from mino_nexus.assistant.assistant_cards import _graphemes
    if _measure(text, unit) <= budget:
        return text
    out, size = [], 0
    for group in _graphemes(text):
        width = _measure(group, unit)
        if size + width > max(0, budget - 1):
            break
        out.append(group)
        size += width
    return "".join(out) + "…"


def _notification_payloads(doc: dict[str, Any], task_id: str, *, base_url: str = "",
                           max_characters: int = 1600, length_unit: str = "characters") -> list[dict]:
    from mino_nexus.contract.execution_report import task_report, result, purpose
    from mino_nexus.assistant.assistant_cards import render_text
    from mino_nexus.assistant.assistant_reports import report_url
    cases = [case for case in doc.get("cases") or [] if isinstance(case, dict)]
    statistics = task_report(doc)
    formal = statistics["formal"]
    cases = [{**case, "status": {"passed": "pass", "failed": "fail", "pending": "pending"}.get(result(case), result(case)),
              "reporting_purpose": purpose(case, doc)} for case in cases]
    normal = {"pass"}
    abnormal = [(index, case) for index, case in enumerate(cases, 1) if case.get("status") not in normal]
    failed, blocked = formal["failed"], formal["blocked"]
    statuses = {**_STATUS, "unverified": "未核验", "blocked": "执行受阻", "pending": "未执行", "queued": "未执行", "running": "结果未确认"}
    url = report_url(doc, task_id, base_url=base_url,
                     case_id=str(cases[0].get("case_id") or "") if len(cases) == 1 else "")
    limit = max(256, min(int(max_characters), 1600))
    task_verdict = statistics["result_status"]
    status = "failed" if task_verdict == "fail" else "pass" if task_verdict == "pass" else task_verdict
    context = " · ".join(str(doc.get(key) or "") for key in ("app_name", "platform") if doc.get(key))
    overview = (f"正式 {formal['total']} 次执行：通过 {formal['passed']}，失败 {failed}，受阻 {blocked}，"
                f"拒绝 {formal['declined']}，跳过 {formal['skipped']}，取消 {formal['cancelled']}，未核验 {formal['unverified']}。"
                f"编写调试 {statistics['authoring']['total']}，数据准备 {statistics['preparation']['total']}。")
    expected = statistics["expectations"]
    if expected["cases_reported"]:
        overview += f"原文预期 {expected['total']}：通过 {expected['pass']}，未通过 {expected['fail']}，未核验 {expected['unknown']}，未执行 {expected['not_run']}。"
    overview += f"任务 {task_id}。"
    if statistics["source"]["parent_task_id"]:
        overview += f"关联任务 {statistics['source']['parent_task_id']}。"
    if context:
        overview += context
    if doc.get("status") == "cancelled":
        overview = "任务已取消。" + overview
    if not url:
        overview += "\n报告链接未就绪，请在 Workbench 对话设置中配置可访问的报告地址。"
    planned = bool((doc.get('workflow_binding') or {}).get('plan_part_id'))
    if planned:
        overview = '分项 ' + str(doc['workflow_binding']['plan_part_id']) + ' 执行回执；是否完成全量以测试计划看板为准。\n' + overview
    show_limited = len(abnormal) > 5 or len(cases) > 24 or planned
    if show_limited:
        overview += f"\n下方最多展示 5 条未通过执行，共 {len(abnormal)} 条；完整结果见测试报告。"
        selected = abnormal[:5]
    else:
        # 失败摘要前置，同时保留每条用例结果；通过项不附冗长摘要。
        selected = abnormal + [(i, case) for i, case in enumerate(cases, 1) if case.get("status") in normal]
    actions = [{"id": "test_report", "label": "查看测试报告", "url": url}] if url else []

    def card_for(items: list[dict], summary: str = overview) -> dict:
        if len(cases) == 1 and items:
            blocks = [{"type": "summary", "text": summary}, {"type": "case_results", "items": items}]
            if context:
                blocks.append({"type": "kv", "items": [["测试应用 / 渠道", context]]})
            if not url:
                blocks.append({"type": "problem", "text": "报告链接未就绪，请在 Workbench 对话设置中配置可访问的报告地址。"})
        else:
            blocks = ([{"type": "summary", "text": summary}] if summary else []) + ([{"type": "case_results", "items": items}] if items else [])
        return {"version": 1, "template": "task_result", "card_type": "notification", "status": status,
                "header": {"title": "测试结果", "tone": "danger" if status == "failed" else "success" if task_verdict == "pass" else "warn"},
                "blocks": blocks, "actions": actions}

    def fits(items: list[dict], summary: str = overview) -> bool:
        return _measure(render_text(card_for(items, summary)), length_unit) <= limit - 20

    if not fits([]):
        # 优先保留完整 URL，不按字符切断报告链接。
        overhead = _measure(render_text(card_for([], "")), length_unit)
        overview = _clip(overview, max(0, limit - 24 - overhead), length_unit)
    pages, current = [], []
    for number, case in selected:
        verdict = str(case.get("status") or "pending")
        summary, advice = _case_detail(case) if verdict not in normal else ("", "")
        if show_limited:
            advice = ""
        row = {"number": number if len(cases) > 1 else "", "case_id": str(case.get("case_id") or ""),
               "name": _clip(str(case.get("name") or case.get("case_id") or "未命名").replace("\n", " "), 90, length_unit),
               "status": verdict, "status_label": ({"authoring": "编写调试 · ", "preparation": "数据准备 · ", "unclassified": "用途未确认 · "}.get(case["reporting_purpose"], "") + statuses.get(verdict, "结果待确认")),
               "summary": _clip(summary, 100 if show_limited else 220, length_unit), "advice": _clip(advice, 140, length_unit)}
        if not fits(current + [row]) and current:
            pages.append(card_for(current))
            current = []
        if not fits([row]):
            row["advice"] = ""
            row["name"] = _clip(row["name"], 48, length_unit)
            available = limit - 24 - _measure(render_text(card_for([{**row, "summary": ""}])), length_unit)
            row["summary"] = _clip(summary, max(0, available), length_unit) if summary and available > 0 else ""
        if not fits([row]):
            # 极短渠道只发送计数和详情入口，不能伪造已展示全部结果。
            brief = card_for([], f"正式 {formal['total']} 次：通过 {formal['passed']}，失败 {failed}，受阻 {blocked}。编写调试 {statistics['authoring']['total']}，数据准备 {statistics['preparation']['total']}。任务 {task_id}，详情见报告。")
            if _measure(render_text(brief), length_unit) > limit:
                brief['actions'] = []
                brief['blocks'].append({'type': 'problem', 'text': '报告链接过长，未能完整发送。请在 Workbench 查看对应任务。'})
            return [{"text": render_text(brief), "card": brief}]
        current.append(row)
    if current or not pages:
        pages.append(card_for(current))
    payloads = []
    for index, card in enumerate(pages, 1):
        if len(pages) > 1:
            card["header"]["title"] += f"（{index}/{len(pages)}）"
        payloads.append({"text": render_text(card), "card": card})
    return payloads


def _messages(doc: dict[str, Any], task_id: str, **kwargs) -> list[str]:
    return [item["text"] for item in _notification_payloads(doc, task_id, **kwargs)]


def _channel_capabilities(sub: dict, instance: str) -> dict:
    from mino_nexus.assistant.assistant_envelope import capabilities
    from mino_nexus.assistant.im_status import identity_channel, normalize_im_channels
    from mino_nexus.resources.node_registry import get_registry
    node = get_registry().get_node(str(sub.get("node_id") or ""))
    rows = normalize_im_channels(node.plugins if node else [])
    for row in rows:
        if identity_channel(row.get("channel")) == identity_channel(sub.get("channel")) and str(row.get("instance_id") or "") == instance:
            return capabilities(row.get("capabilities"))
    return capabilities()


def wake() -> None:
    _WAKE.set()


def on_run_finished(_run_doc: dict[str, Any]) -> None:
    wake()


def _candidate_ids():
    from sqlalchemy import and_, func, or_
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.assistant import AssistantSubscription as S
    from mino_nexus.models.assistant_delivery import AssistantNotification as N
    from mino_nexus.models.run import AppRegressionRun as R

    now = int(time.time())
    with session_scope() as db:
        due = func.coalesce(N.next_retry_at, S.created_at)
        rows = (db.query(S.id).outerjoin(N, S.id == N.subscription_id)
                .outerjoin(R, and_(S.target_id == R.run_id, S.user_id == R.owner_user_id))
                .filter(S.status == "active", S.user_id != "", S.target_id != "",
                        or_(S.kind == "workflow_event", and_(S.kind == "run_done",
                            R.status.notin_(("running", "queued")), R.finished_at.isnot(None), R.finished_at != "")),
                        or_(N.subscription_id.is_(None), and_(N.owner_user_id == S.user_id,
                            N.target_id == S.target_id, N.state == "pending", func.coalesce(N.lease_until, 0) <= now, due <= now)))
                .order_by(due, S.id).limit(_PAGE_SIZE).all())
        return [int(row.id) for row in rows]


def _claim(sub_id):
    from sqlalchemy import func, text
    from sqlalchemy.dialects.sqlite import insert
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.assistant import AssistantSubscription as S
    from mino_nexus.models.assistant_delivery import AssistantNotification as N
    from mino_nexus.models.run import AppRegressionRun as R

    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        sub = db.get(S, sub_id)
        if sub is None or sub.status != "active" or not sub.user_id or not sub.target_id:
            return None
        if sub.kind == "run_done":
            run = db.get(R, sub.target_id)
            if run is None or run.owner_user_id != sub.user_id or run.status in {"running", "queued"} or not run.finished_at:
                return None
        elif sub.kind != "workflow_event":
            return None
        if sub.kind == "workflow_event":
            duplicate = (db.query(S.id).filter_by(user_id=sub.user_id, kind=sub.kind, target_id=sub.target_id,
                channel=sub.channel, node_id=sub.node_id, chat_id=sub.chat_id, sender_id=sub.sender_id)
                .filter(S.id < sub.id).first())
            if duplicate is not None:
                sub.status = "revoked"
                return None
        now, token = int(time.time()), uuid4().hex
        db.execute(insert(N).values(subscription_id=sub.id, owner_user_id=sub.user_id, target_id=sub.target_id,
            state="pending", delivered_segments=0, attempts=0, next_retry_at=0, lease_until=0, lease_token="")
            .on_conflict_do_nothing(index_elements=["subscription_id"]))
        changed = (db.query(N).filter(N.subscription_id == sub.id, N.owner_user_id == sub.user_id,
                    N.target_id == sub.target_id, N.state == "pending", func.coalesce(N.next_retry_at, 0) <= now,
                    func.coalesce(N.lease_until, 0) <= now)
                   .update({N.lease_token: token, N.lease_until: now + 120, N.attempts: N.attempts + 1}, synchronize_session=False))
        if not changed:
            return None
        delivery = db.get(N, sub_id)
        return ({column.name: getattr(sub, column.name) for column in S.__table__.columns}, token,
                int(delivery.delivered_segments or 0))


def _state(sub, token, *, old, state, index, plan_hash="", reason=""):
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.assistant import AssistantSubscription as S
    from mino_nexus.models.assistant_delivery import AssistantNotification as N
    from mino_nexus.platform.identity import require_user_id

    owner = require_user_id(sub["user_id"])
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        now = int(time.time())
        item, source = db.get(N, sub["id"]), db.get(S, sub["id"])
        if (item is None or item.owner_user_id != owner or item.target_id != sub["target_id"]
                or item.lease_token != token or item.lease_until <= now or item.state != old
                or item.delivered_segments != index):
            return False
        if state == "submitting":
            if (source is None or source.status != "active" or source.user_id != owner or source.target_id != item.target_id
                    or any(getattr(source, field) != sub[field] for field in ("node_id", "channel", "chat_id", "sender_id", "reply_ctx"))):
                return False
            if item.plan_hash and item.plan_hash != plan_hash:
                item.state, item.last_error, item.lease_until, item.lease_token = "blocked", "delivery_plan_changed", 0, ""
                source.status = "blocked"
                return False
            item.state, item.plan_hash = "submitting", plan_hash
            return True
        item.state, item.last_error = state, reason
        if old == "submitting" and state in {"pending", "done"}:
            item.delivered_segments += 1
        item.lease_until, item.lease_token = 0, ""
        item.next_retry_at = now + min(3600, 30 * 2 ** min(max(int(item.attempts or 1) - 1, 0), 7)) if reason else now
        if (source is not None and source.user_id == owner and source.target_id == item.target_id and source.status == "active"
                and state in {"done", "revoked", "uncertain", "blocked"}):
            source.status = state
        return True


def retire_expired_notifications(*, startup=False):
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.assistant import AssistantSubscription as S
    from mino_nexus.models.assistant_delivery import AssistantNotification as N

    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        query = db.query(N).filter(N.state == "submitting")
        if not startup:
            query = query.filter(N.lease_until <= int(time.time()))
        items = query.order_by(N.subscription_id).limit(_PAGE_SIZE).all()
        for item in items:
            item.state, item.last_error, item.lease_token, item.lease_until = "uncertain", "delivery_outcome_unknown", "", 0
            source = db.get(S, item.subscription_id)
            if (source is not None and source.user_id == item.owner_user_id and source.target_id == item.target_id
                    and source.status == "active"):
                source.status = "uncertain"
        return len(items)


def _delivery_plan(sub):
    from urllib.parse import quote
    from mino_nexus.assistant.assistant_conversation import group_policy
    from mino_nexus.assistant.assistant_gateway import validated_source
    from mino_nexus.assistant.assistant_reports import configuration
    from mino_nexus.resources.node_registry import get_registry

    ctx, owner = sub["reply_ctx"] or {}, sub["user_id"]
    node = get_registry().get_node(sub["node_id"])
    if node is None or not node.alive or node.send is None:
        raise ConnectionError("im_node_unavailable")
    instance = str(ctx.get("instance_id") or ctx.get("bot_uuid") or "")
    if validated_source({**sub, "instance_id": instance}) != owner:
        raise PermissionError("binding_revoked")
    store.require_im_binding(owner, sub["channel"], sub["node_id"], ctx)
    caps = _channel_capabilities(sub, instance)
    base = configuration(owner)["effective_url"]
    group = ctx.get("chat_type") == "group"
    policy = group_policy({**ctx, "channel": sub["channel"], "chat_id": sub["chat_id"]}) if group else None
    if group and (not policy.get("enabled") or not policy.get("allow_execute")):
        raise PermissionError("group_policy_revoked")
    if sub["kind"] == "run_done":
        doc = run_store.get(sub["target_id"])
        if not doc or doc.get("owner_user_id") != owner or not doc.get("finished_at") or run_store.task_is_live(doc):
            raise ValueError("notification_source_unavailable")
        if group and not policy.get("disclose_results"):
            title = "本次测试任务已结束。详细结果请在私聊或 Workbench 查看。"
            return [{"text": title, "card": None}]
        pages = _notification_payloads(doc, sub["target_id"], base_url=base,
                    max_characters=caps["max_characters"], length_unit=caps["length_unit"])
        return [{"text": row["text"], "card": row["card"] if caps["cards"] else None} for row in pages]
    event = ctx.get("_workflow_event") or {}
    if not event.get("workflow_id") or not event.get("message"):
        raise ValueError("notification_source_unavailable")
    from mino_nexus.models.agent_workflow import AgentWorkflow
    from mino_nexus.core.database import session_scope

    with session_scope() as db:
        workflow = db.get(AgentWorkflow, (owner, event["workflow_id"]))
        config = (workflow.state.get("testing_notification") or {}) if workflow is not None else {}
        destination = config.get("destination") or {}
        if not config.get("enabled") or any(destination.get(key) != sub[key] for key in (
                "node_id", "channel", "chat_id", "sender_id")):
            raise PermissionError("workflow_notification_revoked")
        project_id = str(workflow.state.get("project_id") or "")
    message = event["message"]
    if group and not policy.get("disclose_results"):
        message = "测试计划状态已更新，详情请在私聊或 Workbench 查看。"
    if base and not group and project_id:
        message += "\n" + base.rstrip("/") + "/testing/projects/" + quote(project_id, safe="") + "?tab=tasks&taskView=workflow&workflow=" + quote(event["workflow_id"], safe="")
    return [{"text": _clip(message, caps["max_characters"], caps["length_unit"]), "card": None}]


def _deliver_one(sub, token, index, stop=None):
    from mino_nexus.assistant.assistant_gateway import send_to_chat

    try:
        plan = _delivery_plan(sub)
    except PermissionError:
        _state(sub, token, old="pending", state="revoked", index=index, reason="binding_revoked")
        return
    except Exception as exc:
        _state(sub, token, old="pending", state="pending", index=index, reason=type(exc).__name__)
        return
    digest = hashlib.sha256(json.dumps(plan, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if index >= len(plan) or not plan[index]["text"]:
        _state(sub, token, old="pending", state="blocked", index=index, reason="delivery_plan_invalid")
        return
    if stop is not None and stop.is_set():
        _state(sub, token, old="pending", state="pending", index=index)
        return
    try:
        store.require_im_binding(sub["user_id"], sub["channel"], sub["node_id"], sub["reply_ctx"])
    except PermissionError:
        _state(sub, token, old="pending", state="revoked", index=index, reason="binding_revoked")
        return
    except Exception as exc:
        _state(sub, token, old="pending", state="pending", index=index, reason=type(exc).__name__)
        return
    if not _state(sub, token, old="pending", state="submitting", index=index, plan_hash=digest):
        return
    try:
        receipt = send_to_chat(channel=sub["channel"], node_id=sub["node_id"], chat_id=sub["chat_id"],
            sender_id=sub["sender_id"], reply_ctx=sub["reply_ctx"], text=plan[index]["text"],
            delivery_id=f'notify-{sub["id"]}-{sub["target_id"]}-{index}', card=plan[index]["card"])
        if (not isinstance(receipt, dict) or receipt.get("outcome_unknown") is True or receipt.get("sent") is False
                or receipt.get("delivery_state") in ("pending", "unknown", "uncertain", "failed")):
            raise ValueError("delivery_receipt_missing")
    except Exception:
        # Provider errors without an affirmative never-started receipt are ambiguous.
        _state(sub, token, old="submitting", state="uncertain", index=index, reason="delivery_outcome_unknown")
        return
    _state(sub, token, old="submitting", state="done" if index + 1 == len(plan) else "pending", index=index)


def retry_pending_notifications(stop=None) -> int:
    from mino_nexus.platform.identity import execution_user

    retire_expired_notifications()
    deadline, processed = time.monotonic() + _TICK_BUDGET, 0
    for sub_id in _candidate_ids():
        if (stop is not None and stop.is_set()) or time.monotonic() >= deadline:
            break
        claim = _claim(sub_id)
        if claim is None:
            continue
        sub, token, index = claim
        with execution_user(sub["user_id"]):
            _deliver_one(sub, token, index, stop)
        processed += 1
    return processed


class NotificationWorker:
    def __init__(self):
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True, name="assistant-notify")

    def start(self):
        self.thread.start()
        return self

    def close(self):
        self.stop.set()
        wake()
        self.thread.join(1)
        return not self.thread.is_alive()

    def _loop(self):
        recovering = True
        while not self.stop.is_set():
            _WAKE.clear()
            try:
                if recovering:
                    recovering = retire_expired_notifications(startup=True) == _PAGE_SIZE
                if retry_pending_notifications(self.stop):
                    continue
            except Exception as exc:
                SLog.w(TAG, f"IM outbox cycle deferred: {type(exc).__name__}")
            if not self.stop.is_set():
                _WAKE.wait(2)
