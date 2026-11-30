"""Durable per-action recovery inside the original running coordinator."""

from copy import deepcopy
from contextlib import contextmanager
from datetime import datetime, timedelta

from sqlalchemy import select

from .core import AppError, as_utc
from .models import Operation, Run, now


FATAL = {'DISK_FULL', 'CREDENTIAL_DECRYPTION_FAILED', 'WORKER_LOCK_LOST'}
TRANSIENT = {'RAGFLOW_TIMEOUT', 'RAGFLOW_RESPONSE_INVALID', 'RAGFLOW_HTTP_ERROR',
             'DOWNLOAD_TIMEOUT', 'DOWNLOAD_NETWORK_ERROR', 'DOWNLOAD_FAILED', 'DOWNLOAD_HTTP_ERROR',
             'REMOTE_QUERY_INCOMPLETE', 'ASSOCIATION_UNVERIFIED', 'MAPPING_PARTIAL',
             'METADATA_UNVERIFIED', 'METADATA_READBACK_MISMATCH', 'REMOTE_RESULT_MISSING',
             'AUTOMATIC_RECOVERY_EXHAUSTED', 'INTERRUPTED_WRITE', 'UPLOAD_RESULT_UNKNOWN', 'SOURCE_TIMEOUT'}


class RetryDeferred(Exception):
    pass


def managed(run):
    return ('stage_retry_limit' in run.config_snapshot or 'stage_retry_limit' in run.input_snapshot)


def retry_limit(run):
    value = run.input_snapshot.get('stage_retry_limit', run.config_snapshot.get('stage_retry_limit', 0))
    return value if type(value) is int and 0 <= value <= 5 else 0


def ledger(run, op):
    saved = (op.result or {}).get('stage_retry', {})
    cycle = run.notification_cycle or 1
    if saved.get('cycle') == cycle:
        return dict(saved)
    return {'cycle': cycle, 'limit': retry_limit(run), 'used': 0,
            'reads': 0, 'writes': 0, 'root_operation_id': op.id}


def record_read(db, op):
    run = db.get(Run, op.run_id)
    state = ledger(run, op)
    state['reads'] += 1
    op.result = {**op.result, 'stage_retry': state}
    db.commit()


@contextmanager
def tracked_reads(db, remote, op):
    if not hasattr(remote, 'before_read'):
        yield
        return
    previous = remote.before_read
    remote.before_read = lambda: record_read(db, op)
    try:
        yield
    finally:
        remote.before_read = previous


def pending_write(op):
    error = op.error or {}
    rejected_write = error.get('request_rejected') and error.get('request_method') not in {'GET', 'HEAD'}
    return bool(op.result.get('write_uncertain') or op.sent_at is not None
                and not rejected_write)


def recoverable(op):
    error = op.error or {}
    code, status = error.get('code', ''), error.get('http_status')
    if op.status == 'SUCCEEDED' or op.result.get('duplicate_of') or op.result.get('requires_metadata_overwrite'):
        return False
    if code in FATAL or status in {400, 401, 403, 404, 405, 409, 422}:
        return False
    if code.startswith(('INVALID_', 'UNSAFE_')) or code in {
            'TARGET_NOT_FOUND', 'FILE_NOT_FOUND', 'STALE_SOURCE_VERSION', 'MAPPING_CONFLICT',
            'DUPLICATE_TARGET_CONFLICT', 'DUPLICATE_SOURCE_KEY', 'SQL_NOT_READ_ONLY',
            'LOCAL_FILE_INCOMPLETE', 'PREVIOUS_WRITE_UNRESOLVED'}:
        return False
    return (pending_write(op) or op.result.get('old_metadata_unconfirmed')
            or error.get('retryable') is True or status == 429
            or isinstance(status, int) and status >= 500 or code in TRANSIENT)


def _operations(db, run, step, file_ids, scan):
    from .automation import retry_allows
    from .executor import current_ops
    result = []
    for op in current_ops(db, run):
        if op.step != step or op.result.get('duplicate_of'):
            continue
        if scan != bool(op.input_data.get('source_scan')):
            continue
        all_documents = run.kind == 'METADATA' or run.config_snapshot.get('source', {}).get('type') == 'metadata_sql'
        if op.file_id and op.file_id not in file_ids and not all_documents:
            continue
        if step == 'map' and op.document_ref_id is not None:
            continue
        if retry_allows(db, op):
            result.append(op)
    return result


