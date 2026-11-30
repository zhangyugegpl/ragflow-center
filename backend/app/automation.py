"""Same-run recovery and retry scope for workflows created in automatic mode."""

from contextlib import contextmanager

from sqlalchemy import select

from .core import AppError
from .models import File, Operation, Run


def automatic(run):
    return run.config_snapshot.get('execution_mode') == 'automatic'


@contextmanager
def write_intent(db, remote, ops):
    from .executor import send_intent
    if hasattr(remote, 'before_write'):
        previous = remote.before_write
        remote.before_write = lambda: send_intent(db, ops)
        try:
            yield
        finally:
            remote.before_write = previous
    else:
        send_intent(db, ops)
        yield


def retry_allows(db, op):
    scope = db.info.get('retry_scope')
    if not scope or op.status == 'SUCCEEDED' or op.id in scope['ids'] or scope['all_files']:
        return True
    start = scope['files'].get(op.file_id)
    steps = scope['steps']
    if start is None or op.step not in steps or steps.index(op.step) <= start:
        return False
    documents = scope['documents'].get(op.file_id)
    return not documents or op.document_ref_id in documents


def recover_writes(db, run, remote, ops=None, ignore_scope=False):
    """Read at most three times; a missing receipt never authorizes another write."""
    from .executor import current_ops, error_value, failed, reconcile_operation
    from .stage_retry import managed
    if managed(run):
        return
    recovered = db.info.setdefault('recovered_write_ids', set())
    for op in list(ops if ops is not None else current_ops(db, run)):
        if op.result.get('duplicate_of') or op.result.get('requires_metadata_overwrite'):
            continue
        if op.status == 'SUCCEEDED' or op.id in recovered or not ignore_scope and not retry_allows(db, op):
            continue
        if op.status != 'UNKNOWN' and not op.result.get('write_uncertain'):
            continue
        recovered.add(op.id)
        original = op.result.get('write_error') or op.error
        last_error = None
        for attempt in range(3):
            try:
                reconcile_operation(db, run, op, remote)
                if op.status == 'SUCCEEDED' or op.step == 'parse' and op.status == 'RUNNING':
                    op.result = {**op.result, 'write_uncertain': False, 'automatic_readback': True}
                    if op.step == 'metadata':
                        from .metadata import resolve_duplicates
                        resolve_duplicates(db, run, op)
                    break
            except Exception as error:
                if getattr(error, 'code', None) == 'WORKER_LOCK_LOST':
                    raise
                last_error = error_value(error)
            op.result = {**op.result, 'automatic_readback_attempts': attempt + 1}
            db.commit()
        else:
            cause = last_error or original or {'code': 'REMOTE_RESULT_MISSING', 'message': '远端结果缺失或不完整'}
            failed(op, AppError('AUTOMATIC_RECOVERY_EXHAUSTED',
                f'自动回读三次仍无法确认远端结果，已保留成功关联且未重复写入；{cause["code"]}: {cause["message"]}'))
            op.result = {**op.result, 'write_uncertain': op.sent_at is not None,
                         'write_error': original, 'last_readback_error': last_error}
            if op.step == 'metadata':
                op.result = {**op.result, 'requires_metadata_overwrite': False}
        db.commit()


def settle_previous_writes(db, run, remote, step, file=None, document=None):
    """A terminal run does not release its unconfirmed remote write reservation."""
    from .stage_retry import managed
    if not automatic(run) and not managed(run):
        return
    query = select(Operation).join(Run, Run.id == Operation.run_id).where(
        Run.instance_id == run.instance_id, Operation.run_id != run.id,
        Operation.step == step, Operation.sent_at.is_not(None),
        Operation.status.in_(['RUNNING', 'UNKNOWN', 'FAILED']))
    if document is not None:
        query = query.where(Operation.document_ref_id == document.id)
    elif step == 'map' and file.remote_file_id:
        aliases = select(File.id).where(File.instance_id == run.instance_id,
                                       File.remote_file_id == file.remote_file_id)
        query = query.where(Operation.file_id.in_(aliases))
    else:
        query = query.where(Operation.file_id == file.id)
    for previous in list(db.scalars(query.order_by(Operation.created_at))):
        if previous.result.get('duplicate_of') or previous.result.get('superseded_by'):
            continue
        if previous.status == 'FAILED' and not previous.result.get('write_uncertain'):
            continue
        owner = db.get(Run, previous.run_id)
        previous.status = 'UNKNOWN'
        recover_writes(db, owner, remote, [previous], ignore_scope=True)
        if previous.status != 'SUCCEEDED':
            cause = previous.error or {'code': 'REMOTE_RESULT_MISSING', 'message': '远端结果仍未确认'}
            raise AppError('PREVIOUS_WRITE_UNRESOLVED',
                f'此前运行 {owner.id} 的 {step} 写入仍未确认，本次未重复写入；{cause["code"]}: {cause["message"]}')


