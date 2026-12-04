#!/usr/bin/env python3
"""Validate English tool metadata through the real loader and MCP projections."""
import json
import os
from pathlib import Path
import sys
import tempfile

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def ascii_content(value, label):
    assert json.dumps(value, ensure_ascii=False).isascii(), label


def main():
    with tempfile.TemporaryDirectory(prefix='mino-tool-language-') as root:
        os.environ['MINO_NEXUS_DATA_DIR'] = root
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db
        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        from mino_nexus.platform.llm.repo import load_all, prompts_dir, list_assistant_tools
        from mino_nexus.assistant.assistant_tools import openai_tools
        from mino_nexus.assistant.tool_discovery import entry_tools, invocation, schema_hash, search
        from mino_nexus.api.rMcp import _catalog_payload, _tools_payload

        paths = sorted((prompts_dir() / 'assistant' / 'tools').glob('*.yaml'))
        assert paths
        source_ids = set()
        for path in paths:
            source = path.read_text(encoding='utf-8')
            assert source.isascii(), path
            spec = yaml.safe_load(source)
            ascii_content(spec, path)
            assert spec['id'] not in source_ids, path
            source_ids.add(spec['id'])
            assert spec['title'].strip() and spec['description'].strip(), path
        load_all()
        loaded = list_assistant_tools()
        assert {item['id'] for item in loaded} == source_ids
        ascii_content(loaded, 'loaded tool metadata')
        catalog = _catalog_payload()
        ascii_content(catalog, 'MCP catalog and injected binding descriptions')
        ascii_content(entry_tools(), 'progressive discovery entry tools')
        ascii_content(_tools_payload(), 'default MCP tools/list')
        ascii_content(openai_tools(), 'native Agent tool schemas')
        tools = {item['name']: item for item in catalog}
        assert 'agent_task_id' in tools['case_run']['inputSchema']['required']
        assert 'agent_task_id' not in tools['task_get']['inputSchema'].get('required', [])
        assert tools['agent_task_event']['inputSchema']['properties']['status']['enum'] == [
            'running', 'waiting_tool', 'waiting_user', 'paused', 'completed', 'failed', 'cancelled']
        page = search(catalog, {'group': 'cli', 'query': 'Feishu', 'limit': 10})
        assert not {'cli_query', 'cli_execute', 'cli_capabilities', 'figma_read'} & tools.keys()
        assert {'integration_entries', 'source_deliver', 'source_write_receipt', 'quality_standard_list', 'agent_task_inbox'} <= tools.keys()
        ascii_content(page['items'], 'English tool discovery results')
        exact = search(catalog, {'name': 'agent_task_start'})['items'][0]
        assert exact['schema_hash'] == schema_hash(tools['agent_task_start'])
        try:
            invocation(catalog, {'name': 'agent_task_start', 'arguments': {}, 'schema_hash': 'stale'})
        except ValueError as exc:
            assert str(exc) == 'tool_schema_changed', exc
        else:
            raise AssertionError('Stale schema accepted after metadata changes')
        print(f'PASS: {len(paths)} ASCII-English tool YAML files; real prompt loading, MCP/native schemas, '
              'injected metadata, English discovery, unchanged task gates and stale-schema rejection')
        print('Disposable fixtures only; no cloud, device, or business execution.')


if __name__ == '__main__':
    main()
