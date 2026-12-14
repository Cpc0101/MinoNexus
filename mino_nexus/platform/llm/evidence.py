import re


def archive_template(row: dict) -> str:
    sha = str(row.get("prompt_sha") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        return ""
    from sqlalchemy.dialects.sqlite import insert
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.prompt_evidence import PromptEvidence
    with session_scope() as db:
        db.execute(insert(PromptEvidence).values(sha=sha, job_id=str(row.get("id") or ""),
            version=int(row.get("prompt_version") or 1), template_json=row).on_conflict_do_nothing(index_elements=["sha"]))
    return sha
