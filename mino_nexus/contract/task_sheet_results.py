"""Task-column display records; debug observations are never formal verdicts."""
import re

from mino_nexus.contract.execution_report import result

COLORS = {'passed': '#C6EFCE', 'failed': '#FFC7CE', 'skipped': '#FFEB9C',
          'blocked': '#FFEB9C', 'cancelled': '#FFEB9C', 'unverified': '#FFEB9C'}
LABELS = {'passed': '通过', 'failed': '失败', 'skipped': '跳过', 'blocked': '阻塞',
          'cancelled': '已取消', 'unverified': '未验证', 'declined': '未执行'}


def feedback(value):
    value = str(value or '').replace('\r\n', '\n').replace('\r', '\n')
    value = re.sub(r'(?i)\bBearer\s+[^\s]+', 'Bearer [hidden]', value)
    value = re.sub(r'''(?i)(password|passwd|token|secret|otp|验证码|密码)["']?\s*[:=：]\s*(?:"[^"\n]*"|'[^'\n]*'|[^\s,，;；]+)''', r'\1=[hidden]', value)
    value = re.sub(r'[\w.+%-]+@[\w.-]+\.[A-Za-z]{2,}', '[email hidden]', value)
    value = re.sub(r'(?<!\d)1[3-9]\d{9}(?!\d)', '[phone hidden]', value)
    return ''.join(c for c in value if c == '\n' or c == '\t' or ord(c) >= 32).strip()


def formal(doc, case_id):
    cases = [c for c in doc.get('cases', []) if c.get('case_id') == case_id]
    cases += [c for c in doc.get('skipped_cases', []) if c.get('case_id') == case_id]
    states = [result(c, doc) for c in cases]
    if not states or 'pending' in states:
        return None
    verdict = next((s for s in ('failed', 'blocked', 'unverified', 'cancelled', 'declined', 'skipped') if s in states), 'passed')
    text = [LABELS[verdict], '正式执行']
    for c, state in zip(cases, states):
        target = c.get('execution_unit_id') or c.get('sn') or case_id
        text.append(f'{target}: {LABELS.get(state, state)}')
        report = c.get('test_report') or {}
        note = feedback(c.get('summary') or c.get('reason') or report.get('summary'))
        code = feedback(c.get('reason_code') or report.get('reason_code'))
        if code:
            text.append('原因代码: ' + code)
        if note:
            text.append(note)
        elif state != 'passed':
            text.append('未返回详细原因；请查看原 Scout 执行记录。')
        details = (c.get('execution_evidence') or {}).get('obligation_results') or report.get('items') or []
        for detail in details:
            if detail.get('status') not in {'fail', 'failed', 'unknown', 'not_run'}:
                continue
            text.append('检查项: ' + feedback(detail.get('text') or detail.get('source_ref') or '未提供'))
            for field, label in (('expected', '预期'), ('actual', '实际'), ('reason_code', '原因代码')):
                value = feedback(detail.get(field))
                if value:
                    text.append(label + ': ' + value)
        if state == 'unverified':
            text.append('缺少完整封存断言或原文覆盖证据，不能记为通过。')
    return {'verdict': verdict, 'color': COLORS.get(verdict, '#FFEB9C'), 'text': '\n'.join(text)}


def debug(command):
    if command.get('state') not in {'completed', 'cancelled', 'failed'}:
        return None
    outcome = command.get('result') or {}
    validation = outcome.get('validation_status')
    if command.get('state') == 'cancelled' or outcome.get('status') in {'cancelled', 'skipped', 'skip'}:
        verdict = 'skipped' if outcome.get('status') in {'skip', 'skipped'} else 'cancelled'
    elif outcome.get('write_stopped') or outcome.get('execution_started') == 'unknown':
        verdict = 'unverified'
    elif validation == 'assertions_passed' and type(outcome.get('assertions')) is int and outcome['assertions'] > 0 and not outcome.get('inconclusive_steps') and outcome.get('status') == 'completed':
        verdict = 'passed'
    elif validation == 'failed' or outcome.get('status') in {'failed', 'fail'} or command.get('state') == 'failed':
        verdict = 'failed'
    else:
        verdict = 'unverified'
    text = [LABELS[verdict], '请求 ID: ' + command['request_id']]
    code, note = feedback(outcome.get('reason_code')), feedback(outcome.get('summary'))
    if code:
        text.append('原因代码: ' + code)
    if note:
        text.append(note)
    elif verdict != 'passed':
        text.append('未返回详细原因；请查看原 Scout 调试记录。')
    if verdict == 'unverified':
        text.append('仅观察、断言不足或写入结果未知，不能记为通过。')
    return {'verdict': verdict, 'color': COLORS[verdict], 'text': '\n'.join(text)}
