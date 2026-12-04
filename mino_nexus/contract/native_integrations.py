"""Official entrypoints, never credentials or provider execution proxies."""
from copy import deepcopy

ENTRIES = [
    {'id': 'lark', 'name': 'Lark CLI', 'repository': 'https://github.com/larksuite/cli',
     'skill': 'https://github.com/larksuite/cli/tree/main/skills', 'docs': 'https://github.com/larksuite/cli#readme',
     'delivery': 'source_snapshot_and_write_readback', 'execution': 'agent_native'},
    {'id': 'meego', 'name': 'Meegle CLI', 'repository': 'https://github.com/larksuite/meegle-cli',
     'skill': 'https://github.com/larksuite/meegle-cli/tree/main/skills/meegle', 'docs': 'https://github.com/larksuite/meegle-cli#readme',
     'delivery': 'source_snapshot_and_write_readback', 'execution': 'agent_native'},
    {'id': 'figma', 'name': 'Figma MCP', 'repository': 'https://github.com/figma/mcp-server-guide',
     'skill': 'https://github.com/figma/mcp-server-guide', 'docs': 'https://developers.figma.com/docs/figma-mcp-server/',
     'delivery': 'versioned_design_snapshot_not_runtime_evidence', 'execution': 'agent_native'},
]


def entries():
    return {'entries': deepcopy(ENTRIES), 'contract': 'native_delivery.v1',
            'instruction': 'Agent connects/authenticates using the official skill. Deliver complete machine-read source snapshots and original write/readback receipts to Mino. Target UI and execution evidence remain on Scout.'}


def retired():
    return {'reason_code': 'integration_agent_native', 'entry_tool': 'integration_entries',
            'execution': 'agent_native', 'retryable': False, 'credentials_required_by_mino': False}
