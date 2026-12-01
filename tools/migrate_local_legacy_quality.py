#!/usr/bin/env python3
"""Explicit stopped-installation migration; preserve complete legacy tables."""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3

LEGACY_CASE = {'revision_id','owner_user_id','project_id','case_id','revision','source','source_digest','compile_input','input_digest','origin','created_at'}
LEGACY_MEMBER = {'project_id','user_id','role','added_by','added_at'}
CASE_DDL = """CREATE TABLE case_revisions (id VARCHAR PRIMARY KEY NOT NULL, project_id VARCHAR NOT NULL, case_id VARCHAR NOT NULL,
 revision INTEGER NOT NULL, content_hash VARCHAR NOT NULL, snapshot JSON NOT NULL, state VARCHAR NOT NULL, created_by VARCHAR NOT NULL,
 created_at VARCHAR NOT NULL, UNIQUE(project_id,case_id,revision))"""
MEMBER_DDL = """CREATE TABLE project_members (project_id VARCHAR NOT NULL, user_id VARCHAR NOT NULL, added_by VARCHAR NOT NULL,
 added_at_ms INTEGER NOT NULL, PRIMARY KEY(project_id,user_id))"""


def migrate(path, *, apply=False):
    path = Path(path).resolve(strict=True)
    if path.name != 'mino.db':
        raise ValueError('explicit_mino_db_required')
    with sqlite3.connect('file:' + str(path) + '?mode=ro', uri=True) as db:
        columns = {t: {r[1] for r in db.execute('PRAGMA table_info(' + t + ')')} for t in ('case_revisions','project_members')}
        if columns != {'case_revisions': LEGACY_CASE, 'project_members': LEGACY_MEMBER}:
            raise ValueError('not_the_reviewed_legacy_schema')
        db.row_factory = sqlite3.Row
        cases = [dict(r) for r in db.execute('SELECT * FROM case_revisions')]
        members = [dict(r) for r in db.execute('SELECT * FROM project_members')]
        if any(m['role'] not in {'owner', 'admin', 'maintainer', 'editor'} for m in members):
            raise ValueError('legacy_read_only_members_require_explicit_access_review')
    converted = []
    for row in cases:
        source, snapshot = json.loads(row['source']), json.loads(row['compile_input'])
        if not isinstance(source, dict) or not isinstance(snapshot, dict):
            raise ValueError('legacy_snapshot_invalid')
        snapshot = {**snapshot, 'case_id':row['case_id'], 'project_id':row['project_id'],
                    '_legacy_revision': {key:row[key] for key in ('revision_id','owner_user_id','source','source_digest','input_digest','origin')}}
        canonical = json.dumps(snapshot, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        converted.append((row['revision_id'], row['project_id'], row['case_id'], row['revision'],
            hashlib.sha256(canonical.encode()).hexdigest(), json.dumps(snapshot, ensure_ascii=False),
            'legacy_imported', row['owner_user_id'], row['created_at']))
    if len({(r[1],r[2],r[3]) for r in converted}) != len(converted):
        raise ValueError('legacy_revision_collision_requires_review')
    result = {'database': str(path), 'case_revisions':len(cases), 'members':len(members),
              'legacy_tables_preserved':True, 'new_history_state':'legacy_imported', 'applied':False}
    if not apply:
        return result
    # The service must be stopped; an independent clone is retained before any DDL.
    backup = path.with_name('mino.db.pre-legacy-quality.backup')
    if backup.exists():
        raise ValueError('backup_already_exists_review_original_operation')
    backup.touch(mode=0o600, exist_ok=False)
    with sqlite3.connect('file:' + str(path) + '?mode=ro', uri=True) as source, sqlite3.connect(backup) as destination:
        source.backup(destination)
    with sqlite3.connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('ALTER TABLE case_revisions RENAME TO legacy_case_revisions_preserved')
        db.execute('ALTER TABLE project_members RENAME TO legacy_project_members_preserved')
        db.execute(CASE_DDL); db.execute(MEMBER_DDL)
        db.executemany('INSERT INTO case_revisions VALUES (?,?,?,?,?,?,?,?,?)', converted)
        db.executemany('INSERT INTO project_members VALUES (?,?,?,?)', [
            (r['project_id'],r['user_id'],r['added_by'] or '', int(r['added_at'] or 0) * (1 if int(r['added_at'] or 0) >= 1_000_000_000_000 else 1000)) for r in members])
        assert db.execute('SELECT COUNT(*) FROM legacy_case_revisions_preserved').fetchone()[0] == len(cases)
        assert db.execute('SELECT COUNT(*) FROM case_revisions').fetchone()[0] == len(cases)
        assert db.execute('SELECT COUNT(*) FROM project_members').fetchone()[0] == len(members)
        db.commit()
    return {**result,'applied':True,'backup':str(backup)}


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--database',required=True)
    parser.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    print(json.dumps(migrate(args.database,apply=args.apply),ensure_ascii=False))