def _due(db, run, op):
    state = ledger(run, op)
    if state.get('next_attempt_at'):
        return as_utc(datetime.fromisoformat(state['next_attempt_at']))
    delay = (op.error or {}).get('retry_after')
    if not delay:
        return None
    try:
        stamp = datetime.fromisoformat(op.result['failure_at'])
        due = as_utc(stamp) + timedelta(seconds=delay)
    except (KeyError, TypeError, ValueError, OverflowError):
        due = as_utc(datetime.max)
    state['next_attempt_at'] = due.isoformat()
    op.result = {**op.result, 'stage_retry': state}
    db.commit()
    return due


def claim_retry(db, run, op):
    from .executor import check_guard
    check_guard(db)
    op = db.scalar(select(Operation).where(Operation.id == op.id).with_for_update()
                   .execution_options(populate_existing=True))
    if op.result.get('superseded_by') or not recoverable(op):
        return None
    state = ledger(run, op)
    if state['used'] >= state['limit']:
        return None
    uncertain = pending_write(op)
    state.update(used=state['used'] + 1, next_attempt_at=None, phase='claimed')
    result = {key: deepcopy(value) for key, value in op.result.items()
              if key not in {'superseded_by', 'failure_at', 'safe_to_resume'}}
    result.update(stage_retry=state, write_uncertain=uncertain, requires_metadata_overwrite=False)
    if uncertain:
        result['write_error'] = result.get('write_error') or deepcopy(op.error)
    attempt = Operation(run_id=op.run_id, file_id=op.file_id, document_ref_id=op.document_ref_id,
                        dataset_id=op.dataset_id, document_id=op.document_id, step=op.step,
                        attempt=op.attempt + 1, input_data=deepcopy(op.input_data), result=result,
                        status='UNKNOWN' if uncertain else 'PENDING',
                        sent_at=op.sent_at if uncertain else None,
                        accepted_at=op.accepted_at if uncertain else None)
    db.add(attempt); db.flush()
    retarget_duplicates(db, op, attempt)
    op.result = {**op.result, 'superseded_by': attempt.id}
    db.commit()
    scope = db.info.get('retry_scope')
    if scope:
        scope['ids'].add(attempt.id)
    return attempt


def retarget_duplicates(db, previous, replacement):
    for duplicate in db.scalars(select(Operation).where(Operation.run_id == previous.run_id,
            Operation.result['duplicate_of'].as_string() == previous.id)):
        if not duplicate.result.get('superseded_by'):
            duplicate.result = {**duplicate.result, 'duplicate_of': replacement.id}


def readback_attempt(db, run, op, remote):
    from .executor import failed, reconcile_operation
    state = ledger(run, op)
    state['phase'] = 'reading'
    op.result = {**op.result, 'stage_retry': state}
    db.commit()
    try:
        if not hasattr(remote, 'before_read'):
            record_read(db, op)
        reconcile_operation(db, run, op, remote)
    except Exception as error:
        if getattr(error, 'code', None) in FATAL:
            raise
        failed(op, error, uncertain=True)
        op.result = {**op.result, 'last_readback_error': deepcopy(op.error)}
    if op.status != 'SUCCEEDED':
        cause = op.error or {}
        failed(op, AppError('WRITE_RESULT_UNCONFIRMED', '写入结果未确认，已保留防重复写保护'), uncertain=True)
        op.error = {**cause, **op.error}
        op.result = {**op.result, 'write_uncertain': True, 'requires_metadata_overwrite': False}
        op.status = 'FAILED'
    elif op.step == 'metadata':
        from .metadata import resolve_duplicates
        resolve_duplicates(db, run, op)
    op.result = {**op.result, 'stage_retry': {**ledger(run, op), 'phase': 'complete'}}
    db.commit()


