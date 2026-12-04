"""Source-order attention windows; blocked cases never disappear from coverage."""
from copy import deepcopy


def policy(value=None):
    value = value or {}
    if not isinstance(value, dict) or set(value) - {'execution_strategy', 'lookahead_cases', 'preparation_scope', 'blocked_policy'}:
        raise ValueError('execution_policy_invalid')
    result = {'execution_strategy': 'case_first', 'lookahead_cases': 5, 'preparation_scope': 'current_case',
              'blocked_policy': 'ask_and_continue_independent', **value}
    if result['execution_strategy'] not in {'case_first', 'batch_first', 'plan_first'} or result['preparation_scope'] not in {'current_case', 'current_batch', 'full'} or result['blocked_policy'] not in {'ask_and_continue_independent', 'strict_wait'} or type(result['lookahead_cases']) is not int or not 1 <= result['lookahead_cases'] <= 20:
        raise ValueError('execution_policy_invalid')
    return result


def project(state, coverage):
    options = policy(state.get('execution_policy'))
    ordered = state.get('source_order') or state.get('expected_units') or state.get('units') or []
    pending = {a['unit']: a for a in coverage.get('next_actions', [])}
    unanswered = set()
    for attempt in state.get('attempts', []):
        request = attempt.get('help_request')
        if request and not (state.get('answers', {}).get(attempt['attempt_id']) or {}).get('answer'):
            unanswered.update(request['affected_units'])
    for gap in state.get('business_gaps', {}).values():
        if gap['status'] == 'open':
            unanswered.update(gap['affected_units'])
    active = next((a for a in reversed(state.get('attempts', [])) if not a.get('outcome')), None)
    current = active['unit'] if active else ''
    blocked = []
    if not current:
        for unit in ordered:
            gap_to_verify = next((g for g in state.get('business_gaps', {}).values()
                                  if g['status'] in {'answered', 'acknowledged'} and unit in g['affected_units']), None)
            if gap_to_verify:
                current = unit
                break
            if unit not in pending:
                continue
            action = pending[unit]
            waiting = unit in unanswered or action.get('action') in {'wait_dependency', 'waiting_business_answer',
                      'reconcile_unknown_write', 'reconcile_original_attempt'} or action.get('stage') == 'blocked'
            if waiting:
                blocked.append(unit)
                if options['blocked_policy'] == 'strict_wait':
                    current = unit
                    break
                continue
            current = unit
            break
    start = ordered.index(current) if current in ordered else 0
    window = ordered[start:start + options['lookahead_cases']]
    verify = next((gap for gap in state.get('business_gaps', {}).values() if gap['status'] in {'answered', 'acknowledged'} and current in gap['affected_units']), None)
    return {'policy': options, 'current_case_id': current, 'source_order': deepcopy(ordered),
            'attention_window': window, 'blocked_case_ids': list(dict.fromkeys([*blocked, *unanswered])),
            'next_action': {'action': 'verify_business_answer', 'question_id': verify['question_id'], 'agent_task_id': verify['agent_task_id']} if verify else deepcopy(pending.get(current)), 'all_waiting': bool(pending) and not current,
            'preparation_units': ([current] if current else []) if options['preparation_scope'] == 'current_case' else window if options['preparation_scope'] == 'current_batch' else list(pending),
            'coverage_unchanged': True, 'history_reuse': 'verify_app_build_environment_role_before_reuse'}
