#!/usr/bin/env python3
"""Isolated HTTP integration for versioned quality assets, not device QA."""
from pathlib import Path
import os
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-versioned-quality-') as root:
        os.environ.update(MINO_NEXUS_MODE='development', MINO_NEXUS_DEV_DATA_DIR=root,
                          MINO_NEXUS_DATA_DIR=root)
        from fastapi.testclient import TestClient
        from mino_nexus.app import create_app
        from mino_nexus.core.database import engine
        from mino_nexus.models.case import ProjectCase
        from mino_nexus.models.project import App
        from mino_nexus.models.case_source import CaseSource, CaseSourceRow
        from mino_nexus.contract.ownership import execution_user
        from mino_nexus.casework.quality_baselines import execution_binding, validate_run_cases
        import sqlalchemy as sa
        from io import BytesIO
        from openpyxl import load_workbook

        client = TestClient(create_app())
        client.headers['X-Mino-Client'] = 'workbench'
        count = 0

        def req(method, path, payload=None, *, expected=200, token=None, **kwargs):
            nonlocal count
            headers = {'Authorization': 'Bearer ' + token} if token else {}
            response = client.request(method, path, json=payload, headers=headers, **kwargs)
            assert response.status_code == expected, (method, path, response.status_code, response.text[:2000])
            count += 1
            if response.headers.get('content-type', '').startswith('application/json'):
                value = response.json()
                return value.get('data', value)
            return response

        def rejection(fn, code):
            try:
                fn()
            except ValueError as exc:
                assert str(exc) == code, str(exc)
            else:
                raise AssertionError(f'Accepted invalid binding: {code}')

        req('GET', '/project/missing/quality/features', expected=401)
        def register(email):
            return req('POST', '/auth/register', {'email': email, 'password': 'Fixture-Quality-123!', 'name': 'Fixture'})
        owner = register('owner@quality.example.test')
        peer = register('peer@quality.example.test')
        outsider = register('outsider@quality.example.test')
        client.headers['Authorization'] = 'Bearer ' + owner['token']
        project = req('POST', '/project/create', {'name': 'Isolated quality'})
        pid = project['id']
        aid = req('POST', '/project/app/create', {'project_id': pid, 'name': 'Web', 'platforms': 'web'})['id']
        mobile = req('POST', '/project/app/create', {'project_id': pid, 'name': 'Mobile', 'platforms': 'android'})['id']
        assert Path(engine.url.database).resolve().parent == Path(root).resolve()
        q, p = f'/project/{pid}/quality', f'/project/{pid}'
        feature = req('POST', q+'/features', {'name': 'International customization'})
        requirement = req('POST', p+'/requirements', {'title': 'Phase one', 'requirement_id': 'trade_one',
            'feature_id': feature['id'], 'app_ids': [aid]})['requirement']
        req('GET', q+'/features', token=outsider['token'], expected=404)
        req('POST', q+'/documents', {'title': 'Unauthorized', 'content': 'x'}, token=outsider['token'], expected=404)
        req('POST', p+'/members', {'email': peer['email']})
        unnamed = req('POST', p+'/requirements', {'title': 'Idempotent title', 'app_ids': [aid]})['requirement']
        assert req('POST', p+'/requirements', {'title': 'Idempotent title', 'app_ids': [aid]})['requirement']['id'] == unnamed['id']
        assert req('GET', q+'/features', token=peer['token'])['items'][0]['id'] == feature['id']

        # Only temporary fixture rows bypass HTTP, to represent pre-migration data.
        with engine.begin() as db:
            for app_id, url in ((aid, 'https://example.test/web'), (mobile, 'https://example.test/mobile')):
                db.execute(sa.update(App.__table__).where(App.id == app_id).values(env={'automation': {'qa_process': {
                    'requirements': [{'id': 'legacy_trade', 'title': 'Legacy', 'source_url': url}]}}}))
        legacy = next(r for r in req('GET', p+'/requirements')['requirements'] if r['id'] == 'legacy_trade')
        assert set(legacy['app_ids']) == {aid, mobile} and len(legacy['legacy_documents']) == 2
        req('GET', p+'/requirements')
        assert len(req('GET', q+'/requirements/legacy_trade/history')['items']) == 1
        legacy_context = req('POST', q+'/requirements/legacy_trade/context', {'request_id': 'legacy-context'})
        assert not legacy_context['ready_for_generation']

        text = 'Model M1 can be purchased.\n' + '😀模型\n'*7000
        document_body = {'request_id': 'doc-one', 'title': 'Web requirement', 'content': text,
            'completeness': 'complete', 'table': [['Model', 'State']] + [[f'M{i}', 'enabled'] for i in range(205)]}
        doc = req('POST', q+'/documents', document_body)
        assert req('POST', q+'/documents', document_body)['id'] == doc['id']
        req('POST', q+'/documents', {**document_body, 'title': 'conflict'}, expected=409)
        link = req('POST', q+'/requirements/trade_one/documents', {'revision_id': doc['id'], 'role': 'requirement', 'app_ids': [aid]})
        content, offset = '', 0
        while offset < len(text):
            page = req('GET', q+'/documents/'+doc['id'], params={'offset': offset, 'limit': 197})
            content += page['content']; assert page['next_offset'] > offset
            offset = page['next_offset']
        assert content == text
        table, offset = [], 0
        while offset < len(document_body['table']):
            page = req('GET', q+'/documents/'+doc['id'], params={'section': 'table', 'offset': offset})
            table.extend(page['table']); offset = page['next_offset']
        assert table == document_body['table']
        old_library = req('POST', '/settings/docs/upload', files={'file': ('library.md', b'Legacy model M1', 'text/markdown')},
            data={'app_id': aid, 'project_id': pid, 'title': 'Library'})
        new_library = req('POST', '/settings/docs/upload', files={'file': ('library.md', b'Legacy model M2', 'text/markdown')},
            data={'app_id': aid, 'project_id': pid, 'title': 'Library'})
        results = req('GET', '/settings/docs/search', params={'app_id': aid, 'q': 'Legacy'})['items']
        assert results and all(r['source_id'] == new_library['id'] for r in results)
        imported_library = req('POST', q+'/documents/import', {'source_id': old_library['id'], 'completeness': 'complete',
            'request_id': 'import-library'})
        assert req('GET', q+'/documents/'+imported_library['id']+'/original').content == b'Legacy model M1'
        req('DELETE', '/settings/docs/'+old_library['id'], expected=409)
        raw = b'# Exact fixture\r\nModel M1 allowed.\r\n'
        uploaded = req('POST', q+'/documents/upload', files={'file': ('exact.md', raw, 'text/markdown')},
            data={'title': 'Raw original', 'completeness': 'complete', 'request_id': 'raw-one'})
        assert req('GET', q+'/documents/'+uploaded['id']+'/original').content == raw
        assert req('POST', q+'/documents/upload', files={'file': ('exact.md', raw, 'text/markdown')},
            data={'title': 'Raw original', 'completeness': 'complete', 'request_id': 'raw-one'})['id'] == uploaded['id']
        req('GET', q+'/documents/'+uploaded['id']+'/original', token=outsider['token'], expected=404)

        source = req('POST', p+'/case-sources', {'kind': 'upload', 'configuration': {'app_id': aid,
            'columns': {'external_case_no': 0, 'steps_raw': 1, 'expected_raw': 2}, 'default_platform': 'web'}})
        source_table = [['ID', 'Steps', 'Expected'], ['SRC-1', 'Open model', 'M1 allowed']]
        read = req('POST', p+'/case-sources/'+source['source_id']+'/refresh', {'expected_generation': 1, 'table': source_table})
        snapshot = req('GET', q+'/source-snapshots/'+read['read_id'])
        assert snapshot['complete'] and snapshot['items'][0]['fields']['expected_raw'] == 'M1 allowed'
        req('POST', p+'/case-sources/'+source['source_id']+'/refresh', {'expected_generation': 1,
            'table': [source_table[0], ['SRC-1', 'Open model', 'M2 allowed']]})
        assert req('GET', q+'/source-snapshots/'+read['read_id'])['items'][0]['fields']['expected_raw'] == 'M1 allowed'
        req('GET', q+'/source-snapshots/'+read['read_id'], token=outsider['token'], expected=404)
        rule_body = {'request_id': 'rule-one', 'kind': 'business_rule', 'title': 'Allowed models',
            'content': 'Only M1 is allowed.', 'feature_id': feature['id'], 'source_refs': [
                {'kind': 'document', 'revision_id': uploaded['id'], 'anchor': 'paragraph:2', 'quote': 'Model M1 allowed.'}]}
        req('POST', q+'/memories', {**rule_body, 'request_id': 'bad-quote', 'source_refs': [
            {'kind': 'document', 'revision_id': doc['id'], 'anchor': 'paragraph:1', 'quote': 'missing quote'}]}, expected=409)
        req('POST', q+'/memories', {**rule_body, 'request_id': 'bad-cell', 'source_refs': [
            {'kind': 'document', 'revision_id': doc['id'], 'anchor': 'cell:Z900'}]}, expected=400)
        req('POST', q+'/memories', {**rule_body, 'request_id': 'bad-decision', 'source_refs': [
            {'kind': 'decision', 'reference': 'ticket-1', 'author': 'product', 'decided_at': 'not a timestamp'}]}, expected=400)
        pending = req('POST', q+'/memories', rule_body)
        assert req('POST', q+'/memories', {**rule_body, 'request_id': 'oversize-memory',
            'content': '知'*3000}, expected=400)['detail']['reason_code'] == 'memory_snapshot_too_large'
        assert req('POST', q+'/memories', {**rule_body, 'request_id': 'too-many-sources',
            'source_refs': rule_body['source_refs']*13}, expected=400)['detail']['reason_code'] == 'memory_sources_too_many'
        assert req('POST', q+'/memories/'+pending['id']+'/decision', {'request_id': 'oversize-review',
            'expected_revision': pending['revision'], 'action': 'approve', 'reason': '知'*700},
            expected=400)['detail']['reason_code'] == 'memory_review_too_large'
        approved = req('POST', q+'/memories/'+pending['id']+'/decision', {'request_id': 'approve-one',
            'expected_revision': pending['revision'], 'action': 'approve', 'reason': 'Product confirmed'})
        assert req('POST', q+'/memories', rule_body)['id'] == pending['id']
        req('POST', q+'/memories/'+pending['id']+'/decision', {'request_id': 'stale-review',
            'expected_revision': 1, 'action': 'approve', 'reason': 'stale'}, expected=409)
        req('POST', q+'/memories', {**rule_body, 'request_id': 'pending-rule', 'title': 'Unapproved rule'})
        with engine.begin() as db:
            db.execute(ProjectCase.__table__.insert(), [{'case_id': cid, 'project_id': pid, 'requirement_id': 'trade_one',
                'name': cid, 'platform': 'web', 'expected_raw': 'M1 allowed', 'extra': {}} for cid in ('C1', 'C2', 'C0')])
        req('PUT', p+'/cases/C0', {'expected_raw': 'Corrected before any snapshot'})
        history = req('GET', q+'/cases/C0/history')['items']
        assert [r['snapshot']['expected_raw'] for r in history] == ['Corrected before any snapshot', 'M1 allowed']
        req('DELETE', p+'/cases/C0')
        assert req('GET', q+'/cases/C0/history')['items'][0]['state'] == 'deleted'
        target = {'app_id': aid, 'platform': 'web', 'environment': 'pre', 'build': '1.0'}
        bbody = {'request_id': 'baseline-one', 'name': 'Phase one', 'expected_requirement_revision': requirement['revision'],
            'script_commit': 'a'*40, 'targets': [target], 'case_ids': ['C1', 'C2'],
            'case_rule_links': [{'case_id': 'C1', 'rule_ids': [approved['id']]}]}
        baseline = req('POST', q+'/requirements/trade_one/baselines', bbody)
        assert baseline['case_count'] == 2 and baseline['rule_count'] == 1 and baseline['document_count'] == 2
        assert uploaded['id'] in {d['revision_id'] for d in baseline['manifest']['documents']}
        assert req('POST', q+'/requirements/trade_one/baselines', bbody)['id'] == baseline['id']
        req('POST', q+'/requirements/trade_one/baselines', {**bbody, 'name': 'conflict'}, expected=409)
        design_target = {'app_id': aid, 'platform': 'web'}
        design_body = {k: v for k, v in bbody.items() if k not in {'script_commit', 'targets'}}
        design_body.update(kind='design', request_id='pre-submit-design', targets=[design_target],
                           analysis_summary='M1 is allowed; check listing and purchase.')
        route = q+'/requirements/trade_one/baselines'
        req('POST', route, {**design_body, 'analysis_summary': ' '}, expected=422)
        req('POST', route, {**design_body, 'targets': [target]}, expected=422)
        req('POST', route, {**design_body, 'script_commit': 'a'*40}, expected=422)
        design = req('POST', route, design_body)
        assert design['kind'] == 'design' and design['case_count'] == 2 and not design['script_commit']
        assert design['manifest']['analysis_summary'] == design_body['analysis_summary']
        assert design['manifest']['test_conclusion'] == 'not_requested'
        assert req('POST', route, design_body)['id'] == design['id']
        got_design = req('GET', q+'/baselines/'+design['id'])
        assert got_design['kind'] == 'design' and len(got_design['cases']) == 2
        from mino_nexus.assistant import agent_tasks
        uid = owner['user_id']
        agent_tasks.create(uid, 'quality-design', 'Pre-submit design', pid, activity_plan=['analysis', 'case_design'])
        end = {'event_id': 'end', 'summary': 'Delivered design', 'status': 'completed'}
        rejection(lambda: agent_tasks.mutate(uid, 'quality-design', 'event', end), 'Published design baseline required before completing design task')
        linked = agent_tasks.link(uid, 'quality-design', 'design_baseline', design['id'])
        assert linked['links'][0]['test_conclusion'] == 'not_requested'
        assert agent_tasks.mutate(uid, 'quality-design', 'event', end)['status'] == 'completed'
        dc = req('POST', q+'/requirements/trade_one/context', {'request_id': 'design-only-context',
            'baseline_id': design['id'], **design_target})
        assert dc['ready_for_generation'] and dc['section_counts']['rules'] == 1
        with execution_user(owner['user_id']):
            rejection(lambda: execution_binding(pid, design['id'], '', app_id=aid, platform='web',
                environment='pre', surface='', script_commit='a'*40), 'quality_design_baseline_not_executable')
        import json
        mcp_token = req('POST', '/assistant/mcp-tokens', {'name': 'Isolated quality'})['token']
        def rpc(method, ident, params=None):
            return req('POST', '/mcp', {'jsonrpc': '2.0', 'id': ident, 'method': method,
                'params': params or {}}, token=mcp_token)['result']
        assert {'tool_search', 'tool_invoke'} <= {tool['name'] for tool in rpc('tools/list', 'quality-list')['tools']}
        definition = rpc('tools/call', 'quality-schema', {'name': 'tool_search', 'arguments': {'name': 'quality_baseline_publish'}})
        assert not definition['isError'], definition
        specs = {'quality_baseline_publish': json.loads(definition['content'][0]['text'])['items'][0]['inputSchema']}
        assert 'kind' in specs['quality_baseline_publish']['properties']
        assert 'script_commit' not in specs['quality_baseline_publish']['required']
        def mcp(name, args):
            result = rpc('tools/call', name, {'name': name, 'arguments': {'project_id': pid, **args}})
            assert not result['isError'], result
            return json.loads(result['content'][0]['text'])['data']
        assert mcp('quality_baseline_publish', {**design_body, 'requirement_id': 'trade_one'})['id'] == design['id']
        cbody = {'request_id': 'context-one', 'baseline_id': baseline['id'], **target}
        pack = req('POST', q+'/requirements/trade_one/context', cbody)
        assert pack['ready_for_generation'] and pack['section_counts']['rules'] == 1
        assert req('POST', q+'/requirements/trade_one/context', cbody)['id'] == pack['id']
        with execution_user(owner['user_id']):
            binding = execution_binding(pid, baseline['id'], pack['id'], app_id=aid, platform='web',
                environment='pre', surface='', script_commit='a'*40)
            validate_run_cases(pid, binding, [{'case_id': 'C1'}])
            assert binding['build_verification'] == 'not_verified'
            rejection(lambda: execution_binding(pid, baseline['id'], '', app_id=aid, platform='web',
                environment='pre', surface='', script_commit='b'*40), 'quality_script_revision_mismatch')
        req('PUT', p+'/cases/C1', {'expected_raw': 'M2 allowed', 'business_rule_ids': [approved['id']]})
        pinned_body = {**design_body, 'request_id': 'pinned-design', 'parent_id': design['id'],
            'expected_design_baseline_id': design['id'],
            'case_revision_ids': {c['case_id']: c['revision_id'] for c in got_design['cases']}}
        pinned = req('POST', route, pinned_body)
        assert pinned['manifest']['case_digest'] == design['manifest']['case_digest']
        req('POST', route, {**pinned_body, 'request_id': 'stale-head-design'}, expected=409)

        req('DELETE', p+'/cases/C2')
        with execution_user(owner['user_id']):
            rejection(lambda: validate_run_cases(pid, binding, [{'case_id': 'C1'}]), 'quality_case_revision_mismatch')
        unchanged = req('GET', q+'/baselines/'+baseline['id'])
        assert unchanged['cases'][0]['snapshot']['expected_raw'] == 'M1 allowed'
        assert len(unchanged['cases']) == 2 and unchanged['content_hash'] == baseline['content_hash']

        pending_replacement = req('PUT', q+'/memories/'+approved['id'], {**rule_body,
            'request_id': 'pending-replacement', 'expected_revision': approved['revision'], 'content': 'Unreviewed change'})
        draft = req('POST', q+'/requirements/trade_one/context', {'request_id': 'pending-current', **target})
        assert draft['section_counts']['rules'] == 1
        active_rules = req('GET', q+'/contexts/'+draft['id'], params={'section': 'rules'})['items']
        assert active_rules[0]['revision_id'] == approved['revision_id']
        rejected = req('POST', q+'/memories/'+approved['id']+'/decision', {'request_id': 'reject-replacement',
            'expected_revision': pending_replacement['revision'], 'action': 'reject', 'reason': 'Not accepted'})
        approved['revision'] = rejected['revision']
        for suffix, scope in [('requirement', {'requirement_id': 'trade_one'}),
                ('baseline', {'baseline_ids': [baseline['id']]})]:
            scoped = req('POST', q+'/memories', {**rule_body, **scope,
                'request_id': 'scoped-'+suffix, 'title': 'Only previous '+suffix})
            req('POST', q+'/memories/'+scoped['id']+'/decision', {'request_id': 'approve-scoped-'+suffix,
                'expected_revision': scoped['revision'], 'action': 'approve', 'reason': 'Scoped rule'})

        # Working-catalog scope changes must not rewrite the old pinned context.
        req('PUT', p+'/requirements/trade_one', {'title': 'Renamed current title', 'feature_id': '',
            'app_ids': [mobile], 'expected_revision': 1})
        historical = req('POST', q+'/requirements/trade_one/context', {**cbody, 'request_id': 'historical-context'})
        assert historical['requirement_revision'] == 1 and historical['feature_id'] == feature['id']
        assert historical['requirement_snapshot']['title'] == 'Phase one'
        phase2 = req('POST', p+'/requirements', {'title': 'Phase two', 'requirement_id': 'trade_two',
            'app_ids': [aid], 'feature_id': feature['id']})['requirement']
        updated_doc = req('POST', q+'/documents', {'request_id': 'doc-two', 'document_id': doc['document_id'],
            'expected_revision': 1, 'title': 'Web requirement', 'content': 'Model M2 can be purchased.', 'completeness': 'complete'})
        req('POST', q+'/requirements/trade_two/documents', {'revision_id': updated_doc['id'], 'role': 'requirement', 'app_ids': [aid]})
        revised = req('PUT', q+'/memories/'+approved['id'], {**rule_body, 'request_id': 'rule-two',
            'expected_revision': approved['revision'], 'content': 'Only M2 is allowed.', 'source_refs': [
                {'kind': 'document', 'revision_id': updated_doc['id'], 'anchor': 'paragraph:1', 'quote': 'Model M2 can be purchased.'}]})
        new_rule = req('POST', q+'/memories/'+approved['id']+'/decision', {'request_id': 'approve-two',
            'expected_revision': revised['revision'], 'action': 'approve', 'reason': 'Phase two confirmed'})
        mapping = req('POST', q+'/memories', {'request_id': 'mapping', 'kind': 'implementation', 'title': 'Trade mapping',
            'content': 'Checkout handles allowed models.', 'feature_id': feature['id'], 'app_ids': [aid],
            'platforms': ['web'], 'environments': ['pre'], 'source_refs': [{'kind': 'code', 'repository': 'https://example.test/trade.git',
                'commit': 'b'*40, 'path': 'src/trade.ts'}], 'binding': {'repository': 'https://example.test/trade.git',
                'commit': 'b'*40, 'path': 'src/trade.ts', 'rule_ids': [new_rule['id']], 'case_ids': ['C1']}})
        req('POST', q+'/memories/'+mapping['id']+'/decision', {'request_id': 'approve-mapping',
            'expected_revision': mapping['revision'], 'action': 'approve', 'reason': 'Code reviewed'})
        wrong_scope = req('POST', q+'/memories', {'request_id': 'wrong-mapping', 'kind': 'implementation',
            'title': 'Different app mapping', 'content': 'Not this target.', 'feature_id': feature['id'],
            'app_ids': [mobile], 'source_refs': [{'kind': 'code', 'repository': 'https://example.test/trade.git',
                'commit': 'b'*40, 'path': 'src/trade.ts'}], 'binding': {'repository': 'https://example.test/trade.git',
                'commit': 'b'*40, 'path': 'src/trade.ts', 'case_ids': ['C1']}})
        req('POST', q+'/memories/'+wrong_scope['id']+'/decision', {'request_id': 'approve-wrong-mapping',
            'expected_revision': wrong_scope['revision'], 'action': 'approve', 'reason': 'Different application'})
        body2 = {'request_id': 'baseline-two', 'name': 'Phase two', 'expected_requirement_revision': phase2['revision'],
            'parent_id': baseline['id'], 'script_commit': 'b'*40, 'targets': [{**target, 'build': '2.0'}]}
        baseline2 = req('POST', q+'/requirements/trade_two/baselines', body2)
        assert baseline2['case_count'] == 1 and baseline2['rule_count'] == 1
        changes = req('POST', q+'/impact', {'before_id': baseline['id'], 'after_id': baseline2['id'],
            'code_changes': [{'repository': 'https://example.test/trade.git', 'base_commit': 'a'*40, 'head_commit': 'b'*40,
                'paths': ['src/trade.ts', 'src/unmapped.ts']}]})
        assert [r['case_id'] for r in changes['regression_cases']] == ['C1']
        assert not changes['analysis_complete'] and len(changes['unmapped_code_changes']) == 1
        assert len(changes['code_mappings']) == 1
        assert any(r['kind'] == 'document_change' for r in changes['unknown_impacts'])
        doc_only = req('POST', p+'/requirements', {'title': 'Document-only change',
            'requirement_id': 'doc_only', 'app_ids': [aid]})['requirement']
        limit_body = {'request_id': 'limit-doc', 'title': 'Quantity limit',
            'content': 'Quantity limit is 5.', 'completeness': 'complete'}
        limit = req('POST', q+'/documents', limit_body)
        doc_route = q+'/requirements/doc_only/documents'
        req('POST', doc_route, {'revision_id': limit['id'], 'role': 'requirement'})
        with engine.begin() as db:
            db.execute(ProjectCase.__table__.insert(), {'case_id': 'LIMIT', 'project_id': pid,
                'requirement_id': 'doc_only', 'name': 'Boundary', 'platform': 'web',
                'expected_raw': '5 accepted', 'extra': {}})
        dbaseline_body = {**design_body, 'request_id': 'limit-design', 'case_ids': ['LIMIT'],
            'case_rule_links': [], 'expected_requirement_revision': doc_only['revision']}
        dbaseline_route = q+'/requirements/doc_only/baselines'
        old_design = req('POST', dbaseline_route, dbaseline_body)
        context_route = q+'/requirements/doc_only/context'
        old_input = req('POST', context_route, {'request_id': 'limit-input-old', **design_target})
        assert old_input['ready_for_generation']
        route_body = {'before_id': old_design['id'], 'after_context_id': old_input['id'], 'task_id': 'limit-delta'}
        reuse = req('POST', q+'/design-route', route_body)
        assert reuse['design_decision'] == 'reuse_design' and reuse['task'] is None

        impact_body = {'before_id': old_design['id']}
        assert req('POST', q+'/impact', {**impact_body, 'after_context_id': old_input['id']})['analysis_complete']
        limit2 = req('POST', q+'/documents', {**limit_body, 'request_id': 'limit-doc-new',
            'document_id': limit['document_id'], 'expected_revision': 1, 'content': 'Quantity limit is 10.'})
        req('POST', doc_route, {'revision_id': limit2['id'], 'role': 'requirement', 'expected_revision_id': limit['id']})
        new_input = req('POST', context_route, {'request_id': 'limit-input-new', **design_target})
        req('POST', q+'/impact', impact_body, expected=422)
        req('POST', q+'/impact', {**impact_body, 'after_id': old_design['id'],
            'after_context_id': new_input['id']}, expected=422)
        preview = mcp('quality_impact', {**impact_body, 'after_context_id': new_input['id']})
        revise = req('POST', q+'/design-route', {**route_body, 'after_context_id': new_input['id']})
        assert revise['design_decision'] == 'revise_design' and revise['task']['task_id'] == 'limit-delta'
        assert [a['phase'] for a in revise['task']['presentation']['activities']] == ['impact_analysis', 'analysis', 'case_design']

        assert not preview['analysis_complete'] and not preview['regression_cases'] and not preview['cases']
        assert [item['kind'] for item in preview['unknown_impacts']] == ['document_change']
        new_design = req('POST', dbaseline_route, {**dbaseline_body, 'request_id': 'limit-design-new',
            'parent_id': old_design['id']})
        delta = req('POST', q+'/impact', {**impact_body, 'after_id': new_design['id']})
        assert not delta['analysis_complete'] and not delta['regression_cases'] and len(delta['documents']) == 1
        archive = req('POST', q+'/baselines/export', {'baseline_ids': [baseline['id'], baseline2['id']]}).content
        workbook = load_workbook(BytesIO(archive))
        assert len(workbook.sheetnames) == 3
        assert workbook.worksheets[1].cell(2, 6).value == 'M1 allowed'
        assert workbook.worksheets[2].cell(2, 6).value == 'M2 allowed'
        assert req('GET', q+'/baselines/'+baseline['id']+'/sheet-plan')['external_write_performed'] is False

        conflict_link = req('POST', q+'/requirements/trade_two/documents', {'revision_id': uploaded['id'],
            'role': 'reference', 'relation': 'conflicts'})
        req('POST', q+'/requirements/trade_two/baselines', {**body2, 'request_id': 'conflicted-baseline'}, expected=409)
        conflicted = req('POST', q+'/requirements/trade_two/context', {'request_id': 'conflicted-context', **target})
        assert not conflicted['ready_for_generation']
        req('POST', q+'/requirements/trade_two/documents/'+conflict_link['id']+'/unlink', {'expected_revision_id': uploaded['id']})
        with engine.begin() as db:
            db.execute(CaseSource.__table__.insert().values(source_id='retired-fixture', project_id=pid,
                owner_user_id=owner['user_id'], kind='upload', configuration={}))
            db.execute(CaseSourceRow.__table__.insert().values(source_id='retired-fixture', external_case_no='C1',
                case_id='C1', content_digest='fixture', retired_candidate=1, detached=0))
        req('POST', q+'/requirements/trade_two/baselines', {**body2, 'request_id': 'retired-source'}, expected=400)
        with engine.begin() as db:
            db.execute(sa.update(CaseSourceRow.__table__).where(CaseSourceRow.source_id=='retired-fixture').values(detached=1))
        req('PUT', p+'/cases/C1', {'lifecycle': 'deprecated'})
        assert req('GET', q+'/cases/C1/history')['items'][0]['state'] == 'deprecated'
        req('POST', q+'/requirements/trade_two/baselines', {**body2, 'request_id': 'deprecated-explicit', 'case_ids': ['C1']}, expected=400)

        assessment = {'case_id': 'generated-1', 'accepted_without_edit': True, 'source_traceable': True,
            'covered_rule_ids': [approved['id']]}
        evaluation_body = {'request_id': 'evaluation', 'context_id': pack['id'], 'model_before': 'fixture-model',
            'model_after': 'fixture-model', 'configuration_before': {}, 'configuration_after': {},
            'critical_rule_ids': [approved['id']], 'without_memory': [{**assessment, 'accepted_without_edit': False}],
            'with_memory': [assessment]}
        evaluation = req('POST', q+'/evaluations', evaluation_body)
        assert evaluation['metrics']['delta']['direct_usable_rate'] == 1
        assert evaluation['test_result'] == 'not_executed'
        req('POST', q+'/evaluations', {**evaluation_body, 'request_id': 'leak', 'knowledge_cutoff': '2000-01-01T00:00:00Z'}, expected=400)
        unequal = req('POST', q+'/evaluations', {**evaluation_body, 'request_id': 'unequal', 'model_after': 'different'})
        assert not unequal['comparable'] and unequal['metrics']['delta']['direct_usable_rate'] is None
        req('DELETE', p+'/members/'+peer['user_id'])
        req('GET', q+'/baselines/'+baseline['id'], token=peer['token'], expected=404)

        import sqlite3
        from contextlib import closing
        from time import perf_counter

        def storage(db):
            return tuple(db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                         for table in ('knowledge_revisions', 'quality_context_packs'))

        def file_bytes(db):
            return Path(engine.url.database).stat().st_size, db.execute('PRAGMA freelist_count').fetchone()[0]

        with closing(sqlite3.connect(engine.url.database)) as db:
            assert db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0
            before_db, before_free = file_bytes(db)
            revisions, contexts = storage(db)
            write_times = []
            for i in range(50):
                sample = {**rule_body, 'kind': 'strategy', 'title': f'Capacity fixture {i}',
                          'request_id': f'capacity-fixture-{i}', 'content': '可复用测试条件。'*60}
                started = perf_counter()
                candidate = req('POST', q+'/memories', sample)
                decision = {'request_id': f'capacity-review-{i}', 'expected_revision': candidate['revision'],
                            'action': 'approve', 'reason': 'Fixture review'}
                decided = req('POST', q+'/memories/'+candidate['id']+'/decision', decision)
                write_times.append((perf_counter()-started)*1000)
                assert req('POST', q+'/memories', sample)['revision_id'] == candidate['revision_id']
                assert req('POST', q+'/memories/'+candidate['id']+'/decision', decision)['revision_id'] == decided['revision_id']
            assert storage(db) == (revisions+100, contexts)
            for _ in range(100):
                req('GET', q+'/memories', params={'limit': 5})
            assert storage(db) == (revisions+100, contexts)
            wal = Path(engine.url.database + '-wal')
            wal_bytes = wal.stat().st_size if wal.exists() else 0
            assert db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0
            after_db, after_free = file_bytes(db)
            page_size = db.execute('PRAGMA page_size').fetchone()[0]
            with closing(sqlite3.connect(str(Path(root)/'capacity-backup.db'))) as restored:
                db.backup(restored)
                assert restored.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
                assert storage(restored) == (revisions+100, contexts)
            print(f'PASS: 50 memories / 100 revisions; database delta={after_db-before_db:,} bytes, '
                  f'used-page delta={after_db-before_db+(before_free-after_free)*page_size:,} bytes, '
                  f'WAL before checkpoint={wal_bytes:,} bytes, '
                  f'submit+approve p95={sorted(write_times)[47]:.1f} ms; 100 reads created no rows; backup restored')
        client.close()
        # Recreate absent quality tables as a version-15 upgrade; preserve old-domain rows.
        from mino_nexus.core.schema_migrations import QUALITY_TABLES
        with engine.begin() as db:
            for table_name in QUALITY_TABLES:
                db.exec_driver_sql('DROP TABLE ' + table_name)
            db.exec_driver_sql('PRAGMA user_version=15')
        engine.dispose()
        import subprocess
        migrated = subprocess.run([sys.executable, '-c', '''
import mino_nexus.startup
from mino_nexus.core.database import ensure_db, engine
from mino_nexus.core.schema_migrations import QUALITY_TABLES, SCHEMA_VERSION
from sqlalchemy import inspect, text
ensure_db()
assert set(QUALITY_TABLES) <= set(inspect(engine).get_table_names())
with engine.connect() as db:
    assert db.exec_driver_sql('PRAGMA user_version').scalar() == SCHEMA_VERSION
    assert db.exec_driver_sql('SELECT count(*) FROM projects').scalar() == 1
    assert db.execute(text("SELECT expected_raw FROM project_cases WHERE case_id='C1'")).scalar() == 'M2 allowed'
print('PASS: additive version-15 migration preserves old-domain rows')
'''], env=os.environ.copy(), capture_output=True, text=True)
        assert migrated.returncode == 0, migrated.stdout + migrated.stderr
        print(migrated.stdout.strip())
        print(f'PASS: {count} isolated HTTP checks; access, migration, original bytes, pagination, revisions, reviewed memory, pinned context, inheritance, impact, XLSX, binding and evaluation')


if __name__ == '__main__':
    main()
