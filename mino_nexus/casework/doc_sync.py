"""Compatibility entrypoints; external document reading belongs to native skills."""


def list_due_feishu_sources(*, limit=5):
    return []


def sync_source_now(source_id):
    raise ValueError('integration_agent_native: deliver a new document revision with quality_document_save')


def doc_sync_tick(*, limit=5):
    return 0
