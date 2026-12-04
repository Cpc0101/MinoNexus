#!/usr/bin/env python3
"""Offline quality-contract smoke; no device, server, model, or business database."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_nexus.contract.agent_workflow import coverage, transition
from mino_nexus.contract.case_receipts import project, require_verified_unit
from mino_nexus.contract.execution_report import task_report
from mino_nexus.core.protocol import execution_digest as digest

START = datetime(2026, 11, 24, tzinfo=timezone.utc)


def at(seconds):
    return (START + timedelta(seconds=seconds)).isoformat()


def rejects(action, message):
    try:
        action()
    except ValueError as exc:
        assert message in str(exc), str(exc)
    else:
        raise AssertionError(f"Expected rejection: {message}")


def workflow():
    return transition(None, "init", "quality", {'target_matrix': [{'case_ids': ["A", "B"], 'app_id':'fixture-app', 'platform':'android', 'environment':'test', 'surface':'', 'build':''}],
        "scope": "fixture only", "source_read_id": "fixture-read",
        "source": {"kind": "fixture", "reference": "offline"}, "expected_units": ["A", "B"],
        "stage_time_budget_sec": 10, "total_time_budget_sec": 30, "time_budget_policy": "advisory"}, at(0))[0]


AT = '2026-11-29T00:00:00+00:00'
SOURCE = {'case_id':'C1','preconditions':'P1: Application is ready', 'steps':'S1: Open the application', 'expectations':'E1: READY is displayed'}


def frozen_task(task_id='task-fixture', *, sn='offline-phone', status='pass', case_id='C1'):
    source = {**SOURCE, 'case_id':case_id}
    good=status=='pass'
    contract={'contract':'case_execution.v1','workflow_id':'fixture-workflow','source_read_id':'fixture-read','source_content_hash':'b'*64,
        'source_text':source,'source_text_hash':digest(source),'script_commit':'a'*40,
        'target':{'app_id':'fixture-app','platform':'android','environment':'test','surface':'','package':'com.example.fixture','build':'','sn':sn},
        'inputs_hash':digest({}),'environment_hash':'e'*64,'knowledge':{'as_of':AT,'context_id':'','context_hash':digest([]),'status':'checked','items':[],'required_refs':[]}}
    evidence={'contract':'case_evidence.v1','contract_hash':digest(contract),'source_text_hash':digest(source),'script_commit':'a'*40,
        'admission':{'checker':'scout_static.v1','scope_hash':'d'*64,'passed':True},'obligations':{'expected':1,'missing':[] if good else ['E1']},
        'atom_counts':{'total':1,'pass':int(good),'fail':int(not good),'unknown':0,'not_run':0},
        'knowledge':{'required_refs':[],'used_refs':[]},'tested_build':''}
    case={'case_id':case_id,'sn':sn,'platform':'android','script_path':f'tests/REQ/{case_id}.py','status':status,'session_id':task_id+'-session',
        'attempt_id':task_id+'-session','revision':'a'*40,'source_hash':'c'*64,'contract_hash':digest(contract),'source_text_hash':digest(source),
        'execution_contract':contract,'execution_target_id':digest(contract['target']),'inputs':{},'record_source':'scout','sealed':True,'case_body_started':True,
        'started_at':AT,'finished_at':AT,'run_purpose':'regression','last_event_seq':15,
        'assertions':{'total':2,'pass':2 if good else 1,'fail':0 if good else 1,'unknown':0},
        'source_coverage':{'expected':3,'covered':['P1','S1','E1'] if good else ['P1','S1'],'missing':[] if good else ['E1']},
        'reason_code':'' if good else 'assertion_failed','execution_evidence':evidence}
    context={k:case[k] for k in ('case_id','session_id','attempt_id','revision','source_hash','contract_hash','source_text_hash')}
    context['task_id']=task_id
    case['test_report']={'version':1,'run_purpose':'regression','context':context,
        'counts':{'total':1,'pass':int(good),'fail':int(not good),'unknown':0,'not_run':0},
        'items':[{'source_ref':'E1','title':'READY is displayed','expected':'READY','actual':'READY', 'status':'pass' if good else 'fail',
                  'observation_id':'obs-fixture','checker':'equal','event_seq':10,'obligations':[{'id':'E1','status':'pass' if good else 'fail'}]}],
        'items_truncated':False,'attribution':'' if good else 'suspected_product', 'reason_code':case['reason_code'],
        'model_usage':{'calls':0,'llm_calls':0,'vlm_calls':0,'elapsed_ms':0,'total_tokens':0,'usage_complete':True}}
    return {'task_id':task_id,'run_id':task_id,'owner_user_id':'fixture-owner','project_id':'fixture-project',
        'app_id':'fixture-app','env_profile':'test','env_surface':'','package':'com.example.fixture', 'revision':'a'*40,'status':'done',
        'started_at':AT,'execution_kind':'case','workflow_binding':{'workflow_id':'fixture-workflow','source_read_id':'fixture-read','source_content_hash':'b'*64},
        'cases':[deepcopy(case)],'device_targets':{sn:{'target_platform':'android','target_package':'com.example.fixture','target_surface':''}}}


def receipt_state(state, outcomes):
    """Synthetic admissions reduced through the production context/evidence checker."""
    from mino_nexus.contract.workflow_receipts import reduce_receipts
    state = deepcopy(state)
    state.setdefault('project_id', 'fixture-project')
    state['source']['content_hash'] = 'b'*64
    tasks = {}
    for index, (unit, status) in enumerate(outcomes.items(), 1):
        doc = frozen_task('receipt-' + unit, case_id=unit, status=status)
        doc['project_id'] = state['project_id']
        doc['workflow_binding'] = {'workflow_id':state['workflow_id'], 'source_read_id':state['source_read_id'], 'source_content_hash':'b'*64}
        case = doc['cases'][0]
        contract = case['execution_contract']
        contract.update(doc['workflow_binding'])
        case['contract_hash'] = case['execution_evidence']['contract_hash'] = digest(contract)
        case['test_report']['context']['contract_hash'] = digest(contract)
        state.setdefault('task_contexts', {})[doc['run_id']] = {'sequence':index, 'admitted_at':AT,
            'executions':[{'unit':unit, 'sn':case['sn'], 'target_id':case['execution_target_id'], 'target':contract['target'],
                'contract_hash':digest(contract), 'script_commit':contract['script_commit']}]}
        tasks[doc['run_id']] = doc
    dispositions, receipts = reduce_receipts(state, tasks, owner='fixture-owner')
    state.update(observed_dispositions=dispositions, execution_receipts=receipts)
    return state


def task():
    doc = frozen_task('task-fixture', case_id='A')
    doc['cases'][0].update(summary_version=7, detail_availability='available', elapsed_ms=12000,
                           summary='All original expectations checked')
    return doc


def check_workflow():
    state = workflow()
    _, initial = transition(state, "get", "quality", {}, at(0))
    assert initial["time_budget"]["remaining_sec"] == 30
    start = {"attempt_id": "a1", "unit": "A", "stage": "analysis", "action": "Read fixture source", "evidence": []}
    state, allowed = transition(state, "start", "quality", start, at(0))
    assert allowed["allowed"] and allowed["time_budget"]["remaining_sec"] == 30
    _, overdue = transition(state, "get", "quality", {}, at(11))
    assert overdue["time_budget"]["overdue_attempts"][0]["attempt_id"] == "a1"
    _, active = transition(state, "start", "quality", {**start, "attempt_id": "a2"}, at(11))
    assert not active["allowed"] and active["requires_visible_receipt"]
    request = {"question": "Which fixture endpoint applies?", "missing": "endpoint", "checked_sources": ["fixture source has no endpoint"], "affected_units": ["A"]}
    finish = {"attempt_id": "a1", "outcome": "blocked", "blocker": "endpoint_unknown", "help_request": request, "evidence": ["fixture endpoint absent"]}
    state, done = transition(state, "finish", "quality", finish, at(11))
    assert done["requires_visible_receipt"] and done["time_budget"]["used_sec"] == 11
    same, _ = transition(state, "finish", "quality", finish, at(12))
    assert same == state
    _, help_doc = transition(state, "get", "quality", {}, at(1000))
    assert help_doc["help_requests"][0]["question"] == request["question"]
    assert help_doc["time_budget"]["used_sec"] == 11  # between-attempt user wait is excluded
    _, rejected = transition(state, "start", "quality", {**start, "attempt_id": "a2"}, at(1001))
    assert rejected["reason"] == "repeated_blocker_without_evidence"
    assert not help_doc["coverage"]["all_verified"]
    verify = {"attempt_id": "v1", "unit": "A", "stage": "verification", "action": "正式执行", "evidence": ["task-1"], "task_id": "task-1"}
    state, _ = transition(state, "start", "quality", verify, at(12))
    state, done = transition(state, "finish", "quality", {**verify, "outcome": "failed", "blocker": "product_mismatch", "disposition": "product_mismatch"}, at(12))
    assert "A" in done["coverage"]["product_mismatch"] and "A" in done["coverage"]["next_units"] and "A" in done["coverage"]["verification_missing"]
    state, _ = transition(state, "start", "quality", {**verify, "attempt_id": "v2", "unit": "B", "evidence": ["task-2"]}, at(12))
    state, repair = transition(state, "finish", "quality", {**verify, "attempt_id": "v2", "unit": "B", "outcome": "failed", "blocker": "script_repair", "disposition": "script_repair", "evidence": ["task-2"], "task_id": "task-2"}, at(12))
    assert repair["coverage"]["script_repair"] == ["B"] and "B" in repair["coverage"]["next_units"]
    state, _ = transition(state, "start", "quality", {"attempt_id": "fix-b", "unit": "B", "stage": "authoring", "action": "修正定位", "evidence": ["新节点"]}, at(12))
    state, reopened = transition(state, "finish", "quality", {"attempt_id": "fix-b", "outcome": "complete", "evidence": ["新节点"]}, at(12))
    assert reopened["coverage"]["script_rerun"] == ["B"] and reopened["coverage"]["next_units"] == ["A", "B"]
    assert not reopened["coverage"]["testing_closed"]
    draft = {"finding_id": "bug-a", "kind": "bug", "strict": True, "case_id": "A", "title": "金额错误",
             "steps": "打开订单页", "case_text": "金额应为 10", "expected": "10", "actual": "12", "evidence": ["artifact:shot-1"]}
    state, saved = transition(state, "finding", "quality", {"finding": draft}, at(12))
    assert saved["finding"]["status"] == "editing" and saved["submitted"] is False
    rejects(lambda: transition(state, "finding", "quality", {"finding": {**draft, "title": "订单金额错误"}}, at(12)), "finding_revision_conflict")
    state, saved = transition(state, "finding", "quality", {"finding": {**draft, "title": "订单金额错误", "expected_revision": saved['finding']['revision'], "reason": "Correct reviewed title"}}, at(12))
    assert saved["finding"]["title"] == "订单金额错误" and len(saved["findings"]) == 1
    rejects(lambda: transition(state, "finding", "quality", {"finding": {**draft, "kind": "accepted_difference"}}, at(12)), "accepted difference")
    wording = {**draft, "finding_id": "wording-a", "strict": False, "title": "标题空格",
               "case_text": "标题「畅销好物」/「Best Sellers」", "expected": "Best Sellers", "actual": "Bestsellers"}
    rejects(lambda: transition(state, "finding", "quality", {"finding": wording}, at(12)), "joined words")
    state, accepted = transition(state, "finding", "quality", {"finding": {**wording, "kind": "accepted_difference", "strict": False}}, at(12))
    assert accepted["finding"]["kind"] == "accepted_difference"
    _, rerun_only = transition(state, "start", "quality", {**start, "attempt_id": "b1", "unit": "B"}, at(1001))
    assert not rerun_only["allowed"] and rerun_only["reason"] == "design_not_required"
    assert rerun_only["next"] == "case_run" and rerun_only["unit"] == "B"
    _, rerun_authoring = transition(state, "start", "quality", {**start, "attempt_id": "b2", "unit": "B", "stage": "authoring"}, at(1001))
    assert rerun_authoring["reason"] == "design_not_required"
    state, independent = transition(state, "start", "quality", {**start, "attempt_id": "b1", "unit": "A", "action": "Review remaining assertions"}, at(1001))
    assert independent["allowed"]
    state, _ = transition(state, "finish", "quality", {"attempt_id": "b1", "outcome": "progress", "evidence": ["fixture read"]}, at(1021))
    _, total = transition(state, "start", "quality", {**start, "attempt_id": "b2", "unit": "A", "stage": "authoring", "action": "Revise affected case"}, at(1022))
    assert total["allowed"] and total["budget_warning"] == "reference_time_exceeded"
    assert total["time_budget"]["policy"] == "advisory"
    assert total["time_budget"]["used_sec"] == 31
    rejects(lambda: transition(state, "init", "quality", {'target_matrix': [{'case_ids': ["A", "B"], 'app_id':'fixture-app', 'platform':'android', 'environment':'test', 'surface':'', 'build':''}], "scope": "fixture only", "source_read_id": "fixture-read",
        "source": {"kind": "fixture", "reference": "offline"}, "expected_units": ["A", "B"],
        "stage_time_budget_sec": 100}, at(1023)), "time budget differs")
    rejects(lambda: transition(None, "init", "quality", {'target_matrix': [{'case_ids': ["A"], 'app_id':'fixture-app', 'platform':'android', 'environment':'test', 'surface':'', 'build':''}], "stage_time_budget_sec": True, "scope": "fixture only",
        "expected_units": ["A"], "source_read_id": "fixture", "source": {"kind": "fixture", "reference": "offline"}}, at(0)), "Invalid time budgets")
    rejects(lambda: transition(state, "get", "quality", {}, "2026-11-24T00:00:00"), "timestamp")
    from mino_nexus.contract.step_pointer import compute_case_wall_budget_sec
    assert compute_case_wall_budget_sec({}) == 1800
    assert compute_case_wall_budget_sec({'wall_budget_sec': 2400}) == 2400
    legacy = deepcopy(state)
    legacy.pop("stage_time_budget_sec"); legacy.pop("total_time_budget_sec")
    _, legacy_doc = transition(legacy, "get", "quality", {}, at(1100))
    assert legacy_doc["time_budget"]["stage_limit_sec"] == 1800
    fresh = workflow()
    fresh, _ = transition(fresh, "start", "quality", start, at(0))
    rejects(lambda: transition(fresh, "finish", "quality", {**finish, "help_request": {**request, "affected_units": ["Z"]}}, at(1)), "affected_units")
    rejects(lambda: transition(fresh, "finish", "quality", {**finish, "outcome": "complete", "evidence": ["x"]}, at(1)), "blocked or deferred")
    rejects(lambda: transition(fresh, "finish", "quality", finish, at(-1)), "before it started")
    fresh, _ = transition(fresh, "finish", "quality", finish, at(1))
    fresh, _ = transition(fresh, "start", "quality", {**start, "attempt_id": "a2", "evidence": ["new fixture endpoint"]}, at(2))
    _, current = transition(fresh, "get", "quality", {}, at(2))
    assert not current["help_requests"]  # old question is not reported as a new active request
    observed = receipt_state(workflow(), {"B":"pass"})
    observed["observed_dispositions"]["A"] = "script_repair"
    view = coverage(observed)
    assert view["script_repair"] == ["A"] and view["formal_verified"] == 1 and "A" in view["next_units"] and "B" not in view["next_units"]
    report = workflow()
    rejects(lambda: transition(report, "report", "quality", {"final": True, "closeout": "通过：无"}, at(1)), "all_targets_judged")
    closeout = "通过：无\n可接受差异：SM-05 · Best Sellers · Bestsellers · 连写 · 已改用例\n缺陷草稿：无\n仍未测：无"
    _, sealed = transition(report, "report", "quality", {"final": False, "closeout": closeout}, at(1))
    assert "Bestsellers" in sealed["review_note"] and "Bestsellers" not in sealed["closeout"]
    assert sealed["reports"][-1]["snapshot"]["structured_conclusion"]["testing_closed"] is False
    rejects(lambda: transition(workflow(), "report", "quality", {"final": True, "closeout": closeout + "\nFAIL 12"}, at(1)), "all_targets_judged")
    wording = task()
    wording["cases"][0].update(status="blocked", reason_code="accepted_difference")
    wording["cases"][0]["accepted_differences"] = [{"expected": "Best Sellers", "actual": "Bestsellers"}]
    assert project(wording)["case_receipts"][0]["disposition"] == "accepted_difference"
    historical = task()
    historical["cases"][0]["status"] = "blocked"
    historical["cases"][0]["reason_code"] = "fact_unavailable"
    assert project(historical)["case_receipts"][0]["disposition"] == "precondition_historical"
    print("PASS: advisory elapsed budgets, extended single-execution default, active overdue, independent continuation, immutable budgets, wait exclusion, help validation, legacy defaults")


def check_receipts():
    doc = task()
    receipt = project(doc)["case_receipts"][0]
    assert receipt["status"] == "PASS" and receipt["formal_verdict"] == "PASS"
    assert project(doc)["case_receipts"][0]["receipt_id"] == receipt["receipt_id"]
    assert require_verified_unit(doc, "A") == [receipt["receipt_id"]]
    assert task_report(doc)["formal"]["passed"] == 1
    for mutate in (
        lambda c: c.update(sealed=False),
        lambda c: c["assertions"].update(fail=1),
        lambda c: c["source_coverage"].update(missing=["E1"]),
        lambda c: c["test_report"]["counts"].update(total=0, **{"pass": 0}),
        lambda c: c["test_report"]["counts"].update(not_run=1),
        lambda c: c["test_report"]["context"].update(source_hash="other"),
        lambda c: c["test_report"]["context"].update(attempt_id="other"),
        lambda c: c["test_report"]["context"].update(task_id="other"),
        lambda c: c.update(record_source="legacy"),
    ):
        incomplete = deepcopy(doc);mutate(incomplete["cases"][0])
        assert project(incomplete)["case_receipts"][0]["status"] == "UNVERIFIED"
        rejects(lambda: require_verified_unit(incomplete, "A"), "complete_scout_evidence")
    missing_expectation = deepcopy(doc)
    missing_expectation["cases"][0]["test_report"]["counts"] = {}
    assert task_report(missing_expectation)["formal"]["unverified"] == 1
    partial_multi = deepcopy(doc);other = deepcopy(doc["cases"][0]);other.update(sn="other-device", status="blocked")
    partial_multi["cases"].append(other)
    rejects(lambda: require_verified_unit(partial_multi, "A"), "complete_scout_evidence")
    rejects(lambda: require_verified_unit(doc, "B"), "complete_scout_evidence")
    for kind in ("debug", "prepare"):
        auxiliary = deepcopy(doc)
        if kind == "debug": auxiliary["execution_kind"] = "debug"
        else: auxiliary["source_context"] = {"purpose": "prepare"}
        assert project(auxiliary)["case_receipts"][0]["formal_verdict"] is None
        rejects(lambda: require_verified_unit(auxiliary, "A"), "complete_scout_evidence")
    live = deepcopy(doc);live["cases"][0]["status"] = "running"
    observed = project(live)
    assert observed["execution_pending"] and observed["status_issue"] and not observed["case_receipts"]
    updated = deepcopy(doc);updated["cases"][0]["summary_version"] += 1
    assert project(updated)["case_receipts"][0]["receipt_id"] != receipt["receipt_id"]
    updated["cases"][0].update(status="blocked", summary='password="fixture secret" token=fixture-token {"otp": "123456"} user=fixture@example.invalid Bearer fixture-bearer')
    safe = project(updated)["case_receipts"][0]
    assert all(value not in safe["text"] for value in ("fixture secret", "fixture-token", "123456", "fixture@example.invalid", "fixture-bearer"))
    evidence_update = deepcopy(doc); evidence_update["cases"][0]["last_evidence"] = "artifact:2"
    assert project(evidence_update)["case_receipts"][0]["receipt_id"] != receipt["receipt_id"]
    assert receipt["template_version"] == 2 and receipt["disposition"] == "verified"
    script_fail = deepcopy(doc)
    script_fail["cases"][0].update(status="fail", reason_code="locator_missing", tested_build="1.2.3 (10)")
    script_fail["cases"][0]["test_report"]["attribution"] = "automation"
    script_receipt = project(script_fail)["case_receipts"][0]
    assert script_receipt["disposition"] == "script_repair" and "1.2.3 (10)" in script_receipt["text"]
    product_fail = deepcopy(doc)
    product_fail["cases"][0].update(status="fail", reason_code="assertion_failed")
    product_fail["cases"][0]["test_report"]["attribution"] = "suspected_product"
    assert project(product_fail)["case_receipts"][0]["disposition"] == "product_mismatch"
    missing = deepcopy(doc)
    missing["cases"][0].update(status="blocked", reason_code="data_missing")
    assert project(missing)["case_receipts"][0]["disposition"] == "precondition"
    assert all(label in receipt["text"] for label in ("执行：", "环境：", "预期：", "实际：", "证据：", "可用性：", "原因码：", "下一步：", "回执："))
    live["cases"][0].update(summary="登录错误", error="密码错误", last_evidence="", evidence_summary="")
    assert project(live)["active_cases"][0]["last_evidence"] == ""
    blocked = deepcopy(doc); blocked["cases"][0].update(status="blocked", summary="部分断言通过，缺历史样本")
    assert project(blocked)["case_receipts"][0]["status"] == "BLOCKED"
    assert not project(doc)["delivery"]["acknowledged"]
    print("PASS: full-evidence verdict, terminal receipts, deterministic deduplication, incomplete/context-mismatched/multi-device rejection, purpose separation, status inconsistency, redaction")


if __name__ == "__main__":
    guide_source = (Path(__file__).resolve().parents[1] / "mino_nexus/assistant/agent_guide.py").read_text()
    assert '"policy": "advisory"' in guide_source and '"stage_time_budget_sec": 1800' in guide_source
    assert 'max(14400,expected_total*600)' in guide_source
    check_workflow()
    check_receipts()
    guide_source = (Path(__file__).resolve().parents[1] / "mino_nexus/assistant/agent_guide.py").read_text()
    assert "case_id | RUNNING" not in guide_source
    assert "不确定就输出 BLOCKED" not in guide_source
    assert "active_cases.status" in guide_source and "证据不足用 UNVERIFIED" in guide_source
    print("PASS: guide heartbeat uses real status, uncertainty does not imply missing prerequisites")
    print("Offline contracts only; no claim of real business-case verification or client delivery.")
