from __future__ import annotations

from mino_nexus import models  # noqa: F401
from mino_nexus.core.database import register_bootstrap


def bootstrap() -> None:
    from mino_nexus.platform.llm.repo import load_all
    from mino_nexus.resources.resource_transition_seed import seed_resource_transition_rules

    load_all()
    seed_resource_transition_rules()


register_bootstrap(bootstrap)
