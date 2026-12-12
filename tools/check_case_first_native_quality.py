#!/usr/bin/env python3
"""Isolated HTTP regression for native delivery, standards and case-first tasks.

All database writes and mocked model responses stay in a temporary directory.
This does not execute a Scout case or connect to an external provider.
"""
import os,tempfile,json,copy,sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
base=Path(tempfile.mkdtemp(prefix='mino-product-verification-'))
os.environ['MINO_NEXUS_DATA_DIR']=str(base/'prod');os.environ['MINO_NEXUS_DEV_DATA_DIR']=str(base/'dev')
from fastapi import FastAPI
from fastapi.testclient import TestClient
import mino_nexus.models
from mino_nexus.core import database as db
from mino_nexus.platform.identity import execution_user
from mino_nexus.models.auth import User
from mino_nexus.models.project import Project,App
from mino_nexus.models.project_member import ProjectMember
from mino_nexus.api import rQuality,rAgentTasks,rAssistant,rRuntime
from mino_nexus.api.deps import current_session,project_maintainer
from mino_nexus.core.stable_digest import digest
from mino_nexus.casework.case_sources import resolve_successful_read
from mino_nexus.contract.case_first import project as attention
from mino_nexus.models.agent_workflow import AgentWorkflow
from mino_nexus.models.node import Node

db.register_bootstrap(lambda:None);db.ensure_db()
with db.session_scope() as session:
 session.add(Node(node_id='fixturenode', owner_user_id='owner'))
 session.add_all([User(user_id='owner',username='Owner'),User(user_id='member',username='Member'),User(user_id='outsider',username='Outsider'),Project(id='p',name='Fixture',created_by='owner'),App(id='app',name='Fixture App',project_id='p',platforms='web'),ProjectMember(project_id='p',user_id='member',added_by='owner',added_at_ms=1)])
app=FastAPI();app.include_router(rQuality.router);app.include_router(rAgentTasks.router,prefix='/assistant');app.include_router(rAssistant.router);app.include_router(rRuntime.router)
user='owner'
app.dependency_overrides[current_session]=lambda:{'user_id':user}
app.dependency_overrides[project_maintainer]=lambda:{'user_id':user}
client=TestClient(app)
checks=0

def call(method,path,body=None,status=200):
 global checks
 with execution_user(user):
  response=client.request(method,path,json=body) if body is not None else client.request(method,path)
 if response.status_code!=status:raise AssertionError((method,path,response.status_code,response.text))
 checks+=1
 return response.json().get('data',response.json())

