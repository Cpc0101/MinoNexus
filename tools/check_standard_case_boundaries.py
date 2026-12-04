#!/usr/bin/env python3
"""Isolated HTTP and shared-writer checks; no provider, Scout or business DB."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-standard-boundaries-') as root:
        os.environ.update(MINO_NEXUS_MODE='development', MINO_NEXUS_DATA_DIR=root + '/prod',
                          MINO_NEXUS_DEV_DATA_DIR=root + '/dev')
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import mino_nexus.models
        from mino_nexus.api import rProjectCases, rQualityExtensions
        from mino_nexus.api.deps import current_session
        from mino_nexus.casework import case_store, quality_standards
        from mino_nexus.casework.script_store import load_bundle
        from mino_nexus.core import database
        from mino_nexus.models.case import ProjectCase
        from mino_nexus.models.case_source import CaseSource
        from mino_nexus.models.case_script import CaseScript
        from mino_nexus.models.case_platform_script import CasePlatformScript
        from mino_nexus.models.project import Project
        from mino_nexus.platform.identity import execution_user

        assert Path(database.engine.url.database).resolve().parent == (Path(root) / 'dev').resolve()
        database.register_bootstrap(lambda: None)
        database.ensure_db()
        actor, project = 'boundary-owner', 'boundary-project'
        with database.session_scope() as db:
            db.add(Project(id=project, name='Isolated boundary checks', created_by=actor))
            db.add(CaseSource(source_id='boundary-source', project_id=project, owner_user_id=actor,
                kind='upload', configuration={'columns': {'name': 0, 'precondition': 1,
                    'steps_raw': 2, 'expected_raw': 3}}))
            for case_id in ('legacy', 'bound'):
                extra = {'tags': ['smoke'], 'meta': {'original': True}, 'script_path': 'cases/original.py'}
                if case_id == 'bound':
                    extra['source_binding'] = {'source_id': 'boundary-source', 'generation': 1,
                                              'external_case_no': 'SOURCE-1'}
                db.add(ProjectCase(project_id=project, case_id=case_id, name=case_id,
                    precondition='原始前置', steps=[], expected=[], steps_raw='原始操作',
                    expected_raw='原始预期', source='bound_source' if case_id == 'bound' else 'legacy',
                    extra=extra, updated_at='2026-12-04T00:00:00+00:00'))
                db.add(CaseScript(project_id=project, case_id=case_id, run_body='legacy body',
                                  pretest_body='legacy pre', posttest_body='legacy post', digest='legacy'))
                db.add(CasePlatformScript(project_id=project, case_id=case_id, platform='web',
                    run_body='platform body', pretest_body='platform pre', posttest_body='platform post', digest='web'))

        app = FastAPI()
        app.include_router(rProjectCases.router)
        app.include_router(rQualityExtensions.router, prefix='/project/{project_id}/quality')
        app.dependency_overrides[current_session] = lambda: {'user_id': actor}
        http_checks = 0
        shared_checks = 0
        counter_lock = threading.Lock()
        q, p = f'/project/{project}/quality', f'/project/{project}/cases'

        with TestClient(app) as client:
            def request(method, path, body=None, status=200, reason=''):
                nonlocal http_checks
                with execution_user(actor):
                    response = client.request(method, path, json=body)
                if status is not None:
                    assert response.status_code == status, (method, path, response.status_code, response.text)
                value = response.json()
                if reason:
                    detail = value.get('detail', '')
                    code = detail.get('reason_code', '') if isinstance(detail, dict) else detail
                    assert str(code).startswith(reason), value
                with counter_lock:
                    http_checks += 1
                return response.status_code, value.get('data', value)

            def call(method, path, body=None, status=200, reason=''):
                return request(method, path, body, status, reason)[1]

            def current(case_id):
                return case_store.get_case(project, case_id)

            def reject_write(fn, reason):
                nonlocal shared_checks
                with execution_user(actor):
                    try:
                        fn()
                    except ValueError as exc:
                        assert str(exc).startswith(reason), str(exc)
                    else:
                        raise AssertionError('Shared writer accepted ' + reason)
                shared_checks += 1

            rules = {'required': ['title', 'preconditions', 'steps', 'expected'],
                'fields': {'title': {'type': 'text'}, 'preconditions': {'type': 'list', 'min_items': 1},
                           'steps': {'type': 'list', 'min_items': 1}, 'expected': {'type': 'list', 'min_items': 1}},
                'quality': {'paired_steps': True},
                'operations': {op: {'reason_required': True} for op in ('update', 'archive', 'restore')}}
            profile = call('POST', q + '/standards', {'request_id': 'list-profile', 'profile_id': 'list-case',
                'kind': 'case', 'name': 'List-preserving standard', 'rules': rules})
            content = {'title': '原始标题', 'preconditions': ['已登录', '有订单'],
                       'steps': ['打开订单', '选择订单'], 'expected': ['订单列表可见', '指定订单已选中']}
            validation = call('POST', q + '/standards/validate', {'kind': 'case', 'profile_id': 'list-case',
                               'revision': 1, 'content': content})
            assert validation['valid'], validation
            create = {'request_id': 'list-create', 'profile_id': 'list-case', 'profile_revision': 1, 'content': content}
            case = call('POST', q + '/cases', create)
            assert call('POST', q + '/cases', create) == case
            assert case['standard_fields'] == content and case['precondition'] == '已登录\n有订单'
            assert case['standard_validation']['valid'] and case['standard']['hash'] == profile['hash']
            cid = case['case_id']
            call('POST', q + '/cases', {**create, 'request_id': 'missing-cas', 'case_id': cid}, 409, 'case_revision_conflict')

            # Both historical and explicit client timestamp names reach the same locked CAS.
            call('PUT', p + '/' + cid, {'module': 'no token', 'standard_reason': 'edit'}, 409, 'case_revision_conflict')
            for stamp_key in ('updated_at', 'expected_updated_at'):
                before = current(cid)
                case = call('PUT', p + '/' + cid, {stamp_key: before['updated_at'],
                    'module': stamp_key, 'standard_reason': 'metadata edit'})['case']
                assert case['standard_fields'] == content and case['standard_validation']['valid']
                assert case['updated_at'] != before['updated_at']
            before = current(cid)
            call('PUT', p + '/' + cid, {'updated_at': before['updated_at'], 'expected_updated_at': 'stale',
                 'module': 'ambiguous', 'standard_reason': 'edit'}, 409, 'case_revision_conflict')
            assert current(cid) == before
            call('PUT', p + '/' + cid, {'updated_at': case['updated_at'],
                'expected_updated_at': case['updated_at'], 'module': 'both stamps', 'standard_reason': 'edit'})

            # Pause the old PUT after its API read; the native HTTP save commits before its internal reread.
            before = current(cid)
            observed, release = threading.Event(), threading.Event()
            real_get = case_store.get_case
            def interleaved_read(pid, case_id):
                row = real_get(pid, case_id)
                if case_id == cid and not observed.is_set():
                    observed.set()
                    assert release.wait(15), 'HTTP writer did not release the reader'
                return row
            latest_content = {**deepcopy(content), 'title': '并发更新的标题'}
            with patch.object(case_store, 'get_case', side_effect=interleaved_read), \
                    ThreadPoolExecutor(max_workers=1, thread_name_prefix='boundary-reader') as workers:
                pending = workers.submit(request, 'PUT', p + '/' + cid, {'updated_at': before['updated_at'],
                    'name': content['title'], 'standard_fields': content, 'standard_reason': 'stale edit'}, 409, 'case_revision_conflict')
                try:
                    assert observed.wait(15), 'Old PUT did not reach the API read'
                    latest = call('POST', q + '/cases', {'request_id': 'race-native', 'case_id': cid,
                        'expected_updated_at': before['updated_at'], 'content': latest_content, 'reason': 'new source'})
                finally:
                    release.set()
                pending.result(timeout=15)
            assert current(cid) == latest
            call('PUT', p + '/' + cid, {'expected_updated_at': before['updated_at'],
                'name': content['title'], 'standard_fields': content, 'standard_reason': 'stale edit'}, 409, 'case_revision_conflict')

            # Two old PUTs with the same client CAS cannot both commit.
            gate = threading.Barrier(2)
            real_fields = case_store._row_fields
            def prepared_together(raw, **kwargs):
                fields = real_fields(raw, **kwargs)
                if raw.get('module', '').startswith('competing-'):
                    gate.wait(timeout=15)
                return fields
            before = current(cid)
            with patch.object(case_store, '_row_fields', side_effect=prepared_together), ThreadPoolExecutor(max_workers=2) as workers:
                pending = [workers.submit(request, 'PUT', p + '/' + cid,
                    {stamp: before['updated_at'], 'module': f'competing-{i}', 'standard_reason': 'concurrent edit'}, None)
                    for i, stamp in enumerate(('updated_at', 'expected_updated_at'))]
                results = [item.result(timeout=20) for item in pending]
            assert sorted(status for status, _ in results) == [200, 409], results
            winner = next(value['case'] for status, value in results if status == 200)
            assert current(cid)['module'] == winner['module']

            # Inherited or explicitly supplied standard fields cannot hide changed canonical text.
            for key, value in {'name': '伪造标题', 'precondition': '未登录', 'steps': ['另一操作'],
                               'expected': ['另一预期'], 'steps_raw': '隐藏操作', 'expected_raw': '隐藏预期'}.items():
                before = current(cid)
                call('PUT', p + '/' + cid, {'updated_at': before['updated_at'], key: value,
                    'standard_reason': 'inconsistent edit'}, 409, 'standard_case_content_conflict:')
                assert current(cid) == before
            before = current(cid)
            call('PUT', p + '/' + cid, {'updated_at': before['updated_at'],
                'standard_fields': {**latest_content, 'title': '隐藏在规范字段中的标题'},
                'standard_reason': 'contradiction'}, 409, 'standard_case_content_conflict:title')
            edited_content = {**latest_content, 'preconditions': ['重新登录', '指定订单存在']}
            edited = call('POST', q + '/cases', {'request_id': 'list-edit', 'case_id': cid,
                'expected_updated_at': before['updated_at'], 'content': edited_content, 'reason': 'correct preconditions'})
            assert edited['standard_fields'] == edited_content and edited['precondition'] == '重新登录\n指定订单存在'

            # Localized field mappings retain list types through save, edit and old PUT validation.
            names = {'title': '标题', 'preconditions': '前置条件', 'steps': '操作步骤', 'expected': '预期结果'}
            mapped_rules = {**deepcopy(rules), 'required': list(names.values()), 'mapping': names,
                            'fields': {names[key]: value for key, value in rules['fields'].items()}}
            mapped_rules['fields']['preconditions'] = {'type': 'list'}
            mapped_profile = call('POST', q + '/standards', {'request_id': 'mapped-profile', 'profile_id': '中文规范',
                'kind': 'case', 'name': '中文列表规范', 'rules': mapped_rules})
            mapped_content = {names[key]: value for key, value in content.items()}
            assert call('POST', q + '/standards/validate', {'kind': 'case', 'profile_id': '中文规范',
                'revision': 1, 'content': mapped_content})['valid']
            mapped = call('POST', q + '/cases', {'request_id': 'mapped-create', 'profile_id': '中文规范',
                'profile_revision': 1, 'content': mapped_content})
            mapped_content = {**mapped_content, '标题': '中文编辑', '前置条件': ['编辑前置'],
                              '操作步骤': ['明确操作'], '预期结果': ['明确结果']}
            mapped = call('POST', q + '/cases', {'request_id': 'mapped-edit', 'case_id': mapped['case_id'],
                'expected_updated_at': mapped['updated_at'], 'content': mapped_content, 'reason': '中文修订'})
            assert mapped['standard_fields'] == mapped_content and mapped['precondition'] == '编辑前置'
            mapped = call('PUT', p + '/' + mapped['case_id'], {'updated_at': mapped['updated_at'],
                          'module': '中文模块', 'standard_reason': '中文元数据编辑'})['case']
            assert mapped['standard']['hash'] == mapped_profile['hash'] and mapped['standard_validation']['valid']
            call('PUT', p + '/' + mapped['case_id'], {'updated_at': mapped['updated_at'], 'steps': ['绕过映射'],
                'standard_reason': '矛盾'}, 409, 'standard_case_content_conflict:steps')

            # Shared batch/import writers distinguish the client's CAS from their preparation snapshot.
            row = current(cid)
            no_cas = {key: value for key, value in row.items() if key not in {'updated_at', 'expected_updated_at'}}
            reject_write(lambda: case_store.save_case(project, no_cas), 'case_revision_conflict')
            reject_write(lambda: case_store.upsert_cases(project, '', [no_cas]), 'case_revision_conflict')
            reject_write(lambda: case_store.apply_import_row(project, '', no_cas, on_conflict='overwrite'), 'case_revision_conflict')
            assert current(cid) == row
            with execution_user(actor):
                case_store.upsert_cases(project, '', [row])
                row = current(cid)
                prepared = case_store.prepare_import_row(project, '', no_cas, on_conflict='overwrite',
                    expected_updated_at=row['updated_at'])
                with database.session_scope() as db:
                    from sqlalchemy import text
                    db.execute(text('BEGIN IMMEDIATE'))
                    state, imported = case_store.apply_prepared_import(db, prepared)
                assert state == 'updated' and imported['standard_fields'] == row['standard_fields']
                stale = {**current(cid), 'updated_at': row['updated_at']}
                reject_write(lambda: case_store.upsert_cases(project, '', [stale]), 'case_revision_conflict')
                reject_write(lambda: case_store.apply_import_row(project, '', stale, on_conflict='overwrite'), 'case_revision_conflict')
                shared_checks += 2

            # Archive/restore is revisioned and ordinary writers cannot edit a deprecated case.
            before = current(cid)
            with database.session_scope() as db:
                db.add(CaseScript(project_id=project, case_id=cid, run_body='preserved body', digest='preserved'))
            bundle = load_bundle(project, cid, 'web')
            call('PUT', p + '/' + cid, {'updated_at': before['updated_at'], 'lifecycle': 'deprecated',
                'standard_reason': 'bypass archive'}, 400, 'standard_case_requires_revisioned_lifecycle')
            archived = call('POST', q + '/cases/' + cid + '/lifecycle', {'expected_updated_at': before['updated_at'],
                'operation': 'archive', 'reason': 'superseded'})
            assert archived['lifecycle'] == 'deprecated'
            for body in ({'lifecycle': 'active'}, {'module': 'archived edit'}, {'script_path': 'cases/changed.py'}):
                call('PUT', p + '/' + cid, {'updated_at': archived['updated_at'], 'standard_reason': 'bypass', **body},
                     400, 'standard_case_restore_required')
                assert current(cid) == archived
            call('POST', q + '/cases', {'request_id': 'archived-edit', 'case_id': cid,
                'expected_updated_at': archived['updated_at'], 'content': edited_content, 'reason': 'edit'},
                422, 'standard_case_restore_required')
            reject_write(lambda: case_store.upsert_cases(project, '', [archived]), 'standard_case_restore_required')
            reject_write(lambda: case_store.apply_import_row(project, '', archived, on_conflict='overwrite'), 'standard_case_restore_required')
            call('POST', q + '/cases/' + cid + '/lifecycle', {'expected_updated_at': before['updated_at'],
                'operation': 'restore', 'reason': 'stale'}, 409, 'case_revision_conflict')
            restored = call('POST', q + '/cases/' + cid + '/lifecycle', {'expected_updated_at': archived['updated_at'],
                'operation': 'restore', 'reason': 'returned'})
            assert restored['lifecycle'] == 'active' and restored['standard_fields'] == edited_content
            assert load_bundle(project, cid, 'web') == bundle

            # Existing legacy/source-bound execution text and script selection remain untouched.
            for case_id in ('legacy', 'bound'):
                old = current(case_id)
                bundle = load_bundle(project, case_id, 'web')
                saved = call('PUT', p + '/' + case_id, {'module': 'compatible metadata'})['case']
                assert 'standard' not in saved and saved['tags'] == old['tags']
                assert all(saved[key] == old[key] for key in ('precondition', 'steps', 'expected', 'steps_raw', 'expected_raw', 'meta'))
                assert load_bundle(project, case_id, 'web') == bundle
                if case_id == 'bound':
                    assert saved['source_binding'] == old['source_binding']
                    call('PUT', p + '/bound', {'name': 'changed source'}, 400, 'source_bound_fields_readonly')
                else:
                    retired = call('PUT', p + '/legacy', {'lifecycle': 'deprecated'})['case']
                    assert retired['lifecycle'] == 'deprecated'
                    call('PUT', p + '/legacy', {'lifecycle': 'active'}, 400, 'standard_case_restore_required')
                    call('PUT', p + '/legacy', {'module': 'retired edit'}, 400, 'standard_case_restore_required')
            with database.session_scope() as db:
                for case_id in (cid, mapped['case_id']):
                    extra = db.query(ProjectCase).filter_by(project_id=project, case_id=case_id).one().extra
                    assert 'expected_updated_at' not in extra and 'updated_at' not in extra
        database.engine.dispose()
    print(json.dumps({'status': 'passed', 'http_checks': http_checks, 'shared_writer_checks': shared_checks,
        'coverage': ['client CAS aliases and deterministic HTTP races', 'canonical/standard-fields consistency',
                     'list and localized save/edit', 'archive/restore boundaries', 'legacy/source-bound script selection'],
        'data': 'temporary directory removed', 'business_testing': 'not_run'}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
