"""Persist Agent progress in Nexus SQL; no device or case actions."""
from copy import deepcopy
from datetime import datetime, timezone
import json

from sqlalchemy import text as sql
from mino_nexus.casework.run_store import get_persisted
from mino_nexus.contract.agent_workflow import text, transition, unit_list, workflow_source
from mino_nexus.core.database import session_scope
from mino_nexus.models.agent_workflow import AgentWorkflow, WorkflowReport, WorkflowWake


class _NeedsReceiptSync(Exception):
    pass


def operate(owner_user_id: str, workflow_id: str, operation: str, args: dict) -> dict:
    try:
        return _operate(owner_user_id, workflow_id, operation, args, sync=False)
    except _NeedsReceiptSync:
        # Recompute in a fresh writer transaction; never promote a stale WAL snapshot.
        return _operate(owner_user_id, workflow_id, operation, args, sync=True)


def _operate(owner_user_id: str, workflow_id: str, operation: str, args: dict, *, sync: bool) -> dict:
    owner = text(owner_user_id, "owner_user_id", 128)
    workflow_id = text(workflow_id, "workflow_id", 128)
    if operation == 'schedule':
        from mino_nexus.casework.workflow_wakes import register
        return {'wake': register(owner, workflow_id, args.get('wake'))}
    if operation == 'execution' and (args.get('execution') or {}).get('action') == 'notify' and (args.get('execution') or {}).get('enabled'):
        destination = (args.get('execution') or {}).get('destination') or {}
        from mino_nexus.assistant.store import require_im_binding
        try:
            require_im_binding(owner, str(destination.get('channel') or ''), str(destination.get('node_id') or ''), destination.get('reply_ctx') or {})
        except PermissionError as exc:
            raise ValueError('testing_notification_binding_invalid') from exc
        from mino_nexus.assistant.assistant_gateway import validated_source
        if validated_source({**destination, 'instance_id': str((destination.get('reply_ctx') or {}).get('instance_id') or (destination.get('reply_ctx') or {}).get('bot_uuid') or '')}) != owner:
            raise ValueError('testing_notification_binding_invalid')
    live_projection = operation == 'get' and args.get('section') in {'execution', 'work_package'}
    execution_query = operation == 'execution' and (args.get('execution') or {}).get('action') == 'query'
    read_only = (operation == 'get' and not sync) or execution_query
    if live_projection and (args.get('report_id') or args.get('cursor')):
        raise ValueError('workflow_execution_view_live_only')
    with session_scope() as db:
        # Live projections can read a WAL snapshot without reserving the writer.
        db.execute(sql("BEGIN" if read_only else "BEGIN IMMEDIATE"))
        row = db.get(AgentWorkflow, (owner, workflow_id))
        old = deepcopy(row.state) if row else None
        def archive(state):
            for report in (state or {}).get('reports', []):
                snapshot = report.pop('snapshot', None)
                if snapshot is None:
                    continue
                key = (owner, workflow_id, report['report_id'])
                prior = db.get(WorkflowReport, key)
                if prior and prior.snapshot != snapshot:
                    raise ValueError('workflow_report_immutable')
                if not prior:
                    db.add(WorkflowReport(owner_user_id=owner, workflow_id=workflow_id,
                        report_id=report['report_id'], metadata_json=deepcopy(report), snapshot=snapshot))
            db.flush()
        if not read_only:
            archive(old)
        if operation == "init":
            source_read_id = text(args.get("source_read_id", ""), "source_read_id", 128, required=False)
            if not source_read_id:
                raise ValueError("source_read_id is required")
            # Every init, including an idempotent retry or a legacy-workflow
            # upgrade, revalidates the successful receipt in the same immediate
            # transaction. Explicit compatibility fields must agree instead of
            # being silently replaced by cached workflow values.
            from mino_nexus.casework.case_sources import resolve_successful_read

            canonical = resolve_successful_read(source_read_id, owner, db=db)
            source_requirement = str(canonical.get("requirement_id") or
                                     (canonical.get("source") or {}).get("requirement_id") or "")
            supplied_requirement = text(args.get("requirement_id", ""), "requirement_id", 128,
                                        required=False)
            if supplied_requirement and not source_requirement:
                raise ValueError("source_requirement_unbound")
            if supplied_requirement and source_requirement != supplied_requirement:
                raise ValueError("source_requirement_mismatch")
            expected_units = canonical["expected_units"]
            if "expected_units" in args and args["expected_units"] is not None:
                supplied_units = unit_list(args["expected_units"], "expected_units", required=False)
                if supplied_units != expected_units:
                    raise ValueError("expected_units do not match successful source read")
            if "source" in args and args["source"] is not None:
                supplied_source = workflow_source(args["source"])
                if supplied_source != canonical["source"]:
                    raise ValueError("source does not match successful source read")
            # Use only the validated receipt snapshot. The transition still
            # compares it with any already-locked workflow identity.
            args = {**args, "source_read_id": canonical["read_id"],
                    "expected_units": expected_units, "source": canonical["source"],
                    "project_id": canonical["project_id"], "case_sources": canonical.get("case_sources", {})}
            if source_requirement:
                args["requirement_id"] = source_requirement
        if operation == 'plan':
            if not old:
                raise ValueError('Unknown workflow')
            from mino_nexus.casework.case_sources import resolve_successful_read
            canonical = resolve_successful_read(old.get('source_read_id'), owner, db=db)
            args = {**args, '_canonical_source': canonical.get('case_sources', {}).get(args.get('unit'))}
        if old:
            from mino_nexus.assistant.workflow_sheet_writeback import sync_native_uncertainty
            sync_native_uncertainty(db, owner, old)
            from mino_nexus.contract.workflow_receipts import reduce_receipts, require_task_scope
            from mino_nexus.platform.identity import execution_user
            old = deepcopy(old)
            with execution_user(owner):
                tasks = {tid: get_persisted(db, tid, owner_user_id=owner) for tid in old.get("task_contexts", {})}
                dispositions, executions = reduce_receipts(old, tasks, owner=owner)
                old["observed_dispositions"] = dispositions
                old["execution_receipts"] = executions
                if old.get('testing_plan'):
                    from mino_nexus.contract.testing_plan import sync_receipts
                    sync_receipts(old, tasks, owner)
                if operation == "finish":
                    attempt = next((a for a in old["attempts"] if a["attempt_id"] == args.get("attempt_id")), None)
                    if attempt and attempt["stage"] == "verification" and args.get("task_id"):
                        task = tasks.get(args["task_id"])
                        if task is None:
                            raise ValueError("formal_verification_task_missing")
                        require_task_scope(old, task, owner=owner)
                        rows = executions.get(attempt["unit"], [])
                        if not any(r['task_id'] == args['task_id'] for r in rows):
                            raise ValueError('formal_verification_superseded_attempt')
                        if args.get("outcome") == "complete":
                            if dispositions.get(attempt["unit"]) != "verified":
                                raise ValueError("formal_verification_requires_complete_scout_evidence")
                            args = {**args, "disposition": "verified", "evidence": [r['receipt_id'] for r in rows]}
                        elif args.get('disposition') in {'verified', 'bug', 'product_mismatch'}:
                            if dispositions.get(attempt['unit']) not in {'product_mismatch', 'bug'}:
                                raise ValueError('formal_verification_disposition_mismatch')
                            args = {**args, 'evidence': [r['receipt_id'] for r in rows if r.get('receipt_id')]}
                    elif attempt and attempt["stage"] == "verification" and args.get("outcome") == "complete":
                        raise ValueError("formal_verification_requires_task_id")
        if old and operation == 'execution' and (args.get('execution') or {}).get('action') == 'preparation':
            from mino_nexus.contract.case_receipts import project
            from mino_nexus.contract.execution_evidence import bound
            tid = (args.get('execution') or {}).get('task_id', '')
            preparation_task = get_persisted(db, tid, owner_user_id=owner)
            if not preparation_task or preparation_task.get('owner_user_id') != owner or preparation_task.get('project_id') != old.get('project_id'):
                raise ValueError('testing_preparation_task_scope_mismatch')
            entries = project(preparation_task)['case_receipts']
            old['_preparation_receipts'] = []
            for case in preparation_task.get('cases', []):
                if not case.get('finished_at') or case.get('record_source') != 'scout' or not bound(case, preparation_task):
                    continue
                receipt = next((r for r in entries if r.get('attempt_id') == case.get('attempt_id')), {})
                contract = case['execution_contract']
                old['_preparation_receipts'].append({'task_id': tid, 'receipt_id': receipt.get('receipt_id'),
                    'evidence_bound': True, 'target': deepcopy(contract['target']), 'inputs_hash': contract['inputs_hash'],
                    'script_commit': contract['script_commit'], 'recipes': deepcopy(case.get('execution_evidence', {}).get('recipes', []))})
        if old:
            from mino_nexus.assistant.workflow_calibration_reuse import refresh_dependencies
            refresh_dependencies(db, old, owner, datetime.now(timezone.utc).isoformat())
        if old and operation == 'calibration' and (args.get('calibration') or {}).get('status') == 'verified':
            from mino_nexus.contract.workflow_calibration import key
            calibration = args['calibration']
            receipt = next((r for r in old.get('execution_receipts', {}).get(calibration.get('unit'), [])
                            if r.get('receipt_id') == calibration.get('receipt_id')), None)
            if not receipt:
                raise ValueError('workflow_calibration_requires_formal_receipt')
            task = tasks.get(receipt['task_id']) or {}
            case = next((c for c in task.get('cases', [])
                         if c.get('attempt_id') == receipt.get('attempt_id')
                         and c.get('session_id') == receipt.get('session_id')), {})
            control = (calibration.get('mapping') or {}).get('control')
            evidence = case.get('execution_evidence') or {}
            # Formal trigger proof must include this control, and readback must
            # carry the declared conditions. A receipt alone does not prove alias equivalence.
            results = evidence.get('obligation_results') or []
            proof = next((p for p in results if p.get('source_ref') == calibration.get('source_ref')
                          and p.get('status') == 'pass' and p.get('observation_id')
                          and any(f.get('control') == control for f in (p.get('verification_binding') or {}).get('triggers', []))
                          and (p.get('verification_binding') or {}).get('calibration_scope') == calibration.get('scope')), None)
            if not proof:
                raise ValueError('workflow_calibration_requires_context_readback')
            old['_calibration_proof'] = {'receipt_id': receipt['receipt_id'],
                'control': control, 'source_ref': proof['source_ref'],
                'scope_hash': key(calibration['scope'])}
        if operation in {'calibration-review', 'calibration-change', 'calibration-reuse'}:
            if not old:
                raise ValueError('Unknown workflow')
            from mino_nexus.platform.quality_access import project_actor
            project_actor(db, old['project_id'])
        if operation in {'calibration-review', 'calibration-change'}:
            args = {**args, '_calibration_actor': owner}
        if operation == 'init':
            from mino_nexus.casework.quality_standards import bind
            frozen = old.get('standards') if old else None
            if frozen and args.get('standards'):
                requested = bind(db, args['project_id'], owner, args['standards'])
                if requested != frozen:
                    raise ValueError('workflow_standards_locked')
            args['_frozen_standards'] = frozen or bind(db, args['project_id'], owner, args.get('standards'))
            args['_source_order'] = list(canonical['case_sources'])
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        if operation == 'calibration-reuse':
            if not old:
                raise ValueError('Unknown workflow')
            from mino_nexus.assistant.workflow_calibration_reuse import reuse
            result = {'calibration': reuse(db, old, owner, args.get('reuse'), now)}
            state = old
        else:
            state, result = transition(old, operation, workflow_id, args, now)
        if operation == 'calibration-review':
            from mino_nexus.assistant.workflow_calibration_reuse import propagate_review
            propagate_review(db, state, owner, result['calibration'], now)
        if operation == 'calibration-change':
            from mino_nexus.assistant.workflow_calibration_reuse import propagate_change
            propagate_change(db, state, owner, result['change'])
        if live_projection:
            from mino_nexus.assistant.workflow_execution_view import project
            result['revision'] = row.revision
            return project(state, result, owner=owner, db=db, args=args)
        if operation == 'calibration':
            from mino_nexus.assistant.workflow_calibration_reuse import refresh_dependencies
            refresh_dependencies(db, state, owner, now)
        if operation in {'calibration', 'calibration-review', 'calibration-reuse'}:
            from mino_nexus.contract.workflow_calibration import project as project_calibrations
            ident = result['calibration']['calibration_id']
            result['calibration'] = next(c for c in project_calibrations(state, now) if c['calibration_id'] == ident)
        state.pop("_calibration_proof", None)
        if read_only and operation == 'get' and state != row.state:
            raise _NeedsReceiptSync()
        if not read_only:
            archive(state)
        if not read_only and (row is None or state != row.state):
            if len(json.dumps(state, ensure_ascii=False).encode()) > 64_000_000:
                raise ValueError("Workflow storage limit reached; pending scope remains open")
            if row:
                row.state, row.revision, row.updated_at = state, row.revision + 1, now
            else:
                row = AgentWorkflow(owner_user_id=owner, workflow_id=workflow_id, state=state, revision=1, updated_at=now)
                db.add(row)
        from mino_nexus.contract.workflow_paging import compact, page, sections
        result = {**result, 'revision': row.revision, 'updated_at': row.updated_at}
        report_id = args.get('report_id', '')
        if report_id:
            sealed = db.get(WorkflowReport, (owner, workflow_id, report_id))
            if sealed is None:
                legacy = next((r for r in state.get('reports', []) if r['report_id'] == report_id), {})
                if 'snapshot' not in legacy:
                    raise ValueError('workflow_report_missing')
                metadata = {k: deepcopy(v) for k, v in legacy.items() if k != 'snapshot'}
                snapshot = legacy['snapshot']
            else:
                metadata, snapshot = deepcopy(sealed.metadata_json), sealed.snapshot
            result = {**deepcopy(snapshot), 'reports': [], **metadata}
        else:
            result['reports'] = [{k: deepcopy(v) for k, v in report.items() if k != 'snapshot'}
                                 for report in state.get('reports', [])]
        if operation == 'get' and args.get('section') and not report_id:
            from mino_nexus.contract.agent_workflow import summary
            result = {**summary(state, now), 'revision': row.revision, 'updated_at': row.updated_at}
        if operation == 'get':
            result['verification_plans'] = deepcopy(state.get('verification_plans', {})) if not report_id else result.get('verification_plans', {})
            result['wakes'] = [] if report_id else [dict(wake_id=w.wake_id, dependency_id=w.dependency_id, status=w.status, due_at=w.due_at,
                updated_at=w.updated_at, task_id=w.task_id, error=w.error) for w in db.query(WorkflowWake).filter_by(owner_user_id=owner, workflow_id=workflow_id)]
        if operation == 'get' and args.get('section'):
            identity = {'workflow_id': workflow_id, 'report_id': report_id,
                        'revision': 0 if report_id else row.revision,
                        'content_hash': result.get('content_hash') if report_id else __import__('hashlib').sha256(json.dumps(sections(result).get(args['section'], result), sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
                        'owner': owner}
            return page(result, section=args['section'], cursor=args.get('cursor', ''),
                        limit=args.get('limit', 20), identity=identity)
        projected = compact(result)
        if report_id:
            return {**metadata, 'snapshot': projected}
        return projected


def list_workflows(owner_user_id: str, project_id: str, limit: int = 50, offset: int = 0) -> dict:
    from sqlalchemy import func
    from mino_nexus.contract.agent_workflow import coverage
    if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
        raise ValueError('workflow_list_page_invalid')
    with session_scope() as db:
        query = db.query(AgentWorkflow).filter(AgentWorkflow.owner_user_id == owner_user_id)
        if project_id:
            query = query.filter(AgentWorkflow.state["project_id"].as_string() == project_id)
        total = query.with_entities(func.count()).scalar()
        rows = query.order_by(AgentWorkflow.updated_at.desc(), AgentWorkflow.workflow_id).offset(offset).limit(limit).all()
        items = []
        for row in rows:
            progress = coverage(row.state)
            item = {'workflow_id':row.workflow_id, 'scope':row.state['scope'],
                'project_id':row.state.get('project_id', ''), 'source_status':'locked' if row.state.get('source_read_id') else 'drafting',
                'delivery_status':row.state.get('delivery_status', 'in_progress'),
                'coverage':{k:v for k,v in progress.items() if isinstance(v, (bool,int))},
                'revision':row.revision, 'updated_at':row.updated_at}
            if len(json.dumps(items + [item], ensure_ascii=False).encode()) > 120000:
                break
            items.append(item)
        return {'total':total, 'items':items, 'offset':offset, 'next_offset':offset+len(items),
                'complete':offset+len(items) >= total}