q='/project/p/quality'
standards=call('GET',q+'/standards');assert len(standards['presets'])==8
profile={'request_id':'profile-1','profile_id':'custom','expected_revision':0,'kind':'case','name':'Team case','reference':'','personal':False,'rules':{'required':['title','steps','expected','environment'],'fields':{'title':{'type':'text'},'steps':{'type':'list'},'expected':{'type':'list'},'environment':{'type':'text'}},'quality':{'paired_steps':True},'operations':{'update':{'reason_required':True},'archive':{'reason_required':True}},'instructions':'Use current source.'}}
p1=call('POST',q+'/standards',profile);assert call('POST',q+'/standards',profile)==p1
call('POST',q+'/standards/select',{'kind':'case','profile_id':'custom','revision':1})
call('POST',q+'/cases',{'request_id': 'case-'+str(checks), 'content':{'title':'A','steps':['tap'],'expected':['shown']}},422)
case_body={'request_id':'case-create','content':{'title':'A','steps':['tap'],'expected':['shown'],'environment':'test'}}
case=call('POST',q+'/cases',case_body)
assert call('POST',q+'/cases',case_body)==case
call('POST',q+'/cases',{**case_body,'content':{**case_body['content'],'title':'conflict'}},409)
assert case['standard']['revision']==1
profile2={**profile,'request_id':'profile-2','expected_revision':1,'rules':copy.deepcopy(profile['rules'])};profile2['rules']['required'].append('priority')
p2=call('POST',q+'/standards',profile2)
call('POST',q+'/standards/select',{'kind':'case','profile_id':'custom','revision':2})
updated=call('POST',q+'/cases',{'request_id':'case-update', 'case_id':case['case_id'],'expected_updated_at':case['updated_at'],'reason':'clarification','content':{'title':'A changed','steps':['tap'],'expected':['shown'],'environment':'test'}});assert updated['standard']['revision']==1
archived=call('POST',q+'/cases/'+case['case_id']+'/lifecycle',{'expected_updated_at':updated['updated_at'],'operation':'archive','reason':'retired'});assert archived['lifecycle']=='deprecated'
restored=call('POST',q+'/cases/'+case['case_id']+'/lifecycle',{'expected_updated_at':archived['updated_at'],'operation':'restore','reason':'returned'});assert restored['lifecycle']=='active'
call('POST',q+'/cases/'+case['case_id']+'/lifecycle',{'expected_updated_at':archived['updated_at'],'operation':'archive','reason':'stale'},409)
user='member';other=call('GET',q+'/standards');assert other['effective']['case']['profile_id']=='case:minimal';user='outsider';call('GET',q+'/standards',status=404);user='owner'
defect={'request_id':'defect-1','operation':'create','content':{'title':'Mismatch','steps':'tap','expected':'shown','actual':'hidden','evidence':['scout:observation/1']}}
d=call('POST',q+'/defects',defect);assert call('POST',q+'/defects',defect)==d
closed=call('POST',q+'/defects',{'request_id':'defect-close','artifact_id':d['artifact_id'],'expected_revision':1,'operation':'close','reason':'fixed and verified'});assert closed['status']=='closed'
reopened=call('POST',q+'/defects',{'request_id':'defect-reopen','artifact_id':d['artifact_id'],'expected_revision':2,'operation':'reopen','reason':'regression'});assert reopened['status']=='draft'
history=call('GET',q+'/defects/'+d['artifact_id']);assert len(history['history'])==3
call('POST',q+'/defects',{**defect,'request_id':'defect-bad','content':{**defect['content'],'actual':'shown'}},422)
table=[['id','title','pre','steps','expected'],['TC-2','First','','Tap','Shown'],['TC-1','Second','','Open','Ready']]
source={'request_id':'source-1','provider':'lark','source_ref':'https://example.test/sheet','source_revision':'original-r1','content_hash':digest(table),'completeness':'complete','expected_units':['TC-2','TC-1'],'table':table,'columns':{'external_case_no':0,'name':1,'precondition':2,'steps_raw':3,'expected_raw':4},'header_rows':1,'app_id':'app','platform':'web'}
call('POST',q+'/external/sources',{**source,'completeness':'partial'},422)
call('POST',q+'/external/sources',{**source,'content_hash':'0'*64},422)
call('POST',q+'/external/sources',{**source,'expected_units':['TC-1','TC-2']},422)
src=call('POST',q+'/external/sources',source);assert src['status']=='received',src
assert call('POST',q+'/external/sources',source)==src
read=src['receipt']['read_id'];call('GET',q+'/external/receipts/source-1')
with execution_user(user): canonical=resolve_successful_read(read,user)
wf=call('POST','/assistant/workflows/w/init',{'scope':'Fixture source','source_read_id':read,'target_matrix':[{'app_id':'app','platform':'web','environment':'test','surface':'web','build':'b1','case_ids':['TC-1','TC-2']}]})
assert wf['attention']['current_case_id']=='TC-2',wf['attention']
assert wf['coverage']['expected']==2
start=call('POST','/assistant/agent-tasks/t/start',{'project_id':'p','title':'Fixture task','scope':'Fixture source','environment':'test'})
call('POST','/assistant/agent-tasks/t/link',{'kind':'workflow','reference':'w','event_id':'link-1'})
question={'event_id':'q-1','question_id':'q1','question':'Which account has purchase history?','missing':'A historical order is required','category':'data','workflow_id':'w','affected_units':['TC-2'],'needed_answer':'An account reference with history','independent_actions':['Continue TC-1'],'blocks_task':False}
qs=call('POST','/assistant/agent-tasks/t/question',question);assert qs['reported_status']=='running'
assert call('POST','/assistant/agent-tasks/t/question',{**question,'question_id':'q2','event_id':'q-2'})['deduplicated_question_id']=='q1'
call('POST','/assistant/agent-tasks/t/answer',{'event_id':'answer-1','question_id':'q1','question_revision':1,'answer':'account:fixture'})
call('POST','/assistant/agent-tasks/t/answer',{'event_id':'answer-stale','question_id':'q1','question_revision':1,'answer':'different'},409)
inbox=call('GET','/assistant/agent-tasks/t/inbox');assert inbox['answers'][0]['answer']=='account:fixture'
call('POST','/assistant/agent-tasks/t/acknowledge',{'event_id':'ack-1','question_id':'q1'})
call('POST','/assistant/agent-tasks/t/verify_answer',{'event_id':'verify-bad','question_id':'q1','accepted':True,'summary':'checked'},409)
verified=call('POST','/assistant/agent-tasks/t/verify_answer',{'event_id':'verify-1','question_id':'q1','accepted':True,'summary':'Historical order observed','evidence':['scout:observation/fixture']});assert verified['questions'][0]['status']=='resolved'
with db.session_scope() as session: assert session.get(AgentWorkflow,('owner','w')).state['business_gaps']['t:q1']['status']=='resolved'
call('POST','/assistant/agent-tasks/t/question',{**question,'event_id':'q-internal','question_id':'qi','missing':'session_id'},409)
heartbeat_before=call('GET','/assistant/agent-tasks/t')['supervision']['last_progress_at'];call('POST','/assistant/agent-tasks/t/heartbeat',{});assert call('GET','/assistant/agent-tasks/t')['supervision']['last_progress_at']==heartbeat_before
binding=call('POST','/assistant/workflows/w/script-binding',{'unit':'TC-2','environment':'test','script_path':'tests/req/TC-2.py','script_revision':'a'*40,'request_id':'binding-1','evidence':['repo:commit:a/file']});assert binding['binding']['unit']=='TC-2'
call('POST','/runtime/cli/query',{'plugin':'feishu','command':['wiki','+node-get'],'options':{}},410)
call('POST','/runtime/figma/read',{'url':'https://www.figma.com/design/abcdef/demo'},410)
call('POST',q+'/external/writes',{'request_id':'write-1','provider':'lark','source_ref':'object:1','operation':'update','status':'verified','write_reference':'request:1','readback_reference':'read:1','expected_hash':'a'*64,'actual_hash':'a'*64})
call('POST',q+'/external/writes',{'request_id':'write-bad','provider':'lark','source_ref':'object:1','operation':'update','status':'verified','write_reference':'request:1','readback_reference':'read:1'},422)
from mino_nexus.core.protocol import expectation_obligations
from mino_nexus.casework.workflow_gate import require_run_scope, RunScopeRejected

