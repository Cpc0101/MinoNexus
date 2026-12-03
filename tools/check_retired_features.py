"""Isolated HTTP checks for retired interfaces; no live Scout or business data."""
from contextlib import ExitStack
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-retired-features-') as temporary:
        os.environ['MINO_NEXUS_DATA_DIR'] = temporary
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = temporary
        import mino_nexus.startup  # noqa: F401
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from mino_nexus.api import rAssistant, rNavFsm, rMcp
        from mino_nexus.api.deps import current_session, app_maintainer
        from mino_nexus.core.database import DB_PATH
        from mino_nexus.assistant import assistant_conversation, assistant_media
        from mino_nexus.resources import node_plugin_call
        assert DB_PATH.resolve().parent == Path(temporary).resolve()
        app = FastAPI()
        app.include_router(rAssistant.router)
        app.include_router(rNavFsm.router)
        app.dependency_overrides[current_session] = lambda: {'user_id': 'audit-user'}
        app.dependency_overrides[app_maintainer] = lambda: {'user_id': 'audit-user'}
        with ExitStack() as stack:
            for owner, name in [(node_plugin_call, 'call_plugin'),
                                (assistant_conversation, 'groups'), (assistant_conversation, 'save_group'),
                                (assistant_media, 'configuration'), (assistant_media, 'configure'),
                                (rAssistant, '_im_nodes'), (rNavFsm.store, 'read_raw'),
                                (rNavFsm.store, 'save_draft')]:
                stack.enter_context(patch.object(owner, name, side_effect=AssertionError('retired dependency called')))
            client = stack.enter_context(TestClient(app))
            requests = [
                ('GET', '/assistant/group-policies', None),
                ('PUT', '/assistant/group-policies', {'channel': 'wechat', 'instance_id': 'old', 'chat_id': 'old', 'enabled': True}),
                ('GET', '/assistant/capabilities', None),
                ('GET', '/assistant/media-settings', None),
                ('PUT', '/assistant/media-settings', {'asr_provider_id': 'old', 'asr_model': 'old'}),
                ('POST', '/nav-fsm/old/alias-governance/apply', {'doc': {'states': []}}),
                ('POST', '/nav-fsm/old/alias-governance/apply', {}),
            ]
            for method, url, body in requests:
                response = client.request(method, url, **({'json': body} if body is not None else {}))
                assert response.status_code == 410, (url, response.status_code, response.text)
            with patch.object(rAssistant.store, 'get_turn', return_value={'surface': 'im'}):
                response = client.get('/assistant/turns/old/messages')
                data = response.json()['data']
                assert response.status_code == 200 and data['available'] is False
                assert data['reason_code'] == 'im_channel_retired' and data['retryable'] is False
                assert '离线' not in data['reason'] and data['messages'] == []
            for status, expected in [('sent', 'saved reply'), ('unconfirmed', '【生成回复，未确认发送】\nsaved reply')]:
                row = {'surface': 'im', 'user_text': 'saved question', 'assistant_text': 'saved reply',
                       'created_at': 1, 'detail': {'delivery_status': status}}
                with patch.object(rAssistant.store, 'get_turn', return_value=row):
                    data = client.get('/assistant/turns/saved/messages').json()['data']
                    assert data['available'] is True and data['source'] == 'nexus_turn'
                    assert [m['text'] for m in data['messages']] == ['saved question', expected]
            with patch.object(rAssistant.store, 'get_turn', return_value=None):
                assert client.get('/assistant/turns/missing/messages').status_code == 404
            with patch.object(rAssistant.store, 'get_turn', return_value={'surface': 'mcp'}):
                data = client.get('/assistant/turns/empty/messages').json()['data']
                assert not data['available'] and 'reason_code' not in data
            with patch.object(assistant_conversation, 'preferences', return_value={'detail': 'brief'}):
                assert client.get('/assistant/preferences').json()['data'] == {'detail': 'brief'}
            with patch.object(rMcp, 'all_tools', return_value=[]):
                specs = rMcp._catalog_payload()
                forward = next(spec for spec in specs if spec['name'] == 'nexus_forward')
                assert 'plugin.im.' not in forward['description'] and 'have been removed' in forward['description']
        print('PASS: 7 retired HTTP requests return 410 without dependencies; historical text preserved; retired IM has no retry; preferences and MCP specs verified')


if __name__ == '__main__':
    main()
