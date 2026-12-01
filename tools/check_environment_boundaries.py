"""Public identity integration in temporary production/development data roots."""
import ast
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='nexus-environment-boundaries-') as folder:
        root = Path(folder).resolve()
        with patch.dict(os.environ, {'MINO_NEXUS_MODE': 'production',
                'MINO_NEXUS_DATA_DIR': str(root / 'production'),
                'MINO_NEXUS_DEV_DATA_DIR': str(root / 'development'),
                'MINO_NEXUS_PUBLIC_URL': 'https://nexus.example.invalid:8443',
                'MINO_WORKBENCH_PUBLIC_URL': 'https://workbench.example.invalid:443'}):
            import mino_nexus.startup
            from mino_nexus.core.database import DB_PATH, ensure_db
            assert DB_PATH.resolve().is_relative_to(root)
            ensure_db()
            (DB_PATH.parent / "instance-id").write_text("00000000-0000-0000-0000-000000000001")
            from mino_nexus.core.public_endpoints import public_base, nexus_base
            from mino_nexus.core.mdns import public_urls, mdns_enabled
            from mino_nexus.api.scout_install import public_nexus_url
            from mino_nexus.api.rSys import sys_server_info, sys_runtime
            from mino_nexus.api.ws.observers import _server_info
            from mino_nexus.casework.run_store import _report_url
            from mino_nexus.assistant.assistant_reports import configuration
            from mino_nexus.platform.identity import execution_user
            from fastapi import HTTPException
            from starlette.requests import Request
            request = Request({'type': 'http', 'scheme': 'http', 'path': '/', 'root_path': '',
                'server': ('127.0.0.1', 50104), 'headers': [], 'query_string': b''})
            assert nexus_base() == 'https://nexus.example.invalid'
            assert public_nexus_url(request) == nexus_base()
            assert public_urls()['node_ws_url'] == 'wss://nexus.example.invalid/node'
            assert not mdns_enabled()
            for invalid in ('http://nexus.example.invalid', 'https://localhost', 'https://10.0.0.1',
                            'https://[::1]', 'https://nexus.example.invalid:50104',
                            'https://user:secret@nexus.example.invalid', 'https://mino.local',
                            'https://nexus.example.invalid?query=1', 'https://nexus.example.invalid/mcp'):
                assert public_base(invalid) == '', invalid
            with execution_user('synthetic-owner'):
                for data in (sys_server_info(), sys_runtime(request), _server_info()):
                    encoded = json.dumps(data)
                    assert '50104' not in encoded and 'mino.local' not in encoded and '8443' not in encoded, encoded
                doc = {'project_id': 'project', 'app_id': 'app', 'run_id': 'run'}
                assert _report_url(doc).startswith('https://workbench.example.invalid/testing/')
                with patch.dict(os.environ, {'MINO_NEXUS_PUBLIC_URL': '', 'MINO_WORKBENCH_PUBLIC_URL': ''}):
                    assert public_urls()['http_url'] == ''
                    assert _report_url(doc) == ''
                    assert configuration('synthetic-owner')['available'] is False
                    assert configuration('synthetic-owner')['source'] == 'unconfigured'
                    try:
                        public_nexus_url(request)
                    except HTTPException as exc:
                        assert exc.status_code == 503
                    else:
                        raise AssertionError('Missing public URL generated installation endpoint')
            with patch.dict(os.environ, {'MINO_NEXUS_MODE': 'development', 'MINO_NEXUS_PUBLIC_URL': ''}):
                assert public_urls(50101)['http_url'].endswith(':50101')
                from mino_nexus.core.paths import data_dir
                assert data_dir() == root / 'development'
            for name in ('check_batch_progress.py', 'check_execution_contracts.py',
                         'check_obligation_closeout.py', 'check_scout_stop_wire.py'):
                source = (Path(__file__).parent / name).read_text()
                ast.parse(source)
                assert 'MINO_NEXUS_DEV_DATA_DIR' in source and 'MINO_NEXUS_MODE' in source
    print('PASS: production public URLs, missing-config rejection, reports, WS/runtime identity, isolated data roots')


if __name__ == '__main__':
    main()