def plan(unit):
 text=canonical['case_sources'][unit]['text']
 return {'review_ref':'fixture:source-review', 'items':[
  {**atom,'source_ref':ref,'object':{'app_key':'app','control':'result','field':'text','text':atom['text']},'triggers':[],'knowledge_refs':[]}
  for ref,atoms in expectation_obligations(text['expectations']).items() for atom in atoms]}

call('POST','/assistant/workflows/w/plan',{'unit':'TC-2','verification_plan':plan('TC-2')})
with execution_user(user):
 admission=require_run_scope(user,'w',project_id='p',targets=[{'case_ids':['TC-2']}],environment='test',revision='a'*40)
 assert admission['requested_units']==['TC-2'] and len(admission['expected_units'])==2
with db.session_scope() as session:
 state=session.get(AgentWorkflow,('owner','w')).state
 assert 'TC-1' not in state.get('incremental_bindings',{}).get('test',{}) and 'TC-1' not in state['verification_plans']
call('POST','/assistant/workflows/w/script-binding',{'unit':'TC-1','environment':'test','script_path':'tests/req/TC-1.py','script_revision':'b'*40,'request_id':'binding-second','evidence':['repo:commit:b/file']})
call('POST','/assistant/workflows/w/plan',{'unit':'TC-1','verification_plan':plan('TC-1')})
question3={**question,'event_id':'question-3','question_id':'q3','question':'Which product state applies?','missing':'Product state undefined','category':'requirement','conditions':'build:b1 role:fixture'}
call('POST','/assistant/agent-tasks/t/question',question3)
with execution_user(user):
 independent=require_run_scope(user,'w',project_id='p',targets=[{'case_ids':['TC-1']}],environment='test',revision='b'*40)
 assert independent['requested_units']==['TC-1']
 try:require_run_scope(user,'w',project_id='p',targets=[{'case_ids':['TC-2']}],environment='test',revision='a'*40)
 except RunScopeRejected as exc:assert exc.reason_code=='workflow_business_answer_verification_required'
 else:raise AssertionError('Business gap did not prevent affected-case admission')
