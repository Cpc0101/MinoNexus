"""Synthetic receipts for offline state-contract checks; not business test evidence."""
from copy import deepcopy
from mino_nexus.core.protocol import execution_digest as digest

AT = '2026-11-29T00:00:00+00:00'
SOURCE = {'case_id':'C1','preconditions':'P1: Application is ready', 'steps':'S1: Open the application', 'expectations':'E1: READY is displayed'}


def task(task_id='task-fixture', *, sn='offline-phone', status='pass', case_id='C1'):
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
        doc = task('receipt-' + unit, case_id=unit, status=status)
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


def attach_plan(doc, plan):
    """Construct explicitly synthetic object receipts for offline admission smoke only."""
    case = doc['cases'][0]
    case['execution_contract']['verification_plan'] = deepcopy(plan)
    hash_value = digest(case['execution_contract'])
    case['contract_hash'] = case['execution_evidence']['contract_hash'] = hash_value
    case['test_report']['context']['contract_hash'] = hash_value
    status = 'pass' if case['status'] == 'pass' else 'fail'
    case['execution_evidence']['obligation_results'] = [{**{k: row[k] for k in ('id','source_ref','text')},
        'status':status,'expected':'READY','actual':'READY','observation_id':'obs-fixture','checker':'equal',
        'verification_binding':{'plan_hash':digest(plan),'object':row['object'],'triggers':[], 'observation_serial':2},
        'knowledge_refs':row['knowledge_refs']} for row in plan['items']]
    return doc