def readback_attempts(db, run, ops, remote):
    if not ops:
        return
    from .concurrency import parallel_items
    def recover(child, owner, identifier, client):
        readback_attempt(child, owner, child.get(Operation, identifier), client)
    settings = db.info.get('notification_settings')
    if settings is not None and parallel_items(db, run, settings, [op.id for op in ops], recover) is not None:
        return
    for op in ops:
        readback_attempt(db, run, op, remote)


def prepare_manual_retry(db, run, remote, ops, scope, prepared, force_ids):
    from .metadata import revalidate_preview_operation
    identifiers, replacements = [], {}
    for op in ops:
        if op.id in prepared or op.status == 'SUCCEEDED' or op.id in force_ids:
            identifiers.append(op.id)
            prepared.add(op.id)
            continue
        duplicate = bool(op.result.get('duplicate_of'))
        uncertain = pending_write(op) and not duplicate
        state = ledger(run, op)
        state.update(used=0, reads=0, writes=0, next_attempt_at=None, phase='claimed')
        result = {key: deepcopy(value) for key, value in op.result.items()
                  if key not in {'superseded_by', 'failure_at', 'safe_to_resume'}}
        result.update(stage_retry=state, write_uncertain=uncertain,
                      requires_metadata_overwrite=False, old_metadata_unconfirmed=False)
        attempt = Operation(run_id=op.run_id, file_id=op.file_id, document_ref_id=op.document_ref_id,
                            dataset_id=op.dataset_id, document_id=op.document_id, step=op.step,
                            attempt=op.attempt + 1, input_data=deepcopy(op.input_data), result=result,
                            status='UNKNOWN' if uncertain else 'PENDING',
                            sent_at=op.sent_at if uncertain else None,
                            accepted_at=op.accepted_at if uncertain else None)
        db.add(attempt); db.flush()
        retarget_duplicates(db, op, attempt)
        op.result = {**op.result, 'superseded_by': attempt.id}
        identifiers.append(attempt.id)
        replacements[op.id] = attempt.id
        prepared.add(attempt.id)
        scope['ids'].discard(op.id)
        scope['ids'].add(attempt.id)
        run.input_snapshot = {**run.input_snapshot,
            'retry_operation_ids': identifiers + [item.id for item in ops if item.id not in replacements and item.id not in prepared],
            'retry_prepared_operation_ids': sorted(prepared)}
        db.commit()
        if not uncertain and not duplicate and attempt.input_data.get('preview') and not attempt.result.get('valid'):
            revalidate_preview_operation(db, run, attempt, remote)
            db.commit()
    for op in ops:
        duplicate = op.result.get('duplicate_of')
        if duplicate in replacements:
            active = db.get(Operation, replacements.get(op.id, op.id))
            active.result = {**active.result, 'duplicate_of': replacements[duplicate]}
    run.input_snapshot = {**run.input_snapshot, 'retry_operation_ids': identifiers,
                          'retry_prepared_operation_ids': sorted(prepared)}
    db.commit()


def _summary(db, run, key, step, ops, *, due=None):
    states = [ledger(run, op) for op in ops]
    for op, state in zip(ops, states):
        op.result = {**op.result, 'stage_retry': state}
    summary = {'cycle': run.notification_cycle or 1, 'stage': step,
               'round': max((s['used'] for s in states), default=0), 'limit': retry_limit(run),
               'recovered': sum(op.status == 'SUCCEEDED' and s['used'] > 0 for op, s in zip(ops, states)),
               'failed': sum(op.status == 'FAILED' and not pending_write(op) for op in ops),
               'confirming': sum(op.status != 'SUCCEEDED' and pending_write(op) for op in ops),
               'manual_review': sum(op.status != 'SUCCEEDED' and bool(op.result.get('requires_metadata_overwrite')) for op in ops),
               'exhausted': sum(op.status != 'SUCCEEDED' and s['used'] >= s['limit']
                                and bool(recoverable(op) or op.result.get('old_metadata_unconfirmed'))
                                for op, s in zip(ops, states)),
               'next_attempt_at': due.isoformat() if due else None}
    saved = {name: value for name, value in run.result.get('stage_retries', {}).items()
             if value.get('cycle') == summary['cycle']}
    saved[key] = summary
    totals = {name: sum(item[name] for item in saved.values())
              for name in ('recovered', 'exhausted', 'manual_review')}
    run.result = {**run.result, 'stage_retry': summary, 'stage_retries': saved, 'retry_summary': totals}
    db.commit()