execution=call('GET','/assistant/workflows/w?section=execution')
assert execution['next_action']['case_id']=='TC-1',execution
call('POST','/assistant/agent-tasks/t/answer',{'event_id':'answer-3','question_id':'q3','question_revision':1,'answer':'State A'})
execution=call('GET','/assistant/workflows/w?section=execution');assert execution['next_action']['action']=='verify_business_answer',execution
ack3=call('POST','/assistant/agent-tasks/t/acknowledge',{'event_id':'ack-3','question_id':'q3','question_revision':2})
assert call('POST','/assistant/agent-tasks/t/acknowledge',{'event_id':'ack-3','question_id':'q3','question_revision':2})['questions']==ack3['questions']
rejected=call('POST','/assistant/agent-tasks/t/verify_answer',{'event_id':'reject-3','question_id':'q3','question_revision':3,'accepted':False,'summary':'Observed state differs','evidence':['fixture:business-readback-rejected']})
q3=next(q for q in rejected['questions'] if q['question_id']=='q3');assert q3['status']=='open' and not q3['answer'] and q3['answer_history']
call('POST','/assistant/agent-tasks/t/answer',{'event_id':'answer-3-corrected','question_id':'q3','question_revision':4,'answer':'State B'})
call('POST','/assistant/agent-tasks/t/acknowledge',{'event_id':'ack-3-corrected','question_id':'q3','question_revision':5})
verify3={'event_id':'verify-3','question_id':'q3','question_revision':6,'accepted':True,'summary':'State B read back','evidence':['fixture:business-readback-valid']}
resolved=call('POST','/assistant/agent-tasks/t/verify_answer',verify3)
assert call('POST','/assistant/agent-tasks/t/verify_answer',verify3)['questions']==resolved['questions']
call('POST','/assistant/agent-tasks/t/acknowledge',{'event_id':'invalid-ack-resolved','question_id':'q3'},409)
call('POST','/assistant/agent-tasks/t/event',{'event_id':'progress-1','status':'running','summary':'Current source was reviewed','evidence':['fixture:source-review-1']})
progress=call('GET','/assistant/agent-tasks/t')['supervision']['last_progress_at'];assert progress
call('POST','/assistant/agent-tasks/t/heartbeat',{'evidence':['fixture:not-progress']})
call('POST','/assistant/agent-tasks/t/event',{'event_id':'repeat-evidence','summary':'Different wording, same evidence','evidence':['fixture:source-review-1']})
assert call('GET','/assistant/agent-tasks/t')['supervision']['last_progress_at']==progress
paused=call('POST','/assistant/agent-tasks/t/event',{'event_id':'pause','status':'paused','summary':'Pause subsequent calls'});assert paused['lifecycle_status']=='paused'
call('POST','/assistant/agent-tasks/t/heartbeat',{})
assert call('GET','/assistant/agent-tasks/t')['lifecycle_status']=='paused'
call('POST','/assistant/agent-tasks/t/event',{'event_id':'late-running','status':'running','summary':'Late progress while paused'})
assert call('GET','/assistant/agent-tasks/t')['lifecycle_status']=='paused'
paused_rev=call('GET','/assistant/agent-tasks/t')['revision']
call('POST','/assistant/agent-tasks/t/resume',{'event_id':'resume','status':'running','expected_revision':paused_rev,'summary':'Allow subsequent calls'})
assert call('GET','/assistant/workflows/w')['coverage']['formal_verified']==0
user='member';call('GET','/assistant/agent-tasks/t',status=404);call('POST',q+'/standards/select',{'kind':'case','profile_id':'custom','revision':1},404);user='owner'
call('POST',q+'/standards/select',{'kind':'case','profile_id':'custom','revision':2,'personal':True},404)
with db.session_scope() as session:session.add(Project(id='p2',name='Second Fixture',created_by='owner'))
personal={**profile,'profile_id':'personal-case','request_id':'personal-profile','personal':True}
call('POST',q+'/standards',personal)
call('POST',q+'/standards/select',{'kind':'case','profile_id':'personal-case','revision':1,'personal':True})
assert call('GET','/project/p2/quality/standards')['effective']['case']['profile_id']=='personal-case'
# The in-flight workflow keeps its original standard even after selection changes.
with db.session_scope() as session:assert session.get(AgentWorkflow,('owner','w')).state['standards']['case']['revision']==2
mapped={'request_id':'mapped-profile','profile_id':'localized','kind':'case','name':'Localized','rules':{'required':['标题','步骤','预期'],'fields':{'标题':{'type':'text'},'步骤':{'type':'list'},'预期':{'type':'list'}},'mapping':{'title':'标题','steps':'步骤','expected':'预期'},'quality':{'paired_steps':True}}}
call('POST',q+'/standards',mapped)
mapped_case=call('POST',q+'/cases',{'request_id':'mapped-case','profile_id':'localized','profile_revision':1,'content':{'标题':'中文标题','步骤':['操作'],'预期':['结果']}})
assert mapped_case['name']=='中文标题' and mapped_case['standard_fields']['标题']=='中文标题'
call('POST',q+'/standards',{**mapped,'request_id':'bad-field-rule','profile_id':'bad','rules':{'required':[{}]}},422)
# Native write reconciliation retains the original uncertain receipt and never calls the provider.
unknown={'request_id':'write-unknown','provider':'lark','source_ref':'object:1','operation':'update','status':'unknown','write_reference':'request:original','expected_hash':'c'*64}
call('POST',q+'/external/writes',unknown)
resolution={**unknown,'request_id':'write-resolution','status':'verified','reconciles_request_id':'write-unknown','actual_hash':'c'*64,'readback_reference':'read:original'}
call('POST',q+'/external/writes',resolution)
assert call('GET',q+'/external/receipts/write-unknown')['reconciliations'][0]['status']=='verified'
call('POST',q+'/external/writes',{**resolution,'request_id':'wrong-original','write_reference':'request:new'},409)
call('POST',q+'/external/writes',{**resolution,'request_id':'forged-formal','workflow_id':'w','case_id':'TC-2','receipt_set_hash':'a'*64},409)
# Complete Figma content is validated after chunk assembly, not just on unchunked reads.
snapshot={'schema_version':1,'kind':'figma','file_key':'ABCDEF','version':'v1','test_result':'not_executed','business_rules':'not_inferred','scope':{'kind':'selected_nodes','complete':True,'whole_file':False,'root_ids':['1:1']},'nodes':[{'id':'1:1','source_ref':{'file_key':'ABCDEF','version':'v1','node_id':'1:1'}}],'interactions':[],'flow_starting_points':[],'gaps':[]}
snapshot['content_hash']=digest(snapshot)
content=json.dumps(snapshot,ensure_ascii=False,sort_keys=True,separators=(',',':'))
figma={'request_id':'figma-complete','title':'Design fixture','source_url':'https://www.figma.com/design/ABCDEF/Fixture?node-id=1-1','content':content,'completeness':'complete','provenance':{'kind':'figma','version':'v1'}}
call('POST',q+'/documents',figma)
call('POST',q+'/documents',{**figma,'request_id':'figma-wrong-version','provenance':{'kind':'figma','version':'v2'}},409)
import hashlib
cut=len(content)//2
partial=call('POST',q+'/documents',{**figma,'request_id':'figma-chunk-1','content':content[:cut],'content_offset':0,'content_total_chars':len(content),'content_sha256':hashlib.sha256(content.encode()).hexdigest(),'completeness':'partial'})
call('POST',q+'/documents',{**figma,'request_id':'figma-chunk-2-bad','document_id':partial['document_id'],'expected_revision':partial['revision'],'content':content[cut:],'content_offset':cut,'content_total_chars':len(content),'content_sha256':hashlib.sha256(content.encode()).hexdigest(),'provenance':{'kind':'figma','version':'v2'}},409)
call('POST','/assistant/workflows/w/sheet-writeback/TC-2',{'app_id':'app','environment':'test','sheet_id':'sheet','spreadsheet_token':'token','result_column':'F','result_header':'Result'},410)
from mino_nexus.assistant.workflow_execution_view import _writeback
candidate=_writeback([{'status':'passed','disposition':'verified','judged':True,'executed':True,'evidence_bound':True,'receipt_id':'fixture:receipt','finished_at':'2026-12-04T00:00:00Z','execution_started':True}],{},wf['source'])
assert candidate['provider']=='lark' and candidate['source_ref']==source['source_ref']
# Old Scout versions cannot re-enable provider execution or mutate credentials.
for provider in ('feishu', 'meego', 'figma'):
 kind = 'mcp' if provider == 'figma' else 'cli'
 for action in ('install', 'remove', 'config'):
  call('POST', '/runtime/nodes/fixturenode/plugins/'+action, {'kind':kind, 'plugin_id':provider}, 410)
 call('POST', '/runtime/nodes/fixturenode/plugins/call', {'capability_id': 'plugin.mcp.figma' if provider == 'figma' else 'plugin.cli.'+provider}, 410)
