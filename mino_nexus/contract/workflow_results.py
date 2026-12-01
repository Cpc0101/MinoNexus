"""Project source atoms and admitted Scout receipts without prose-derived verdicts."""
from copy import deepcopy

TARGET_KEYS = ('app_id', 'platform', 'environment', 'surface', 'build')


def target_matches(required, actual, inputs_hash=''):
    return (all(actual.get(k, '') == required.get(k, '') for k in TARGET_KEYS)
            and (not required.get('inputs_hash') or required['inputs_hash'] == inputs_hash))


def receipt_index(state):
    rows = deepcopy(state.get('execution_receipts') or {})
    for target in state.get('target_matrix', []):
        for unit in target['case_ids']:
            receipts = rows.setdefault(unit, [])
            if not any(target_matches(target, r.get('target', {}), r.get('inputs_hash', '')) for r in receipts):
                receipts.append({'unit': unit, 'target_id': '', 'task_id': '',
                                 'target': {k: target[k] for k in TARGET_KEYS},
                                 'inputs_hash': target.get('inputs_hash', ''),
                                 'status': 'pending', 'disposition': 'unconfirmed', 'reason_code': 'target_not_admitted'})
    return rows


def source_index(sources):
    from mino_nexus.core.protocol import expectation_obligations
    return {unit: [{'id': part['id'], 'source_ref': ref, 'text': part['text']}
                   for ref, parts in expectation_obligations(source['text']['expectations']).items()
                   for part in parts] for unit, source in sources.items()}


def obligation_progress(state):
    results, pending = [], []
    by_unit = receipt_index(state)
    for unit in state.get('expected_units', state.get('units', [])):
        receipts = by_unit.get(unit, [])
        originals = (state.get('obligation_index') or {}).get(unit, [])
        for receipt in receipts or [{'target_id': '', 'target': {}, 'status': 'pending'}]:
            observed = {r['id']: r for r in receipt.get('obligation_results', [])}
            parts = originals or [{'id': r['id'], 'source_ref': r['source_ref'], 'text': r['text']}
                                     for r in receipt.get('obligation_results', [])]
            for part in parts:
                atom = observed.get(part['id'], {}) if receipt.get('evidence_bound') else {}
                result = {**deepcopy(part), 'unit': unit, 'target_id': receipt.get('target_id', ''),
                          'target': deepcopy(receipt.get('target', {})), 'inputs_hash': receipt.get('inputs_hash', ''),
                          'task_id': receipt.get('task_id', ''), 'receipt_id': receipt.get('receipt_id', ''),
                          'status': atom.get('status', 'not_run'),
                          **{k: atom.get(k, '') for k in ('expected', 'actual', 'observation_id', 'artifact_id', 'checker')}}
                results.append(result)
                if result['status'] not in {'pass', 'fail'}:
                    pending.append(deepcopy(result))
    counts = {'total': len(results), **{k: sum(r['status'] == k for r in results)
              for k in ('pass', 'fail', 'unknown', 'not_run')}}
    return {'counts': counts, 'items': results, 'pending': pending,
            'source_index_complete': set(state.get('obligation_index', {})) == set(state.get('expected_units', []))}


