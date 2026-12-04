"""Receive external snapshots/receipts; no upstream calls or credential storage."""
from copy import deepcopy
from types import SimpleNamespace
from sqlalchemy import text
from mino_nexus.core.database import session_scope
from mino_nexus.core.stable_digest import digest, now
from mino_nexus.models.native_delivery import NativeDelivery
from mino_nexus.models.agent_workflow import AgentWorkflow
from mino_nexus.platform.quality_access import project_actor
from mino_nexus.casework import case_sources


def _validate(args):
    if args['provider'] not in {'lark', 'meego', 'figma', 'custom'}:
        raise ValueError('native_provider_invalid')
    provenance = args.get('provenance', {})
    def scan(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if any(part in key.lower() for part in ('secret', 'password', 'authorization', 'access_token', 'api_key')):
                    raise ValueError('native_credentials_not_accepted')
                scan(item)
        elif isinstance(value, list):
            for item in value:
                scan(item)
    scan(provenance)
    if args.get('completeness') != 'complete':
        raise ValueError('native_source_incomplete')
    if args['content_hash'] != digest(args['table']):
        raise ValueError('native_source_hash_mismatch')
    config = {'columns': args['columns'], 'header_rows': args.get('header_rows', 1),
              'default_platform': args.get('platform', ''), 'app_id': args.get('app_id', ''),
              'native': {'provider': args['provider'], 'reference': args['source_ref'], 'revision': args['source_revision'],
                         'provenance': provenance}}
    case_sources.validate_configuration('upload', config)
    rows = case_sources.normalize_table(args['table'], config)
    ids = [r['number'] for r in rows]
    if ids != args['expected_units']:
        raise ValueError('native_source_manifest_order_mismatch')
    return config


def legacy_original(db, actor, project_id, request_id):
    if not request_id:
        return None
    from mino_nexus.models.workflow_sheet_writeback import WorkflowSheetWriteback
    from mino_nexus.models.case_source_snapshot import CaseSourceSnapshot
    from mino_nexus.contract.native_reconciliation import legacy_context
    original = db.get(WorkflowSheetWriteback, request_id)
    if not original or original.owner_user_id != actor or original.binding.get('project_id') != project_id:
        return None
    workflow = db.get(AgentWorkflow, (actor, original.workflow_id))
    if not workflow or workflow.state.get('project_id') != project_id:
        raise ValueError('native_write_workflow_scope_invalid')
    if original.status not in {'unknown', 'writing'}:
        raise ValueError('native_write_original_uncertain_receipt_required')
    snapshot = db.get(CaseSourceSnapshot, original.binding.get('source_read_id'))
    if not snapshot or snapshot.project_id != project_id:
        raise ValueError('native_legacy_write_source_snapshot_missing')
    return {**legacy_context(original.id, original.binding, snapshot.configuration),
            'workflow_id': original.workflow_id, 'status': original.status}


def get(project_id, request_id):
    with session_scope() as db:
        actor = project_actor(db, project_id)
        row = db.get(NativeDelivery, (actor, project_id, request_id))
        if row is None:
            original = legacy_original(db, actor, project_id, request_id)
            if original:
                return {'status': original['status'], 'receipt': original, 'request_id': request_id, 'retryable': False, 'legacy': True}
            raise ValueError('native_delivery_missing')
        resolutions = db.query(NativeDelivery).filter_by(owner_user_id=actor, project_id=project_id).filter(
            NativeDelivery.receipt['reconciles_request_id'].as_string() == request_id).all()
        return {'status': row.status, 'receipt': deepcopy(row.receipt), 'reconciliations': [deepcopy(r.receipt) for r in resolutions], 'request_id': request_id,
                'retryable': False, 'updated_at': row.updated_at}


def source(project_id, args):
    config = _validate(args)
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        actor = project_actor(db, project_id)
        key = (actor, project_id, args['request_id'])
        previous = db.get(NativeDelivery, key)
        if previous:
            if previous.request_hash != digest(args):
                raise ValueError('native_request_conflict')
            return {'status': previous.status, 'receipt': deepcopy(previous.receipt), 'retryable': False}
        row = NativeDelivery(owner_user_id=actor, project_id=project_id, request_id=args['request_id'], request_hash=digest(args),
                             status='receiving', receipt={}, updated_at=now())
        db.add(row)
        receipt = {}
        try:
            # Source, locked snapshot and delivery receipt commit together. A
            # failure rolls back only the import, retaining its failure receipt.
            with db.begin_nested():
                body = SimpleNamespace(kind='upload', configuration=config, requirement_id=args.get('requirement_id', ''),
                                       expected_generation=args.get('expected_generation', 0), confirm_rebind=args.get('confirm_rebind', False))
                saved = case_sources.save(project_id, body, args.get('source_id', ''), db=db)
                snapshot = case_sources.claim(project_id, saved['source_id'], saved['generation'], db=db)
                receipt = case_sources.finish(snapshot, {'complete': True, 'table': args['table']}, db=db)
                if receipt.get('complete') is not True:
                    raise ValueError(receipt.get('reason_code') or 'native_delivery_failed')
            status = 'received'
        except Exception as exc:
            status = 'failed'
            receipt = {'reason_code': str(exc) if isinstance(exc, ValueError) else 'native_delivery_internal_error', 'retryable': False}
        row.status, row.receipt, row.updated_at = status, receipt, now()
        return {'status': status, 'receipt': deepcopy(receipt), 'retryable': False}


def replay_write(project_id, args):
    with session_scope() as db:
        actor = project_actor(db, project_id)
        row = db.get(NativeDelivery, (actor, project_id, args['request_id']))
        if row:
            if row.request_hash != digest(args):
                raise ValueError('native_request_conflict')
            return deepcopy(row.receipt)
    return None


def write_receipt(project_id, args):
    if args['provider'] not in {'lark', 'meego', 'figma', 'custom'}:
        raise ValueError('native_provider_invalid')
    if args['status'] == 'unknown' and (not args.get('write_reference') or not args.get('expected_hash')):
        raise ValueError('native_write_original_identity_required')
    if args['status'] == 'verified' and (not args.get('expected_hash') or not args.get('actual_hash') or not args.get('write_reference') or not args.get('readback_reference') or args.get('expected_hash') != args.get('actual_hash')):
        raise ValueError('native_write_readback_required')
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        actor = project_actor(db, project_id)
        key = (actor, project_id, args['request_id'])
        row = db.get(NativeDelivery, key)
        if row:
            if row.request_hash != digest(args):
                raise ValueError('native_request_conflict')
            return deepcopy(row.receipt)
        original_id = args.get('reconciles_request_id')
        if original_id:
            original = db.get(NativeDelivery, (actor, project_id, original_id))
            legacy = legacy_original(db, actor, project_id, original_id) if original is None else None
            if not legacy and (not original or original.status not in {'unknown', 'failed'}):
                raise ValueError('native_write_original_uncertain_receipt_required')
            identity = legacy or original.receipt
            if any(identity.get(k, '') != args.get(k, '') for k in
                   ('provider', 'source_ref', 'operation', 'write_reference', 'expected_hash', 'workflow_id', 'case_id', 'receipt_set_hash', 'verdict')):
                raise ValueError('native_write_original_identity_conflict')
        receipt = {**deepcopy(args), 'verification': 'external_agent_reported_not_scout_verdict', 'retryable': False}
        if args.get('workflow_id'):
            workflow = db.get(AgentWorkflow, (actor, args['workflow_id']))
            if not workflow or workflow.state.get('project_id') != project_id or args['case_id'] not in workflow.state.get('expected_units', []):
                raise ValueError('native_write_workflow_scope_invalid')
            state = deepcopy(workflow.state)
            writes = state.setdefault('native_writes', {})
            if any(r['case_id'] == args['case_id'] and r['status'] == 'unknown' and
                   not any(v.get('reconciles_request_id') == request and v['status'] == 'verified' for v in writes.values())
                   and request != original_id for request, r in writes.items()):
                raise ValueError('native_write_original_reconciliation_required')
            writes[args['request_id']] = receipt
            workflow.state, workflow.revision, workflow.updated_at = state, workflow.revision + 1, now()

        db.add(NativeDelivery(owner_user_id=actor, project_id=project_id, request_id=args['request_id'],
                             request_hash=digest(args), status=args['status'], receipt=receipt, updated_at=now()))
        return receipt
