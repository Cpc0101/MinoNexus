#!/usr/bin/env python3
"""Disposable legacy-layout migration and access-preservation checks."""
import json
from pathlib import Path
import sqlite3
import tempfile
from migrate_local_legacy_quality import migrate


def main():
    with tempfile.TemporaryDirectory(prefix='mino-legacy-quality-') as root:
        p=Path(root)/'mino.db'
        with sqlite3.connect(p) as d:
            d.execute('CREATE TABLE case_revisions(revision_id TEXT,owner_user_id TEXT,project_id TEXT,case_id TEXT,revision INT,source JSON,source_digest TEXT,compile_input JSON,input_digest TEXT,origin JSON,created_at TEXT)')
            d.execute('CREATE TABLE project_members(project_id TEXT,user_id TEXT,role TEXT,added_by TEXT,added_at INT)')
            source=json.dumps({'name':'fixture','steps':['inspect'],'expected':['ready']})
            d.execute('INSERT INTO case_revisions VALUES(?,?,?,?,?,?,?,?,?,?,?)',('rev','owner','project','A',1,source,'original-hash',source,'input-hash','{}','2026-01-01T00:00:00Z'))
            d.execute('INSERT INTO project_members VALUES(?,?,?,?,?)',('project','viewer','viewer','owner',1700000000))
        try:migrate(p)
        except ValueError as e:assert 'access_review' in str(e)
        else:raise AssertionError('viewer must not become editor')
        with sqlite3.connect(p) as d:
            d.execute('DELETE FROM project_members')
        assert not migrate(p)['applied']
        assert migrate(p,apply=True)['applied']
        with sqlite3.connect(p) as d:
            original=d.execute('SELECT * FROM legacy_case_revisions_preserved').fetchone()
            row=d.execute('SELECT id,snapshot,state FROM case_revisions').fetchone()
            assert row[0]==original[0] and row[2]=='legacy_imported'
            assert json.loads(row[1])['_legacy_revision']['source_digest']=='original-hash'
        backup=p.with_name('mino.db.pre-legacy-quality.backup')
        with sqlite3.connect(backup) as d:
            assert d.execute('SELECT revision_id FROM case_revisions').fetchone()[0]=='rev'
        try:migrate(p,apply=True)
        except ValueError as e:assert 'legacy_schema' in str(e)
        else:raise AssertionError('repeated migration must fail closed')
    print('PASS: disposable legacy migration, full-history/backup preservation, viewer access rejection and duplicate-operation checks')


if __name__=='__main__':main()