for capability in ('node.plugin_config', 'node.plugin_install', 'node.plugin_remove'):
 call('POST', '/runtime/nodes/fixturenode/plugins/call', {'capability_id':capability, 'params':{'class':'cli','id':'feishu'}}, 410)
call('POST', '/runtime/nodes/fixturenode/plugins/call', {'capability_id':'node.tool_task_submit', 'params':{'tool_id':'cli.meego'}}, 410)
for plugin in ('cli.feishu', 'cli.meego'):
 call('POST', '/runtime/plugins/install', {'node_id':'fixturenode', 'plugin':plugin}, 410)
# Distinct tailored presets are not alias names for the same rules.
from mino_nexus.contract.quality_standards import presets, freeze, validate
variants = [p for p in presets() if p['kind']=='case']
assert len({json.dumps(p['rules'],sort_keys=True) for p in variants}) == 5
paired = freeze(next(p for p in variants if p['profile_id']=='case:ieee-829-1998'))
assert any(i['code']=='step_expectation_count' for i in validate(paired, {'title':'Fixture','steps':'one\ntwo','expected':'one'})['issues'])
# The built-in generator receives the selected immutable standard, never drops
# ready drafts because another case lacks facts, and retains localized mapping.
from mino_nexus.casework.qa import qa_cover
from mino_nexus.casework.case_store import list_cases
real_ask = qa_cover._ask_json
seen_payloads = []
def fixture_ask(job, user_payload):
 seen_payloads.append(json.loads(user_payload))
 return {'cases':[
  {'case_id':'generated-ready','platform':'web','standard_fields':{'标题':'可生成','步骤':['执行'],'预期':['结果']}},
  {'case_id':'generated-gap','platform':'web','standard_fields':{'标题':'缺少预期','步骤':['执行']}}
 ]}, {}