def remote_folder_name(run, name):
    from .stage_retry import managed
    if not automatic(run) and not managed(run):
        return name
    suffix = '__run_' + run.id
    return name.encode('utf-8')[:255 - len(suffix.encode('utf-8'))].decode('utf-8', errors='ignore') + suffix


def prepare_retry(db, run, remote):
    from .executor import current_ops
    identifiers = set(run.input_snapshot.get('retry_operation_ids', []))
    if not identifiers:
        return
    ops = [op for op in current_ops(db, run) if op.id in identifiers]
    if {op.id for op in ops} != identifiers:
        raise AppError('OPERATION_NOT_FOUND', '重试操作不属于本轮当前操作', 404)
    steps = run.config_snapshot.get('steps', ['metadata'])
    scope = {'ids': identifiers, 'files': {}, 'documents': {}, 'steps': steps,
             'source_scan': any(op.input_data.get('source_scan') for op in ops)}
    scope['all_files'] = scope['source_scan'] or any(op.input_data.get('action') == 'create_folder' for op in ops)
    for op in ops:
        if op.file_id and op.step in steps:
            scope['files'][op.file_id] = min(scope['files'].get(op.file_id, len(steps)), steps.index(op.step))
            if op.document_ref_id:
                scope['documents'].setdefault(op.file_id, set()).add(op.document_ref_id)
    db.info['retry_scope'] = scope
    prepared = set(run.input_snapshot.get('retry_prepared_operation_ids', []))
    force_ids = set(run.input_snapshot.get('force_metadata_operation_ids', []))
    from .stage_retry import managed, prepare_manual_retry
    if managed(run):
        prepare_manual_retry(db, run, remote, ops, scope, prepared, force_ids)
        return
    for op in ops:
        if op.id in prepared or op.status == 'SUCCEEDED':
            continue
        if (op.id in force_ids and op.step == 'metadata' and op.status == 'PENDING' and op.sent_at is None
                and op.input_data.get('force_metadata_overwrite') is True and op.result.get('force_authorized') is True):
            op.status, op.error = 'PENDING', None
            op.result = {**op.result, 'requires_metadata_overwrite': False}
        elif op.result.get('duplicate_of'):
            op.status, op.error = 'PENDING', None
            op.attempt += 1
            op.result = {**op.result, 'write_uncertain': False}
        elif op.sent_at is not None or op.result.get('write_uncertain'):
            op.status = 'UNKNOWN'
            # An explicit retry may recheck an earlier write, without authorizing another PUT.
            op.result = {**op.result, 'requires_metadata_overwrite': False}
            recover_writes(db, run, remote, [op])
        elif op.status in {'FAILED', 'PENDING', 'UNKNOWN'}:
            op.attempt += 1
            op.result = {**op.result, 'requires_metadata_overwrite': False}
            valid = True
            if op.step == 'metadata' and op.input_data.get('preview') and not op.result.get('valid'):
                from .metadata import revalidate_preview_operation
                valid = revalidate_preview_operation(db, run, op, remote)
            if valid:
                op.status, op.error = 'PENDING', None
        prepared.add(op.id)
        run.input_snapshot = {**run.input_snapshot, 'retry_prepared_operation_ids': sorted(prepared)}
        db.commit()


def completed_files(db, run, step, files):
    """Include recovered receipts and partial mappings so their documents can continue."""
    from .models import Document
    identifiers = {file.id for file in files}
    for op in db.scalars(select(Operation).where(Operation.run_id == run.id, Operation.step == step)):
        if not op.file_id or op.result.get('superseded_by') or not retry_allows(db, op):
            continue
        partial_mapping = step == 'map' and db.scalar(select(Document.id).where(Document.file_id == op.file_id).limit(1))
        if op.status == 'SUCCEEDED' or partial_mapping:
            identifiers.add(op.file_id)
    return list(db.scalars(select(File).where(File.id.in_(identifiers)))) if identifiers else []