def run_stage(db, run, step, files, action, remote, *, scan=False):
    """Keep original inputs across failures; only current failed actions spend a budget."""
    from .executor import check_guard
    cycle = run.notification_cycle or 1
    key = 'source_scan' if scan else step
    saved = run.result.get('stage_inputs', {}).get(key, {})
    file_ids = saved.get('file_ids', []) if saved.get('cycle') == cycle else [file.id for file in files]
    run.result = {**run.result, 'stage_inputs': {**run.result.get('stage_inputs', {}),
                  key: {'cycle': cycle, 'file_ids': file_ids}}}
    run.current_step = step
    _summary(db, run, key, step, _operations(db, run, step, file_ids, scan))
    continuing = [op for op in _operations(db, run, step, file_ids, scan) if op.status != 'SUCCEEDED'
                  and pending_write(op) and ledger(run, op).get('phase') in {'claimed', 'reading'}]
    readback_attempts(db, run, continuing, remote)
    action(files)
    while True:
        check_guard(db)
        ops = _operations(db, run, step, file_ids, scan)
        fatal = next((op for op in ops if (op.error or {}).get('code') in FATAL), None)
        if fatal:
            _summary(db, run, key, step, ops)
            raise AppError(fatal.error['code'], fatal.error['message'], 503)
        eligible, delayed = [], []
        for op in ops:
            state = ledger(run, op)
            if not recoverable(op) or state['used'] >= state['limit']:
                continue
            due = _due(db, run, op)
            if due and due > now():
                delayed.append(due)
            else:
                eligible.append(op)
        if not eligible:
            if delayed:
                _summary(db, run, key, step, ops, due=min(delayed))
                raise RetryDeferred()
            break
        attempts = [attempt for op in eligible if (attempt := claim_retry(db, run, op)) is not None]
        _summary(db, run, key, step, _operations(db, run, step, file_ids, scan))
        reads = [attempt for attempt in attempts if pending_write(attempt)]
        readback_attempts(db, run, reads, remote)
        recovered_write = any(attempt.status == 'SUCCEEDED' for attempt in reads)
        write_targets = []
        for attempt in attempts:
            if attempt not in reads:
                if attempt.input_data.get('preview') and not attempt.result.get('valid'):
                    from .metadata import revalidate_preview_operation
                    if not revalidate_preview_operation(db, run, attempt, remote):
                        db.commit()
                        continue
                write_targets.append(attempt)
        if recovered_write:
            action(files)
        elif write_targets:
            if scan or any(op.input_data.get('action') == 'create_folder' for op in write_targets):
                action(files)
            else:
                targets = {op.file_id for op in write_targets}
                action([file for file in files if file.id in targets] if file_ids else files)
    ops = _operations(db, run, step, file_ids, scan)
    for op in ops:
        if op.status == 'SUCCEEDED':
            continue
        if op.result.get('requires_metadata_overwrite') and not pending_write(op):
            op.status = 'UNKNOWN'
        elif op.result.get('old_metadata_unconfirmed') and not pending_write(op) and recoverable(op):
            op.status = 'UNKNOWN'
            op.result = {**op.result, 'requires_metadata_overwrite': True}
            op.error = {'code': 'OLD_METADATA_UNCONFIRMED', 'message': '旧值未能确认，需决定是否覆盖'}
        elif pending_write(op):
            op.status = 'FAILED'
            op.result = {**op.result, 'write_uncertain': True, 'requires_metadata_overwrite': False}
            cause = op.result.get('last_readback_error') or {}
            detail = f'；{cause["code"]}: {cause["message"]}' if cause and cause.get('code') != 'WRITE_RESULT_UNCONFIRMED' else ''
            op.error = {**(op.error or {}), 'code': 'WRITE_RESULT_UNCONFIRMED',
                        'message': '写入结果未确认，已保留防重复写保护' + detail}
    _summary(db, run, key, step, ops)