def conclusion(view):
    buckets = {'verified': [], 'product_mismatch': [], 'partial': [], 'not_executed': [], 'out_of_scope': []}
    rows = []
    pending_units = {p['unit'] for p in view['coverage']['obligations']['pending']}
    dependency_units = {d['unit'] for d in view.get('dependencies', []) if d['status'] != 'resolved'}
    for unit in view['expected_units']:
        planned = view['coverage'].get('testing_plan')
        receipts = view['execution_receipts'].get(unit, [])
        if planned:
            part_units = {p['part_id']: {r['case_id'] for r in p['rows']} for p in (view.get('testing_plan') or {}).get('parts', [])}
            applicable_parts = [p for p in planned['parts'] if unit in part_units.get(p['part_id'], set())]
            receipts = [r for p in applicable_parts for r in p['receipts'] if r['unit'] == unit]
            if not applicable_parts:
                decisions = [c for s in (view.get('testing_plan') or {}).get('scopes', []) for c in s['cases'] if c['case_id'] == unit]
                outside = bool(decisions) and all(c['status'] in {'not_applicable', 'excluded'} for c in decisions)
                if outside:
                    buckets['out_of_scope'].append(unit)
                    rows.append({'unit': unit, 'status': 'out_of_scope', 'executed': False, 'fully_judged': False, 'targets': [], 'decisions': deepcopy(decisions)})
                    continue
        executed = bool(receipts) and all(r.get('executed') for r in receipts)
        pending = unit in pending_units
        if planned:
            pending = any(not p['testing_closed'] for p in applicable_parts)
        dependency = unit in dependency_units
        judged = bool(receipts) and not pending and not dependency and all(r.get('judged') and not r.get('resource_isolated') and r.get('execution_started') != 'unknown' and not r.get('business_baseline_pending') for r in receipts)
        passed = judged and all(r.get('status') == 'passed' and r.get('disposition') == 'verified' for r in receipts)
        status = 'verified' if passed else 'product_mismatch' if judged else 'partial' if any(r.get('executed') for r in receipts) else 'not_executed'
        buckets[status].append(unit)
        rows.append({'unit': unit, 'status': status, 'executed': executed, 'fully_judged': judged,
                     'targets': deepcopy(receipts)})
    scope_kind = str(view.get('scope_kind') or 'full')
    smoke = scope_kind == 'smoke'
    return {**({'testing_plan': deepcopy(view['coverage']['testing_plan'])} if view['coverage'].get('testing_plan') else {}), 'authority': 'admitted_scout_receipts', 'scope_kind': scope_kind,
            'selected_units': deepcopy(view.get('selected_units') or []),
            'testing_closed': False if smoke and not view['coverage'].get('testing_plan') else view['coverage']['testing_closed'],
            'all_verified': False if smoke and not view['coverage'].get('testing_plan') else view['coverage']['all_verified'],
            'counts': {k: len(v) for k, v in buckets.items()},
            'units': buckets, 'items': rows, 'obligations': deepcopy(view['coverage']['obligations']),
            'remaining': deepcopy(view['coverage']['next_actions'])}


def closeout_text(result, findings):
    def ids(values):
        return '、'.join(values) or '无'
    accepted = [r['case_id'] for r in findings if r['kind'] == 'accepted_difference']
    bugs = [r['case_id'] for r in findings if r['kind'] == 'bug']
    still = result['units']['partial'] + result['units']['not_executed']
    scope = ''
    if result.get('testing_plan'):
        plan = result['testing_plan']
        scope = '本轮冻结范围：' + str(plan['judged']) + '/' + str(plan['execution_expected']) + ' 组完整判定；通过 ' + str(plan['passed']) + ' 组\n'
        scope += '\n'.join(p['title'] + '：' + str(p['judged']) + '/' + str(p['expected']) + '；通过 ' + str(p['passed']) + '；run=' + (p['run_id'] or '未派单') for p in plan['parts']) + '\n'
    if result.get('scope_kind') == 'smoke':
        scope = ('范围：smoke 子集 ' + str(len(result.get('selected_units') or []))
                 + ' 条，不构成需求全量通过\n')
    if result['units'].get('out_of_scope'):
        scope += '范围外（不计通过）：' + ids(result['units']['out_of_scope']) + '\n'
    return (scope + '通过：' + ids(result['units']['verified']) + '\n'
            + '可接受差异（草稿，待复核）：' + ids(accepted) + '\n'
            + '缺陷草稿（编辑中，未提交）：' + ids(bugs)
            + '；真实回执产品不符：' + ids(result['units']['product_mismatch']) + '\n'
            + '仍未测或未完整判定：' + ids(still))
