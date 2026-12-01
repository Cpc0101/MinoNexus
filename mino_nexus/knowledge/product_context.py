"""Project-scoped design facts derived from immutable document revisions."""
from copy import deepcopy
import json
import re
from urllib.parse import parse_qs, urlsplit

from mino_nexus.contract.quality import digest
from mino_nexus.models.document_revision import DocumentRevision

SECTIONS = ('design_nodes', 'design_interactions', 'design_flows', 'design_gaps')


def requested_scope(url, node_ids):
    try:
        parsed = urlsplit(url)
        parts = parsed.path.strip('/').split('/')
        if (parsed.scheme != 'https' or parsed.hostname not in {'figma.com', 'www.figma.com'}
                or parsed.username or parsed.password or parsed.port not in (None, 443)
                or len(parts) < 2 or parts[0] not in {'file', 'design', 'proto'}
                or not re.fullmatch(r'[A-Za-z0-9_-]{6,128}', parts[1])):
            raise ValueError('figma_source_url_invalid')
        ids = node_ids or parse_qs(parsed.query).get('node-id', [])[:1]
        ids = list(dict.fromkeys(x.replace('-', ':', 1) if re.fullmatch(r'\d+-\d+', x) else x for x in ids))
        if not ids or any(not re.fullmatch(r'\d+:\d+(?:;[^\s/?#]{1,200})?', x) for x in ids):
            raise ValueError('figma_node_ids_invalid')
        return parts[1], ids
    except (TypeError, IndexError) as exc:
        raise ValueError('figma_source_url_invalid') from exc


def validate_snapshot(snapshot):
    if (not isinstance(snapshot, dict) or type(snapshot.get('schema_version')) is not int
            or snapshot['schema_version'] != 1 or snapshot.get('kind') != 'figma'
            or not isinstance(snapshot.get('version'), str)
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', snapshot['version'])
            or not isinstance(snapshot.get('file_key'), str)
            or not re.fullmatch(r'[A-Za-z0-9_-]{6,128}', snapshot['file_key'])
            or snapshot.get('test_result') != 'not_executed'
            or snapshot.get('business_rules') != 'not_inferred'):
        raise ValueError('figma_snapshot_invalid')
    try:
        blob = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        actual_hash = digest({k: v for k, v in snapshot.items() if k != 'content_hash'})
    except (TypeError, ValueError, RecursionError, OverflowError) as exc:
        raise ValueError('figma_snapshot_invalid') from exc
    if len(blob) > 1_500_200:
        raise ValueError('figma_snapshot_too_large')
    if actual_hash != snapshot.get('content_hash'):
        raise ValueError('figma_snapshot_hash_mismatch')
    scope = snapshot.get('scope')
    if (not isinstance(scope, dict) or scope.get('kind') != 'selected_nodes' or scope.get('complete') is not True
            or scope.get('whole_file') is not False or not isinstance(scope.get('root_ids'), list)
            or not 1 <= len(scope['root_ids']) <= 20 or any(not isinstance(x, str) for x in scope['root_ids'])
            or len(set(scope['root_ids'])) != len(scope['root_ids'])):
        raise ValueError('figma_snapshot_scope_invalid')
    for section in ('nodes', 'interactions', 'flow_starting_points', 'gaps'):
        if not isinstance(snapshot.get(section), list) or any(not isinstance(x, dict) for x in snapshot[section]):
            raise ValueError('figma_snapshot_section_invalid')
    ids = [n.get('id') for n in snapshot['nodes']]
    edge_ids = [n.get('id') for n in snapshot['interactions']]
    if (not 1 <= len(ids) <= 5000 or any(not isinstance(nid, str) or not nid for nid in ids)
            or len(set(ids)) != len(ids) or not set(scope['root_ids']) <= set(ids)
            or any(not isinstance(nid, str) or not nid for nid in edge_ids) or len(set(edge_ids)) != len(edge_ids)):
        raise ValueError('figma_snapshot_nodes_invalid')
    for item in snapshot['nodes'] + snapshot['interactions']:
        ref = item.get('source_ref')
        nid = item.get('source_node_id', item.get('id'))
        if (not isinstance(ref, dict) or ref.get('file_key') != snapshot['file_key']
                or ref.get('version') != snapshot['version'] or ref.get('node_id') != nid):
            raise ValueError('figma_snapshot_source_mismatch')
    for interaction in snapshot['interactions']:
        if (interaction.get('runtime_verified') is not False or interaction.get('evidence') != 'design_declared'
                or interaction.get('source_node_id') not in ids or not isinstance(interaction.get('actions'), list)
                or any(not isinstance(x, dict) for x in interaction['actions'])):
            raise ValueError('figma_snapshot_evidence_invalid')
    return snapshot