qa_cover._ask_json = fixture_ask
try:
 with execution_user(user):
  call('POST', q+'/standards/select', {'kind':'case','profile_id':'localized','revision':1})
  generated = qa_cover.tick(qa_process={'requirements':[{'id':'requirement-fixture','title':'Fixture','source_text':'Observable source'}]}, project_id='p', jobs=['draft_cases'])
  saved = list_cases('p','requirement-fixture')
 assert seen_payloads[0]['case_standard']['profile_id']=='localized'
 assert len(saved)==1 and saved[0]['name']=='可生成' and saved[0]['standard']['profile_id']=='localized'
 assert generated['qa_process']['requirements'][0]['draft_questions'][0]['affected_units']==['generated-gap']
 assert any(a['action']=='ask_user' for a in generated['actions'])
finally:
 qa_cover._ask_json = real_ask
# Attention honors explicit ordering and reserves a preview slot for a ready
# case even when earlier questions exceed the bounded item limit.
reverse = call('GET', '/assistant/workflows/w?section=execution&case_order=source_desc')
assert reverse['next_action']['case_id']=='TC-1', reverse
many_ids = [f'C{i:02}' for i in range(1,22)]
many_table = [table[0]] + [[unit,unit,'','Tap','Shown'] for unit in many_ids]
many_source = {**source,'request_id':'source-many','table':many_table,'expected_units':many_ids,'content_hash':digest(many_table)}
many = call('POST', q+'/external/sources', many_source)
call('POST', '/assistant/workflows/many/init', {'scope':'Many fixtures','source_read_id':many['receipt']['read_id'],
    'target_matrix':[{'app_id':'app','platform':'web','environment':'test','surface':'web','build':'b1','case_ids':many_ids}]})
with db.session_scope() as session:
 row=session.get(AgentWorkflow,('owner','many'));value=copy.deepcopy(row.state)
 value['business_gaps']={unit:{'status':'open','affected_units':[unit],'question_id':'question-'+unit,'agent_task_id':'fixture'} for unit in many_ids[:20]}
 row.state=value
many_view = call('GET', '/assistant/workflows/many?section=execution&limit=20')
assert many_view['next_action']['case_id']=='C21' and any(i['case_id']=='C21' for i in many_view['items']), many_view
package = call('GET', '/assistant/workflows/many?section=work_package&limit=20')
assert package['next_action']['case_id']=='C21', package
assert package['source_case']['content_hash'] and package['source_case']['source_ref']==many_source['source_ref']
assert digest(package['source_case']['text'])==package['source_case']['text_hash']
# Smoke selection preserves the full source manifest with case-first bindings.
with db.session_scope() as session:
 row=session.get(AgentWorkflow,('owner','w')); original_state=copy.deepcopy(row.state); value=copy.deepcopy(row.state)
 value['selection']={'kind':'smoke','case_ids':['TC-1']};row.state=value
