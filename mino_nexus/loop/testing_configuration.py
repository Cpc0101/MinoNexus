"""Forward testing credentials to their owning Scout without Nexus persistence."""
from mino_nexus.core import protocol as P
from mino_nexus.core.async_util import run_sync
from mino_nexus.platform.identity import require_user_id
from mino_nexus.resources.node_registry import get_registry


def call(node_id, settings=None):
    owner = require_user_id()
    node = get_registry().get_node(node_id)
    if node is None or not node.alive or node.send is None:
        raise ValueError('testing_node_unavailable')
    if node.owner_user_id != owner:
        raise PermissionError('testing_node_owner_mismatch')
    request = P.Execute(run_id='testing:' + owner, step_idx=-1, sn='',
                        capability_id='testing.configure' if settings is not None else 'testing.settings',
                        params={'owner_user_id': owner, **({'settings': settings} if settings is not None else {})}, timeout_sec=30)
    response = run_sync(node.send(P.MsgType.EXECUTE, request, timeout=30), timeout=31.0)
    if not isinstance(response, P.Result) or response.status != P.EventStatus.PASS or not isinstance(response.data, dict):
        raise ValueError('testing_configuration_failed')
    return response.data
