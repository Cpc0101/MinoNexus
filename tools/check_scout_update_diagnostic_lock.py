#!/usr/bin/env python3
"""Isolated maintenance expiry semantics and WAL reader/writer concurrency."""
import asyncio
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-update-diagnostic-lock-') as directory:
        with patch.dict(os.environ, {'MINO_NEXUS_DATA_DIR': directory, 'MINO_NEXUS_DEV_DATA_DIR': directory}):
            import mino_nexus.startup
            from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
            from mino_nexus.models.device_reservation import DeviceReservation
            from mino_nexus.models.run import AppRegressionRun
            from mino_nexus.models.scout_update import ScoutUpdate
            from mino_nexus.resources import node_registry, scout_updates as updates
            assert DB_PATH.resolve().parent == Path(directory).resolve()
            ensure_db()
            live = SimpleNamespace(alive=True, owner_user_id='owner', draining=False,
                                   runtime_capabilities=[{'id': 'node.update', 'contract_version': 1}])
            registry = SimpleNamespace(get_node=lambda _: live)
            params = {'build_id': 'fixture-build', 'release_tag': 'v0.fixture', 'wait_seconds': 1800}
            with sqlite3.connect(DB_PATH) as writer:
                writer.execute('CREATE TABLE diagnostic_writer_fixture (value INTEGER)')
            with session_scope() as db:
                for i in range(2000):
                    sn = f'fixture-{i}'
                    db.add(AppRegressionRun(run_id=sn, owner_user_id='private' if i % 2 else 'owner', status='done',
                        payload={'sns': [sn], 'device_targets': {sn: {'node_id': 'node', 'platform': 'web'}}}))
                    db.add(DeviceReservation(resource_key=f'web:{sn}:lane:0', run_id=sn))
            actual = updates.occupancy
            writes = []

            def diagnostic(db, node_id, owner='', **kwargs):
                db.execute(text('BEGIN'))
                result = actual(db, node_id, owner, **kwargs)
                # This is a second physical connection while the diagnostic's read transaction is live.
                with sqlite3.connect(DB_PATH, timeout=0.05) as writer:
                    writer.execute('BEGIN IMMEDIATE')
                    writer.execute('INSERT INTO diagnostic_writer_fixture VALUES (1)')
                writes.append(True)
                return result

            with patch.object(node_registry, 'get_registry', return_value=registry), patch.object(updates.time, 'time', return_value=1000):
                op = 'diagnostic-lock-fixture'
                updates.request('node', 'owner', op, params)
                with patch.object(updates, 'occupancy', side_effect=diagnostic) as occupied:
                    result = updates.get('node', op, owner='owner')
                    assert occupied.call_count == 1 and writes == [True]
                    observation = result['current_idle_observation']
                    assert observation['reason_codes'] == ['persisted_occupancy']
                    assert observation['occupancy']['other_owner_occupancy']
                    assert len(observation['occupancy']['owner_visible_items']) == 8
                    assert all(item['task_id'].split('-')[-1].isdigit() and
                               int(item['task_id'].split('-')[-1]) % 2 == 0
                               for item in observation['occupancy']['owner_visible_items'])
                with patch.object(updates, 'occupancy', wraps=actual) as occupied, patch.object(updates, '_send', new_callable=AsyncMock) as send:
                    asyncio.run(updates.tick(op))
                    send.assert_not_called()
                    assert occupied.call_count == 1 and occupied.call_args.kwargs['first_only'] is True
                updates.cancel('node', op)
                with patch.object(updates, 'occupancy', side_effect=diagnostic) as occupied:
                    assert updates.get('node', op)['state'] == 'cancelled'
                    assert occupied.call_count == 1 and len(writes) == 2
                legacy = 'legacy-history-fixture'
                updates.request('node', 'owner', legacy, params)
                with session_scope() as db:
                    db.get(ScoutUpdate, legacy).result = {}
                with patch.object(updates.time, 'time', return_value=3000):
                    expired = updates.get('node', legacy)
                    assert expired['result']['reason_code'] == 'idle_expired_history_unknown'
                    assert not expired['update_hold']
                # Unknown transport result is queried under the same operation even beyond deadline.
                unknown = 'unknown-receipt-fixture'
                updates.request('empty', 'owner', unknown, params)
                with patch.object(updates, '_send', new_callable=AsyncMock, side_effect=ConnectionError('fixture')) as send:
                    asyncio.run(updates.tick(unknown))
                    assert send.await_args.args[1] == 'submit'
                with patch.object(updates.time, 'time', return_value=4000), patch.object(updates, '_send', new_callable=AsyncMock,
                        return_value={'operation_id': unknown, 'state': 'not_found'}) as send:
                    asyncio.run(updates.tick(unknown))
                    asyncio.run(updates.tick(unknown))
                    assert [call.args[1] for call in send.await_args_list] == ['status', 'status']
                    result = updates.get('empty', unknown)
                    assert result['state'] == 'needs_operator' and result['update_hold']
                    assert result['dispatched_at'] == 1000
            print('PASS: 2000 retained history rows; active and terminal status diagnostics allow a second WAL writer; one occupancy scan; owner privacy; atomic busy gate; legacy expiry unknown; uncertain submit never replayed')


if __name__ == '__main__':
    main()