with execution_user(user):
 smoke=require_run_scope(user,'w',project_id='p',targets=[{'case_ids':['TC-1']}],environment='test',revision='b'*40)
 assert smoke['requested_units']==['TC-1'] and len(smoke['expected_units'])==2
with db.session_scope() as session:
 row=session.get(AgentWorkflow,('owner','w'));value=copy.deepcopy(original_state)
 value['execution_policy']['blocked_policy']='strict_wait'
 value['business_gaps']['strict-fixture']={'status':'open','affected_units':['TC-2'],'question_id':'strict-fixture','agent_task_id':'fixture'}
 row.state=value
with execution_user(user):
 try:require_run_scope(user,'w',project_id='p',targets=[{'case_ids':['TC-1']}],environment='test',revision='b'*40)
 except RunScopeRejected as exc:assert exc.reason_code=='workflow_strict_wait'
 else:raise AssertionError('strict_wait admitted a later independent case')
with db.session_scope() as session:session.get(AgentWorkflow,('owner','w')).state=original_state
# Whole-task gaps must block every case even when their display scope lists one.
with db.session_scope() as session:
 row=session.get(AgentWorkflow,('owner','w'));value=copy.deepcopy(original_state)
 value['business_gaps']['global-fixture']={'status':'open','affected_units':['TC-2'],'blocks_task':True,
                                        'question_id':'global-fixture','agent_task_id':'fixture'}
 row.state=value
with execution_user(user):
 try:require_run_scope(user,'w',project_id='p',targets=[{'case_ids':['TC-1']}],environment='test',revision='b'*40)
 except RunScopeRejected as exc:assert exc.reason_code=='workflow_business_answer_verification_required'
 else:raise AssertionError('Whole-task business gap admitted an unrelated case')
with db.session_scope() as session:session.get(AgentWorkflow,('owner','w')).state=original_state
# A failed source import atomically rolls back its cases/snapshot, retaining only
# the failure receipt. A replay does not retry the failed import.
from unittest.mock import patch
from mino_nexus.casework import case_sources
from mino_nexus.models.case_source import CaseSource
with db.session_scope() as session:before_sources=session.query(CaseSource).count()
original_finish=case_sources.finish
def fail_after_finish(*args,**kwargs):
 original_finish(*args,**kwargs)
 raise RuntimeError('synthetic post-snapshot failure')
failed_args={**source,'request_id':'atomic-failure'}
with patch.object(case_sources,'finish',side_effect=fail_after_finish):
 failed=call('POST',q+'/external/sources',failed_args)
assert failed['status']=='failed'
with db.session_scope() as session:assert session.query(CaseSource).count()==before_sources
assert call('POST',q+'/external/sources',failed_args)==failed
# Native formal candidates aggregate all required environments; a pending
# environment prevents delivery. These are synthetic receipts, not device PASS.
from mino_nexus.assistant.workflow_execution_view import formal_writebacks
from mino_nexus.contract.workflow_results import source_index
multi=copy.deepcopy(original_state)
second={**multi['target_matrix'][0],'environment':'pre'};multi['target_matrix'].append(second)
multi['obligation_index']=source_index(canonical['case_sources'])
multi['observed_dispositions']={unit:'verified' for unit in multi['expected_units']}
for unit in multi['expected_units']:
 multi['execution_receipts'][unit]=[]
 for target in multi['target_matrix']:
  atoms=[{**a,'status':'pass','expected':a['text'],'actual':a['text'],'observation_id':'fixture-observation'} for a in multi['obligation_index'][unit]]
  multi['execution_receipts'][unit].append({'unit':unit,'target':{k:v for k,v in target.items() if k!='case_ids'},
      'target_id':unit+target['environment'],'inputs_hash':'fixture','status':'passed','disposition':'verified',
      'executed':True,'judged':True,'implemented':True,'evidence_bound':True,'receipt_id':'fixture-'+unit+target['environment'],
      'finished_at':'2026-12-04T00:00:00Z','execution_started':True,'obligation_results':atoms})
aggregated=formal_writebacks(multi,canonical,case_id='TC-2')
assert len(aggregated)==1 and aggregated[0]['receipt_count']==2, aggregated
multi['execution_receipts']['TC-2'][1]['judged']=False
assert not formal_writebacks(multi,canonical,case_id='TC-2')
# Historical unknown writes have an identity-checked native read-only bridge.
from mino_nexus.models.workflow_sheet_writeback import WorkflowSheetWriteback
from mino_nexus.contract.native_reconciliation import legacy_context, reconciled
legacy_binding={'project_id':'p','case_id':'TC-2','source_read_id':read,'receipt_set_hash':'e'*64,
                'verdict':'passed','result_cell':'F2','text':'original result'}
