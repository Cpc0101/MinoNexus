from __future__ import annotations

from mino_nexus import models  # noqa: F401 — 注册 ORM 表，ensure_db 建表依赖它
from mino_nexus.core.database import register_bootstrap


def bootstrap() -> None:
    from mino_nexus.platform.llm.repo import load_all
    load_all()
    from mino_nexus.catalog.evidence_seed import register_evidence_capabilities
    from mino_nexus.catalog.self_prove_seed import register_self_prove_capability
    from mino_nexus.catalog.recovery_seed import seed_recovery_rules, register_current_local_capabilities
    from mino_nexus.catalog.resource_transition_seed import seed_resource_transition_rules
    from mino_nexus.catalog.flow_block_seed import seed_global_flow_blocks
    from mino_nexus.loop.login_state_probe import ensure_read_web_auth_capability
    from mino_nexus.catalog.skill_channel import register_program_capabilities
    from mino_nexus.casework.v5_capabilities import register_current_web_capabilities
    register_current_web_capabilities()
    seed_recovery_rules()
    seed_resource_transition_rules()
    seed_global_flow_blocks()
    register_current_local_capabilities()
    register_evidence_capabilities()
    register_self_prove_capability()
    ensure_read_web_auth_capability()
    register_program_capabilities()


register_bootstrap(bootstrap)
