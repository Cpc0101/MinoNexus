#!/usr/bin/env python3
"""Offline calibration contracts; synthetic evidence, no server or business DB."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_nexus.contract.agent_workflow import transition, summary
from mino_nexus.contract.workflow_calibration import update, key, probe_gate, project
from mino_nexus.contract.business_report import normalize_test_report
from mino_nexus.contract.workflow_paging import page

BASE = datetime(2026, 12, 2, tzinfo=timezone.utc)
def at(n): return (BASE + timedelta(seconds=n)).isoformat()
def rejects(fn, expected):
    try: fn()
    except ValueError as e: assert expected in str(e), (expected, str(e))
    else: raise AssertionError(expected)

def main():
    context = dict(path_id='project.create', uncertainty='entry_equivalence', app_id='app',
        platform='web', environment='test', surface='domestic', build='b1', role='member',
        tenant='tenant-A', locale='zh-CN', feature_flags_hash='f'*64, inputs_hash='a'*64)
    init = dict(scope='synthetic', source_read_id='read', expected_units=['A','B'],
        source={'kind':'fixture','reference':'offline','content_hash':'b'*64},
        target_matrix=[dict(case_ids=['A','B'], app_id='app', platform='web',
                            environment='test', surface='domestic', build='b1')],
        stage_time_budget_sec=10, total_time_budget_sec=30, time_budget_policy='hard')
    state, _ = transition(None, 'init', 'fixture', init, at(0))
    assert state['time_budget_policy'] == 'hard'
    args = dict(attempt_id='a1', unit='A', stage='authoring', action='find entry',
                evidence=['obs:1'], investigation_scope=context)
    state, result = transition(state,'start','fixture',args,at(0)); assert result['allowed']
    other = dict(args, attempt_id='a2', unit='B', action='different wording')
    _, result = transition(state,'start','fixture',other,at(1))
    assert result['reason'] == 'shared_investigation_in_progress'
    state['attempts'][0].update(outcome='blocked', finished_at=at(2), blocker='missing')
    _, result = transition(state,'start','fixture',other,at(3))
    assert result['reason'] == 'shared_blocker_without_new_evidence'
    changed = dict(context, tenant='tenant-B')
    _, result = transition(state,'start','fixture',dict(other, investigation_scope=changed),at(3))
    assert result['allowed']
    assert probe_gate(state, context, 'authoring', ['obs:2'], at(3)) is None
    _, result = transition(state,'start','fixture',dict(args, attempt_id='a3', evidence=['obs:2']),at(50))
    assert result['allowed']  # Time between attempts is not investigation time.
    spent = deepcopy(state); spent['attempts'][0]['finished_at']=at(11)
    _, result=transition(spent,'start','fixture',dict(args,attempt_id='a4',evidence=['obs:2']),at(12))
    assert result['reason']=='investigation_time_budget_exhausted'
    assert summary(spent,at(12))['coverage']['expected']==2
    legacy=deepcopy(spent); legacy.pop('time_budget_policy')
    _,result=transition(legacy,'start','fixture',dict(args,attempt_id='legacy',investigation_scope=None,evidence=['new']),at(12))
    assert result['allowed'] and result['time_budget']['policy']=='advisory'
    rejects(lambda: transition(state,'init','fixture',dict(init,time_budget_policy='advisory'),at(3)), 'policy differs')
    advisory, _ = transition(None, 'init', 'fixture', {k: v for k, v in init.items() if k != 'time_budget_policy'}, at(0))
    assert advisory['time_budget_policy'] == 'advisory'
    advisory['attempts'] = deepcopy(spent['attempts'])
    assert probe_gate(advisory, context, 'authoring', ['new'], at(12)) is None
    for index in range(7):
        advisory, result = transition(advisory, 'start', 'fixture',
            dict(args, attempt_id=f'continued-{index}', evidence=[f'new-{index}']), at(12 + index))
        assert result['allowed']
        advisory['attempts'][-1].update(outcome='progress', finished_at=at(13 + index))
    assert result['attempt_budget_warning'] == 'reference_attempt_count_exceeded'
    adjusted, _ = transition(spent, 'execution', 'fixture', {'execution': {
        'action': 'adjust_budget', 'expected_revision': 0, 'request_id': 'budget-audit',
        'reference': 'fixture-approval', 'note': 'Allow scoped investigation', 'time_budget_policy': 'advisory'}}, at(12))
    assert adjusted['attempts'] == spent['attempts'] and adjusted['source_read_id'] == spent['source_read_id']
    assert probe_gate(adjusted, context, 'authoring', ['new'], at(12)) is None
    rejects(lambda: key(dict(context,role='unknown')), 'unverified')
    rejects(lambda: key({k:v for k,v in context.items() if k!='tenant'}), 'invalid')
    # Cross-component report normalization preserves candidate count, not PASS.
    report=dict(version=1,run_purpose='authoring',counts=dict(total=0,pass_=0),
        items=[],items_truncated=False,attribution='',reason_code='',candidate_matches=1,
        model_usage=dict(calls=0,llm_calls=0,vlm_calls=0,elapsed_ms=0,total_tokens=0,usage_complete=True),
        auxiliary_assertions=dict(total=1,pass_=0))
    report['counts']={'total':0,'pass':0,'fail':0,'unknown':0,'not_run':0}
    report['auxiliary_assertions']={'total':1,'pass':0,'fail':0,'unknown':1}
    assert normalize_test_report(report)['candidate_matches']==1
    rejects(lambda: normalize_test_report(dict(report,candidate_matches=True)), 'record_report_invalid')
    # Source-locked CAS and approved exceptions cannot change coverage or expected text.
    state['obligation_index']={'A':[dict(id='E1',source_ref='E1',text='Member can create project')],
                               'B':[dict(id='E1',source_ref='E1',text='Member can create project')]}
    raw=dict(calibration_id='c1',request_id='req1',expected_revision=0,unit='A',
        source_ref='E1',kind='path_mapping',status='candidate',scope=context,
        expected='Member can create project',actual='New button opens form',evidence=['obs:1'],
        mapping=dict(control='project.new',flow='create',script_commit='c'*40,constraints='same role and create result'),
        affected_units=['A','B'])
    result=update(state,raw,at(1)); assert result['revision']==1 and not result['auto_skip']
    assert update(state,raw,at(2))==result
    rejects(lambda:update(state,dict(raw,actual='changed'),at(2)),'request_conflict')
    rejects(lambda:update(state,dict(raw,request_id='req2',expected_revision=0),at(2)),'revision_conflict')
    rejects(lambda:update(state,dict(raw,request_id='req2',expected_revision=1,expected='new expectation'),at(2)),'expected_mismatch')
    verify=dict(raw,request_id='req2',expected_revision=1,status='verified',receipt_id='receipt',evidence=['receipt'])
    rejects(lambda:update(state,verify,at(3)),'requires_formal_receipt')
    receipt=dict(receipt_id='receipt',evidence_bound=True,judged=True,status='passed',
                 script_commit='c'*40,target={k:context[k] for k in ('app_id','platform','environment','surface','build')},
                 inputs_hash='a'*64)
    state['execution_receipts']={'A':[receipt]}
    rejects(lambda:update(state,verify,at(3)),'requires_formal_receipt')
    state['_calibration_proof']=dict(receipt_id='receipt',control='project.new',source_ref='E1',scope_hash=key(context))
    assert update(state,verify,at(3))['status']=='verified'
    assert project(state,at(3))[0]['applicable']
    superseded=deepcopy(state);superseded['execution_receipts']['A'][0]['script_commit']='d'*40
    assert project(superseded,at(3))[0]['revalidation_reason']=='receipt_or_script_superseded'
    rejects(lambda:update(state,dict(verify,request_id='req3',expected_revision=2),at(4)),'create_new_revision')
    grown = deepcopy(state)
    grown['calibrations'][0]['history'] = [deepcopy(grown['calibrations'][0]['history'][0]) for _ in range(100)]
    invalid_grown = dict(verify, request_id='fresh-after-100', expected_revision=2, status='invalidated')
    assert update(grown, invalid_grown, at(4))['status'] == 'invalidated'
    assert len(grown['calibrations'][0]['history']) == 101
    invalid=dict(verify,request_id='req3',expected_revision=2,status='invalidated')
    assert update(state,invalid,at(4))['status']=='invalidated'
    from mino_nexus.contract.workflow_calibration import review
    reviewed_history = deepcopy(state)
    reviewed_history['calibrations'][0]['reviews'] = [{'request_id': str(i)} for i in range(100)]
    audit = dict(calibration_id='c1', request_id='fresh-review', expected_revision=3,
        decision='revoke', reason='Fixture review', reference='fixture-review', evidence=['fixture-proof'])
    assert len(review(reviewed_history, audit, at(5), 'fixture-owner')['reviews']) == 101
    view=summary(state,at(4))
    paged=page(view,section='calibrations',identity={'workflow_id':'fixture'},limit=1)
    assert paged['complete'] and paged['items'][0]['status']=='invalidated'
    assert len(state['expected_units'])==2
    print('PASS: candidate normalization, CAS/idempotence, immutable source, formal proof, scoped repetition, tenant isolation, hard/legacy budgets, coverage preservation, calibration paging')

if __name__=='__main__': main()
