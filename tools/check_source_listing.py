#!/usr/bin/env python3
"""Source discovery identity and pagination on a disposable Nexus database."""
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-source-list-') as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root, MINO_NEXUS_MODE='development')
        import mino_nexus.startup
        from mino_nexus.core.database import engine, ensure_db, session_scope
        from mino_nexus.models.project import Project
        from mino_nexus.models.case_source import CaseSource
        from mino_nexus.casework import case_sources
        ensure_db()
        assert Path(engine.url.database).resolve().parent == Path(root).resolve()
        with session_scope() as db:
            db.add(Project(id='p', name='fixture', created_by='owner'))
            for i in range(36):
                db.add(CaseSource(source_id=f'src{i:02d}', project_id='p', owner_user_id='owner',
                    generation=1, kind='sheets', requirement_id='target' if i == 35 else '',
                    configuration={'node_id': 'fixture', 'spreadsheet_token': 'book',
                        'sheet_id': 'HawW12' if i == 35 else 'other', 'range': 'A1:I234'},
                    last_receipt={'read_id': 'read', 'units': [f'TEAM-SPACE-{j}' for j in range(233)],
                                  'complete': True, 'rows': 233, 'content_hash': 'c' * 64}))
        with patch.object(case_sources, 'owned', return_value='owner'):
            a = case_sources.listing('p', summary=True)
            b = case_sources.listing('p', summary=True, offset=a['next_offset'])
            assert a['total'] == 36 and a['has_more'] and not a['response_complete']
            assert b['next_offset'] == 36 and not b['has_more'] and b['response_complete']
            assert len({r['source_id'] for r in a['items'] + b['items']}) == 36
            target = case_sources.listing('p', summary=True, spreadsheet_token='book', sheet_id='HawW12')
            assert target['total'] == 1 and target['items'][0]['source_id'] == 'src35'
            item = target['items'][0]
            assert item['identity']['sheet_id'] == 'HawW12' and item['last_receipt']['units_count'] == 233
            assert len(item['last_receipt']['units_preview']) == 3 and not item['last_receipt']['units_complete']
            assert not target['scope_manifest']
            assert case_sources.listing('p', summary=True, source_id='src35', requirement_id='target')['total'] == 1
            legacy = case_sources.listing('p')
            assert len(legacy['items']) == 36 and len(legacy['items'][0]['last_receipt']['units']) == 233
        import yaml
        spec = yaml.safe_load((Path(__file__).resolve().parents[1] / 'mino_nexus/prompts/assistant/tools/case.source.list.yaml').read_text())
        assert spec['route'] == 'GET /project/{project_id}/case-sources/summary'
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from mino_nexus.api.rCaseSources import router, current_session
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[current_session] = lambda: {'user_id': 'owner'}
        with TestClient(app) as client, patch.object(case_sources, 'owned', return_value='owner'):
            result = client.get('/project/p/case-sources/summary').json()['data']
            assert result['has_more'] and len(result['items']) == 20
            result = client.get('/project/p/case-sources/summary', params={'sheet_id': 'HawW12'}).json()['data']
            assert result['total'] == 1
            assert client.get('/project/p/case-sources/summary', params={'limit': 0}).status_code == 422
            assert len(client.get('/project/p/case-sources').json()['data']['items']) == 36
    print('PASS: 36-source bounded pages; exact source/workbook/sheet/requirement filters; 233-unit explicit incomplete previews; legacy HTTP response preserved; MCP summary default')


if __name__ == '__main__': main()
