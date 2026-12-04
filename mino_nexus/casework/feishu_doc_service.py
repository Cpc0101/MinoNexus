"""飞书 docx / 知识库文档 → 文档库 ingest。"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse


TAG = "FeishuDoc"


def parse_feishu_doc_url(url: str) -> dict[str, str]:
    raw = str(url or "").strip()
    out = {"url": raw, "wiki_token": "", "doc_token": "", "link_type": ""}
    if not raw:
        return out
    wiki_m = re.search(r"/wiki/([A-Za-z0-9]+)", raw, re.I)
    if wiki_m:
        out["wiki_token"] = wiki_m.group(1)
        out["link_type"] = "wiki"
        return out
    doc_m = re.search(r"/docx/([A-Za-z0-9]+)", raw, re.I)
    if doc_m:
        out["doc_token"] = doc_m.group(1)
        out["link_type"] = "docx"
        return out
    path = urlparse(raw).path or ""
    if path.strip("/").endswith("docx"):
        out["link_type"] = "unknown"
    return out


def sync_feishu_document(**kwargs):
    raise ValueError('integration_agent_native: use the official Lark skill and quality_document_save')
