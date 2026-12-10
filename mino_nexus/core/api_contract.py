"""API readiness consumes authenticated manifests, never host UI facts."""
from __future__ import annotations

from mino_nexus.core.protocol import API_TESTING_FEATURES_V1_REQUIRED, supports_features

FEATURES = list(API_TESTING_FEATURES_V1_REQUIRED)


def runtime_error(node, sn):
    if node is None or sn != f"api{node.node_id}":
        return "api_identity_conflict"
    dev = (node.devices or {}).get(sn)
    if dev is None or dev.platform != "api":
        return "api_identity_conflict"
    from mino_nexus.core.platform_contract import channel_connected
    executor = (node.executors or {}).get("api")
    if not executor or not executor.available or not channel_connected((dev.channels or {}).get("api")):
        return "api_runtime_unavailable"
    rows = getattr(node, "runtime_capabilities", None)
    matches = [r for r in rows if isinstance(r, dict) and r.get("id") == "api.testing"] if isinstance(rows, list) else []
    if len(matches) != 1:
        return "api_testing_contract_required"
    row = matches[0]
    if (row.get("platform") != "api" or row.get("executor") != "api"
            or type(row.get("contract_version")) is not int or row["contract_version"] != 1
            or not supports_features(row.get("features"), API_TESTING_FEATURES_V1_REQUIRED)):
        return "api_testing_contract_required"
    return ""