with db.session_scope() as session:
 session.add(WorkflowSheetWriteback(id='legacy-unknown',slot='fixture',owner_user_id='owner',workflow_id='w',case_id='TC-2',
                                  status='unknown',binding=legacy_binding,updated_at='2026-12-04T00:00:00Z'))
legacy=call('GET',q+'/external/receipts/legacy-unknown')['receipt']
unknown_view=call('GET','/assistant/workflows/w')
assert unknown_view['delivery_blocked'] and any(r['request_id']=='legacy-unknown' for r in unknown_view['unresolved_native_writes'])
from mino_nexus.contract.workflow_delivery import seal_report
from mino_nexus.assistant.workflow_sheet_writeback import sync_native_uncertainty
sealed=copy.deepcopy(multi)
sealed['execution_receipts']['TC-2'][1]['judged']=True
with db.session_scope() as session:sync_native_uncertainty(session,'owner',sealed)
try:seal_report(sealed,'2026-12-04T00:01:00Z',final=True)
except ValueError as exc:assert str(exc)=='native_write_original_reconciliation_required',str(exc)
else:raise AssertionError('Final report sealed before retained unknown write reconciliation')
legacy_args={k:legacy[k] for k in ['workflow_id','case_id','provider','source_ref','receipt_set_hash','verdict','operation','write_reference','expected_hash','reconciles_request_id']}
legacy_args.update(request_id='legacy-resolution',status='verified',actual_hash=legacy['expected_hash'],readback_reference='fixture:original-cell-readback')
call('POST',q+'/external/writes',{**legacy_args,'request_id':'legacy-wrong','write_reference':'different'},409)
call('POST',q+'/external/writes',legacy_args)
with db.session_scope() as session:
 assert session.get(WorkflowSheetWriteback,'legacy-unknown').status=='unknown'
 assert reconciled(session.get(AgentWorkflow,('owner','w')).state,'legacy-unknown')
reconciled_view=call('GET','/assistant/workflows/w')
assert not any(r['request_id']=='legacy-unknown' for r in reconciled_view['unresolved_native_writes'])
# Unknown writes retain sufficient immutable identity to permit later readback.
call('POST',q+'/external/writes',{'request_id':'unrecoverable-unknown','provider':'lark','source_ref':'object:uncertain',
                               'operation':'update','status':'unknown'},422)
from mino_nexus.api.rQualityExtensions import WriteReceiptBody
from mino_nexus.models.native_delivery import NativeDelivery
old_native=WriteReceiptBody(request_id='native-old-unknown',provider='lark',source_ref='object:old',operation='update',status='unknown',
    workflow_id='w',case_id='TC-2',receipt_set_hash='f'*64,verdict='passed',write_reference='write:old',expected_hash='1'*64).model_dump()
with db.session_scope() as session:
 session.add(NativeDelivery(owner_user_id='owner',project_id='p',request_id=old_native['request_id'],request_hash=digest(old_native),
                           status='unknown',receipt=old_native,updated_at='2026-12-04T00:00:00Z'))
 row=session.get(AgentWorkflow,('owner','w'));state=copy.deepcopy(row.state);state['native_writes'][old_native['request_id']]=old_native;row.state=state
native_reconciliation={**old_native,'request_id':'native-old-resolution','status':'verified',
                       'reconciles_request_id':old_native['request_id'],'actual_hash':'1'*64,'readback_reference':'read:old'}
from mino_nexus.assistant import native_writebacks
with patch.object(native_writebacks,'operate',side_effect=AssertionError('Original readback must not depend on newer workflow progress')):
 resolved_old=call('POST',q+'/external/writes',native_reconciliation)
 assert call('POST',q+'/external/writes',native_reconciliation)==resolved_old
 # Immutable replay also survives changed source/candidates, without refresh.
 assert call('POST',q+'/external/writes',old_native)==old_native
call('POST',q+'/external/writes',{**native_reconciliation,'request_id':'native-conflicting-original','write_reference':'write:new'},409)
print(json.dumps({'http_checks':checks,'isolated_data_root':str(base),'business_testing':'not_run','status':'passed'},indent=2))
