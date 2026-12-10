#!/usr/bin/env python3
"""Disposable scheduling/recovery checks; never executes a device or business case."""
import os
from pathlib import Path
import sys
import tempfile
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-managed-check-') as root:
        os.environ['MINO_NEXUS_DATA_DIR'] = root
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        import mino_nexus.startup
        from mino_nexus.core.database import ensure_db, session_scope, DB_PATH
        from mino_nexus.contract.testing_plan import normalize
        from mino_nexus.contract.testing_lifecycle import update, recovery
        from mino_nexus.contract.testing_managed import select_job
        from mino_nexus.loop.testing_managed import tick
        from mino_nexus.models.agent_workflow import AgentWorkflow
        from mino_nexus.models.run_admission import RunAdmission
        from mino_nexus.models.project import App
        from mino_nexus.platform.identity import require_user_id
        from mino_nexus.assistant.testing_notifications import events
        from mino_nexus.assistant.store import add_subscription, finish_subscription
        ensure_db()
        assert DB_PATH.parent.resolve() == Path(root).resolve()
        target = dict(app_id='app', platform='web', environment='test', surface='web', build='build')
        state = dict(workflow_id='workflow', project_id='project', requirement_id='REQ', source_read_id='read',
            expected_units=['A'], target_matrix=[target], task_contexts={}, testing_run_receipts={}, dependencies=[])
        raw = dict(version=1, review_ref='user', ordering='strict', scopes=[dict(target=target, cases=[dict(case_id='A', status='applicable', reason='', reference='')])],
            parts=[dict(part_id='suite', title='suite', kind='case_suite', priority=100, depends_on=[], target=target, script_commit='a'*40, dataset_ref='source',
                rows=[dict(id='A', case_id='A', inputs={})], case_wall_budget_sec=0)])
        state['testing_plan'] = normalize(raw, state)
        stamp = '2026-12-01T00:00:00Z'
        assert select_job(state, stamp) is None
        update(state, dict(action='managed', request_id='enable', expected_revision=0, enabled=True, reference='user', note='run frozen plan'), stamp)
        assert recovery(state)['automatic_fixed_script_dispatch'] and not recovery(state)['automatic_agent_resume']
        long_history = deepcopy(state)
        long_history['testing_managed']['jobs'] = {str(i): {'status': 'completed'} for i in range(200)}
        assert select_job(long_history, stamp) is not None
        assert len(long_history['testing_managed']['jobs']) == 201
        pure = deepcopy(state)
        key, job = select_job(pure, stamp)
        assert job['run']['case_matrix']['A'][0]['inputs'] == {} and job['run']['coverage'] == 'once'
        assert select_job(pure, stamp) is None
        pure['testing_control']['status'] = 'paused'
        assert select_job(pure, stamp) is None
        pure['testing_control']['status'] = 'running'
        pure['testing_plan']['plan_hash'] = 'new-generation'
        assert select_job(pure, stamp) is None and pure['testing_managed']['status'] == 'revision_requires_rearm'
        with session_scope() as db:
            db.add(App(id='app', name='app', project_id='project'))
            db.add(AgentWorkflow(owner_user_id='owner', workflow_id='workflow', state=state, revision=1, updated_at=stamp))
        calls = []
        def dispatch(app, **args):
            calls.append(args)
            assert require_user_id() == 'owner'
            assert args['platform'] == 'web' and args['plan_part_id'] == 'suite'
            with session_scope() as db:
                db.add(RunAdmission(id='admission', owner_user_id='owner', request_id=args['client_request_id'], request_digest='fixture', run_id='run'))
        tick(dispatch=dispatch); tick(dispatch=dispatch)
        assert len(calls) == 1
        with session_scope() as db:
            row = db.get(AgentWorkflow, ('owner','workflow'))
            saved = deepcopy(row.state)
            assert list(saved['testing_managed']['jobs'].values())[0]['task_id'] == 'run'
            # Simulate lost ACK after a durable admission.
            list(saved['testing_managed']['jobs'].values())[0]['status'] = 'dispatching'
            row.state = saved
        tick(dispatch=dispatch)
        assert len(calls) == 1
        with session_scope() as db:
            row = db.get(AgentWorkflow, ('owner','workflow'))
            saved = deepcopy(row.state)
            list(saved['testing_managed']['jobs'].values())[0].update(status='dispatching', request_id='lost-intent', task_id='')
            row.state = saved
        tick(dispatch=dispatch); tick(dispatch=dispatch)
        assert len(calls) == 1
        with session_scope() as db:
            row = db.get(AgentWorkflow, ('owner','workflow'))
            assert row.state['testing_managed']['status'] == 'reconcile_original_admission'
        event_view = {'coverage': {'testing_plan': {'plan_hash':'plan', 'parts':[], 'testing_closed':False, 'unsafe_execution_count':1, 'unsafe_preparation_count':0}}, 'recovery': {'managed': {'status':'needs_attention','jobs':[], 'updated_at':'one'}}}
        first = events(event_view)
        event_view['recovery']['managed']['updated_at'] = 'two'
        assert first == events(event_view)
        sub = dict(user_id='owner', kind='workflow_event', target_id='event', channel='feishu', chat_id='chat', sender_id='sender', node_id='node', reply_ctx={})
        sid = add_subscription(sub)
        finish_subscription(sid)
        assert add_subscription(sub) == sid
        from mino_nexus.assistant.testing_notifications import tick as notify_tick
        destination = dict(channel='feishu', node_id='node', chat_id='chat', sender_id='sender', reply_ctx={'instance_id':'bot'})
        with session_scope() as db:
            row = db.get(AgentWorkflow, ('owner','workflow'))
            value = deepcopy(row.state)
            value['testing_notification'] = dict(enabled=True, destination=destination)
            row.state = value
        from mino_nexus.assistant.assistant_notify import retry_pending_notifications
        sent = []
        def acknowledge(**kwargs):
            sent.append(kwargs)
            return {"provider_message_id": kwargs["delivery_id"]}
        node = SimpleNamespace(alive=True, send=True, plugins=[])
        with patch('mino_nexus.assistant.agent_workflow.operate', return_value=event_view), \
             patch('mino_nexus.assistant.assistant_gateway.validated_source', return_value='owner'), \
             patch('mino_nexus.assistant.store.require_im_binding'), \
             patch('mino_nexus.assistant.assistant_reports.configuration', return_value={'effective_url':''}), \
             patch('mino_nexus.resources.node_registry.get_registry', return_value=SimpleNamespace(get_node=lambda _: node)), \
             patch('mino_nexus.assistant.assistant_gateway.send_to_chat', side_effect=acknowledge):
            notify_tick(); notify_tick()
            assert not sent
            retry_pending_notifications()
            retry_pending_notifications()
        assert len(sent) == 2 and all(m['channel'] == 'feishu' and m['delivery_id'] for m in sent)
        print('PASS: disposable managed-dispatch, ownership, restart, unknown-ACK, notification-dedup checks; not product verification')


if __name__ == '__main__':
    main()
