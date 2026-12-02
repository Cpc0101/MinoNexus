#!/usr/bin/env python3
"""Pure projection smoke: terminal task isolation remains an explicit recovery gap."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_nexus.casework.task_snapshot import snapshot


def main():
    for status in ('cancelled', 'blocked', 'passed'):
        doc = {'run_id': 'fixture', 'status': status, 'cases': [
            {'case_id': 'C1', 'status': status, 'resource_isolated': True}]}
        result = snapshot(doc, view='summary')
        assert result['resource_isolated'] and not result['execution_pending']
        recovery = result['resource_recovery']
        assert not recovery['automatic_replay_allowed'] and not recovery['terminal_status_releases_resources']
        assert 'original' in recovery['required_action'] and 'explicit recovery authorization' in recovery['unknown_outcome']
        assert result['items'] == [] and 'do not replay' in result['next_action']
    clear = snapshot({'run_id': 'fixture', 'status': 'cancelled', 'cases': []}, view='summary')
    assert not clear['resource_isolated'] and 'resource_recovery' not in clear
    print('PASS: cancelled/blocked/passed task status never conceals case isolation; read-only audit and explicit baseline hints; clear task unchanged')


if __name__ == '__main__': main()
