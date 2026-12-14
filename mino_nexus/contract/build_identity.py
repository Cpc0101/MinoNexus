from __future__ import annotations

COMPILE_CONTRACT_REVISION = 17
CATALOG_VERSION = 14


def build_identity() -> dict[str, str | int]:
    from pathlib import Path

    build_version = (Path(__file__).resolve().parents[1] / "VERSION").read_text().strip()
    return {"nexus_version": build_version,
            "compiler_contract": COMPILE_CONTRACT_REVISION,
            "resource_catalog_version": CATALOG_VERSION}