def load_snapshot(row):
    if (row.provenance or {}).get('kind') != 'figma':
        return None
    try:
        return validate_snapshot(json.loads(row.content))
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError('figma_snapshot_invalid') from exc


def sections(db, project_id, documents):
    result = {key: [] for key in SECTIONS}
    issues = []
    for doc in documents:
        row = db.get(DocumentRevision, doc['revision_id'])
        if not row or row.project_id != project_id:
            raise ValueError('document_missing')
        try:
            snapshot = load_snapshot(row)
        except ValueError as exc:
            issues.append({'kind': str(exc), 'revision_id': row.id})
            continue
        if snapshot is None:
            continue
        ref = {'revision_id': row.id, 'document_id': row.document_id,
               'file_key': snapshot['file_key'], 'version': snapshot['version'],
               'source_url': row.source_url, 'scope': deepcopy(snapshot['scope'])}
        for dest, src in zip(SECTIONS, ('nodes', 'interactions', 'flow_starting_points', 'gaps')):
            for value in snapshot[src]:
                result[dest].append({**deepcopy(value), 'document_ref': ref})
        if not snapshot['interactions']:
            result['design_gaps'].append({'kind': 'prototype_not_configured_in_selected_nodes', 'document_ref': ref})
    return result, issues


def changes(db, project_id, before, after):
    gaps = []
    def index(documents):
        result = {}
        for doc in documents:
            row = db.get(DocumentRevision, doc['revision_id'])
            if not row or row.project_id != project_id:
                raise ValueError('document_missing')
            try:
                snapshot = load_snapshot(row)
            except ValueError as exc:
                gaps.append({'kind': str(exc), 'document_id': row.document_id})
                continue
            if snapshot:
                result[row.document_id] = snapshot
        return result
    left, right = index(before), index(after)
    edits = []
    for did in sorted(set(left) | set(right)):
        old, new = left.get(did), right.get(did)
        if old is None or new is None:
            gaps.append({'kind': 'design_document_scope_changed', 'document_id': did})
            continue
        if old['file_key'] != new['file_key'] or set(old['scope']['root_ids']) != set(new['scope']['root_ids']):
            gaps.append({'kind': 'design_node_scope_changed', 'document_id': did})
            continue
        for section in ('nodes', 'interactions', 'flow_starting_points'):
            def key(n):
                return n['id'] if section != 'flow_starting_points' else str(n.get('page_id', '')) + '/' + str(n.get('node_id', ''))
            a = {key(n): {k: v for k, v in n.items() if k != 'source_ref'} for n in old[section]}
            b = {key(n): {k: v for k, v in n.items() if k != 'source_ref'} for n in new[section]}
            for nid in sorted(set(a) | set(b)):
                if a.get(nid) != b.get(nid):
                    edits.append({'document_id': did, 'file_key': old['file_key'], 'node_id': nid,
                        'section': section, 'change': 'added' if nid not in a else 'removed' if nid not in b else 'modified',
                        'before_version': old['version'], 'after_version': new['version'],
                        'before': a.get(nid), 'after': b.get(nid), 'evidence': 'design_declared'})
    return edits, gaps
