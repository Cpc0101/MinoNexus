"""Estimate a finite batch SLA without adding parallel case budgets serially."""
from collections import defaultdict
import heapq

SCOUT_ADMISSION_WAIT_SECONDS = 300


def batch_budget_seconds(cases, platforms, parallelism, budget, *, web_admission_seconds=0):
    per_target = defaultdict(list)
    for case in cases:
        per_target[str(case.get("sn") or "")].append(max(1, int(budget(case))))
    spans = []
    for sn, costs in per_target.items():
        requested = parallelism.get(sn, 1) if isinstance(parallelism, dict) else parallelism
        lanes = min(len(costs), max(1, int(requested))) if platforms.get(sn) == "web" else 1
        loads = [0] * lanes
        # The shared queue starts longest budgets first; bound each lane's full
        # declared case work plus dispatch overhead, not a mean-work lower bound.
        admission = web_admission_seconds if platforms.get(sn) == "web" else 0
        for cost in sorted(costs, reverse=True):
            load = heapq.heappop(loads)
            heapq.heappush(loads, load + cost + 130 + admission)
        spans.append(max(loads))
    return min(86400, max(spans, default=600) + 10)


def finalize_admitted_budget(doc, lanes, budget):
    policy = doc.get('execution_policy') or {}
    policy['admitted_parallelism'] = dict(lanes)
    if doc.get('execution_kind') == 'debug' or policy.get('run_wall_budget_sec'):
        return
    start = float(policy.get('batch_deadline_at') or 0) - int(policy.get('batch_budget_seconds') or 0)
    if start <= 0:
        return
    total = batch_budget_seconds(doc.get('cases') or [], doc.get('platforms_by_sn') or {}, lanes, budget,
                                 web_admission_seconds=SCOUT_ADMISSION_WAIT_SECONDS if "resource_queue" in doc else 0)
    policy.update(batch_budget_seconds=total, batch_deadline_at=start+total)
