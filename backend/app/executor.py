"""Durable execution of the five workflow steps and remote operation observations."""

import hashlib
import json
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

from sqlalchemy import select

from .automation import automatic, completed_files, prepare_retry, recover_writes, remote_folder_name, retry_allows, settle_previous_writes, write_intent
from .core import (ACTIVE_RUNS, CURRENT_BUSINESS_OPERATIONS, AppError, as_utc,
                   connection_data, redact, workflow_file)
from .db import advisory_lock
from .concurrency import parallel_items, resource_locks
from .integrations.downloads import download_file, safe_relative_path, stable_upload_name
from .integrations.ragflow import Ragflow, _id as remote_id
from .models import Connection, Document, File, Operation, Run, Workflow, now


def error_value(error):
    value = {'code': getattr(error, 'code', 'OPERATION_FAILED'), 'message': redact(str(error))}
    for name in ('http_status', 'retry_after', 'request_method', 'retryable'):
        if getattr(error, name, None) is not None:
            value[name] = getattr(error, name)
    if getattr(error, 'request_rejected', False):
        value['request_rejected'] = True
    if isinstance(error, (ConnectionError, TimeoutError)):
        value['retryable'] = True
    return value


def check_guard(db):
    from .run_control import check
    guard = db.info.get('action_guard')
    if guard is not None and not guard():
        raise AppError('WORKER_LOCK_LOST', '执行器锁连接已断开，停止新增动作', 503)
    check(db)


def operation(db, run, step, file=None, document=None, input_data=None):
    query = select(Operation).where(Operation.run_id == run.id, Operation.step == step,
        Operation.file_id == (file.id if file else None),
        Operation.document_ref_id == (document.id if document else None)).order_by(Operation.attempt.desc(), Operation.created_at.desc())
    if input_data and input_data.get('source_scan'):
        query = query.where(Operation.input_data['source_scan'].as_boolean().is_(True))
    previous = next((op for op in db.scalars(query) if not op.result.get('superseded_by')), None)
    if previous is not None:
        return previous
    if step == 'download' and file is not None:
        from .core import download_identity
        input_data = {**(input_data or {}), '_source_identity': download_identity(run, file)}
    op = Operation(run_id=run.id, step=step, file_id=file.id if file else None,
        document_ref_id=document.id if document else None,
        dataset_id=document.dataset_id if document else None,
        document_id=document.document_id if document else None, input_data=input_data or {})
    db.add(op)
    db.flush()
    return op


def succeeded(op, result=None):
    op.status, op.confirmed_at, op.error = 'SUCCEEDED', now(), None
    op.result = {**(op.result or {}), **(result or {})}
    if op.step in {'upload', 'map', 'metadata'}:
        op.result = {**op.result, 'write_uncertain': False}
    if op.step == 'metadata':
        op.result = {**op.result, 'requires_metadata_overwrite': False, 'write_uncertain': False}


def failed(op, error, uncertain=False):
    rejected_write = (getattr(error, 'request_rejected', False)
                      and getattr(error, 'request_method', None) not in {'GET', 'HEAD'})
    uncertain = uncertain and not rejected_write
    op.status = 'UNKNOWN' if uncertain else 'FAILED'
    op.error = error_value(error)
    op.result = {**op.result, 'failure_at': now().isoformat()}
    if op.sent_at is not None:
        op.result = {**op.result, 'write_uncertain': bool(uncertain)}


def send_intent(db, ops):
    from .stage_retry import ledger
    check_guard(db)
    for op in ops:
        op.status, op.sent_at, op.error = 'RUNNING', now(), None
        state = ledger(db.get(Run, op.run_id), op)
        state['writes'] += 1
        op.result = {**op.result, 'stage_retry': state}
    db.commit()
    check_guard(db)


def local_document(db, instance, dataset, remote_id, file=None):
    document = db.scalar(select(Document).where(Document.instance_id == instance,
        Document.dataset_id == dataset, Document.document_id == remote_id).execution_options(populate_existing=True))
    if document is None:
        document = Document(instance_id=instance, dataset_id=dataset, document_id=remote_id,
                            file_id=file.id if file else None, ready_to_parse=False)
        db.add(document)
        db.flush()
    elif file is not None:
        if document.file_id and document.file_id != file.id:
            raise AppError('MAPPING_CONFLICT', '远端文档已绑定另一来源文件，拒绝覆盖关联')
        if document.file_id is None:
            document.ready_to_parse = False
        document.file_id = file.id
    return document


def client_for(db, instance_id, settings):
    connection = db.get(Connection, instance_id)
    if connection is None or connection.type != 'ragflow':
        raise AppError('INSTANCE_NOT_FOUND', '目标 RAGFlow 实例不存在', 404)
    data = connection_data(connection, settings)
    return Ragflow(data['config'], data['secrets'], settings)


def current_ops(db, run):
    from .core import CURRENT_BUSINESS_OPERATIONS
    return [op for op in db.scalars(select(Operation).where(Operation.run_id == run.id,
        CURRENT_BUSINESS_OPERATIONS))]


def finish_run(db, run):
    from .stage_retry import managed, pending_write, recoverable
    with db.no_autoflush:
        if run.workflow_id:
            db.execute(select(Workflow.id).where(Workflow.id == run.workflow_id).with_for_update())
        db.execute(select(Run.id).where(Run.id == run.id).with_for_update())
        check_guard(db)
    ops = current_ops(db, run)
    for op in ops:
        if op.step == 'metadata' and op.status != 'SUCCEEDED':
            if op.result.get('requires_metadata_overwrite') and not pending_write(op):
                op.status = 'UNKNOWN'
            elif op.result.get('old_metadata_unconfirmed') and not pending_write(op) and recoverable(op):
                op.status = 'UNKNOWN'
                op.result = {**op.result, 'requires_metadata_overwrite': True}
                op.error = {'code': 'OLD_METADATA_UNCONFIRMED', 'message': '旧值未能确认，需决定是否覆盖'}
            elif pending_write(op) and not op.result.get('requires_metadata_overwrite'):
                op.status = 'FAILED'
                op.result = {**op.result, 'write_uncertain': True, 'requires_metadata_overwrite': False}
                cause = op.result.get('last_readback_error') or {}
                detail = f'；{cause["code"]}: {cause["message"]}' if cause and cause.get('code') != 'WRITE_RESULT_UNCONFIRMED' else ''
                op.error = {**(op.error or {}), 'code': 'WRITE_RESULT_UNCONFIRMED',
                            'message': '写入结果未确认，已保留防重复写保护' + detail}
    statuses = {op.status for op in ops}
    if any(op.status != 'SUCCEEDED' and op.result.get('requires_metadata_overwrite') for op in ops) or (
            'UNKNOWN' in statuses and not automatic(run) and not managed(run)):
        run.status = 'NEEDS_REVIEW'
    elif statuses & {'FAILED', 'UNKNOWN'}:
        run.status = 'PARTIAL_FAILED' if 'SUCCEEDED' in statuses else 'FAILED'
    elif 'PENDING' in statuses:
        run.status = 'PARTIAL_FAILED' if 'SUCCEEDED' in statuses else 'FAILED'
    else:
        run.status = 'SUCCEEDED'
    source = run.config_snapshot.get('source', {})
    window = run.input_snapshot.get('incremental_window')
    if (run.kind == 'WORKFLOW' and run.status == 'SUCCEEDED' and source.get('time_parameter')
            and window and run.result.get('source_scan_complete') and not run.input_snapshot.get('start_at_override')):
        from .integrations.sources import parse_source_time
        workflow = db.scalar(select(Workflow).where(Workflow.id == run.workflow_id)
                             .with_for_update().execution_options(populate_existing=True))
        if workflow is not None:
            previous = (workflow.cursor or {}).get('last_run_at')
            completed = parse_source_time(window['end_at'])
            # An older recovered run must never rewind a newer successful run's watermark.
            if previous is None or completed > parse_source_time(previous):
                workflow.cursor = {'last_run_at': completed.isoformat()}
    elif (run.kind == 'WORKFLOW' and run.status == 'SUCCEEDED' and managed(run)
          and source.get('type') == 'sql' and source.get('mapping', {}).get('updated_at')
          and not source.get('time_parameter') and run.result.get('source_scan_complete')
          and 'source_start_cursor' in run.result and run.result.get('source_page_cursor')
          and not run.input_snapshot.get('start_at_override')):
        workflow = db.scalar(select(Workflow).where(Workflow.id == run.workflow_id)
                             .with_for_update().execution_options(populate_existing=True))
        if workflow is not None and workflow.cursor == run.result['source_start_cursor']:
            from copy import deepcopy
            workflow.cursor = deepcopy(run.result['source_page_cursor'])
    run.finished_at = now()
    if run.input_snapshot.get('retry_operation_ids'):
        run.input_snapshot = {key: value for key, value in run.input_snapshot.items()
                              if key not in {'retry_operation_ids', 'retry_prepared_operation_ids', 'force_metadata_operation_ids'}}
    if (automatic(run) or managed(run)) and run.status in {'FAILED', 'PARTIAL_FAILED'} and run.error is None:
        run.error = next((op.error for op in ops if op.error), None)
    from .parsing import wake_finished_run
    wake_finished_run(db, run)
    db.commit()


def data_path(settings, relative):
    safe_relative_path(relative)
    base = settings.data_dir.resolve()
    destination = (base / relative).resolve()
    if not destination.is_relative_to(base):
        raise AppError('INVALID_PATH', '文件路径越过持久化数据目录')
    return destination


def _json_source(value):
    from .integrations.sources import serialize_source_value
    return serialize_source_value(value)


def _version(value):
    if isinstance(value, (datetime,)):
        return value.isoformat()
    return str(value)


def source_files(db, run, settings):
    """Commit each page's items, initial operations, and cursor as a single transaction."""
    from .integrations.sources import iter_source_rows
    from .stage_retry import managed
    config = run.config_snapshot
    scope = db.info.get('retry_scope')
    if run.result.get('source_scan_complete') or scope and not scope['source_scan']:
        return list(db.scalars(select(File).where(File.id.in_(select(Operation.file_id)
            .where(Operation.run_id == run.id, Operation.step == 'download')))))
    source, workflow = config['source'], db.get(Workflow, run.workflow_id)
    if workflow is None:
        raise AppError('WORKFLOW_NOT_FOUND', '增量来源必须属于已保存工作流')
    connection = db.get(Connection, source['connection_id'])
    if connection is None:
        raise AppError('SOURCE_NOT_FOUND', '源数据库连接不存在', 404)
    override = run.input_snapshot.get('start_at_override')
    data = {**connection_data(connection, settings), '_settings': settings}
    window = run.input_snapshot.get('incremental_window')
    scan_op = None
    scan_options = {'cursor': workflow.cursor, 'start_at_override': override}
    managed_stamp = bool(managed(run) and source.get('mapping', {}).get('updated_at') and not source.get('time_parameter'))
    local_paging = bool(managed_stamp or source.get('time_parameter') or not source.get('mapping', {}).get('updated_at'))
    if managed_stamp:
        if 'source_start_cursor' not in run.result:
            from copy import deepcopy
            run.result = {**run.result, 'source_start_cursor': deepcopy(workflow.cursor)}
        scan_options = {**scan_options,
                        'cursor': run.result.get('source_page_cursor', run.result['source_start_cursor']),
                        'upper_bound': run.result.get('source_upper_bound')}
    if source.get('time_parameter'):
        from .integrations.sources import parse_source_time, validate_time_parameter
        validate_time_parameter(source, connection.type)
        if window is None:
            name = source['time_parameter']
            previous = (workflow.cursor or {}).get('last_run_at')
            lower = parse_source_time(override or previous or source['parameters'][name],
                                      source.get('timezone', 'Asia/Shanghai'))
            upper = as_utc(run.started_at or now())
            if lower > upper:
                raise AppError('INVALID_SOURCE_WINDOW', '增量起点不能晚于本轮开始时间')
            window = {'start_at': lower.isoformat(), 'end_at': upper.isoformat(), 'parameter': name}
            if not source.get('mapping', {}).get('updated_at'):
                window['upper_bound_applied'] = False
            run.input_snapshot = {**run.input_snapshot, 'incremental_window': window}
        scan_options = {'cursor': run.result.get('source_page_cursor'), 'window': window}
    if not source.get('mapping', {}).get('updated_at'):
        scan_options = {**scan_options, 'cursor': run.result.get('source_page_cursor'),
                        'upper_bound': run.result.get('source_upper_bound')}
    if local_paging:
        scan_op = operation(db, run, 'download', input_data={'source_scan': True})
        from .stage_retry import managed
        if managed(run) and scan_op.status not in {'PENDING', 'RUNNING'}:
            return list(db.scalars(select(File).where(File.id.in_(select(Operation.file_id)
                .where(Operation.run_id == run.id, Operation.step == 'download')))))
        scan_op.status, scan_op.error = 'RUNNING', None
        workflow.identity_locked = True
        db.commit()
    try:
        for rows, cursor, upper_bound in iter_source_rows(data, source, **scan_options):
            _save_source_page(db, run, workflow, rows, cursor, upper_bound)
        run.result = {**run.result, 'source_scan_complete': True}
        if scan_op is not None:
            succeeded(scan_op)
        db.commit()
    except Exception as error:
        db.rollback()
        if scan_op is not None:
            failed(scan_op, error)
            db.commit()
        raise
    return list(db.scalars(select(File).where(File.id.in_(select(Operation.file_id)
        .where(Operation.run_id == run.id, Operation.step == 'download')))))


def _save_source_page(db, run, workflow, rows, cursor, upper_bound):
    from .integrations.sources import metadata_values
    from .metadata import register_file_metadata, version_is_older
    from .metadata_isolation import assert_file_available
    source = run.config_snapshot['source']
    mapping = source['mapping']
    check_guard(db)
    try:
        has_metadata = 'metadata' in run.config_snapshot.get('steps', [])
        def row_key(row):
            return (str(row[mapping['business_key']]) if mapping.get('business_key') else
                    'url:' + hashlib.sha256(str(row[mapping['file_url']]).encode()).hexdigest())
        page_files = list(db.scalars(select(File).where(
            File.workflow_id == workflow.id, File.business_key.in_([row_key(row) for row in rows]))))
        documents = list(db.scalars(select(Document).join(File, Document.file_id == File.id)
                                   .where(File.id.in_([item.id for item in page_files]))))
        keys = [f'document:{run.instance_id}:{item.dataset_id}:{item.document_id}' for item in documents]
        keys.extend('file:' + item.id for item in page_files)
        db.commit()
        with resource_locks(db, keys):
            for document in documents:
                db.refresh(document)
            for row in rows:
                business_key = row_key(row)
                version = _version(row[mapping['updated_at']]) if mapping.get('updated_at') else as_utc(run.started_at).isoformat()
                file = db.scalar(select(File).where(File.workflow_id == workflow.id, File.business_key == business_key))
                if file is None:
                    file = File(instance_id=run.instance_id, workflow_id=workflow.id, business_key=business_key,
                                original_name=str(row[mapping['file_name']]), upload_name='pending')
                    db.add(file)
                    db.flush()
                    file.upload_name = stable_upload_name(file.original_name, file.id)
                else:
                    assert_file_available(db, run.instance_id, file)
                # A manual backfill must never replace a newer saved source or an uploaded body.
                if not version_is_older(version, file.source_version):
                    file.source_version = version
                    file.source_url = str(row[mapping['file_url']])
                    file.source_values = _json_source(row)
                    file.metadata_values = metadata_values(row, mapping.get('metadata', {}), source.get('timezone', 'Asia/Shanghai'))
                operation(db, run, 'download', file=file, input_data={'source_version': file.source_version})
                if has_metadata:
                    register_file_metadata(db, run, file, from_source_page=True,
                                           documents=[item for item in documents if item.file_id == file.id])
                workflow.identity_locked = True
            from .stage_retry import managed
            if managed(run) or source.get('time_parameter') or not mapping.get('updated_at'):
                run.result = {**run.result, 'source_page_cursor': cursor}
            elif not run.input_snapshot.get('start_at_override'):
                workflow.cursor = cursor
            run.result = {**run.result, 'source_upper_bound': upper_bound}
            db.commit()
    except Exception:
        db.rollback()
        raise


def input_files(db, run, remote):
    source = run.config_snapshot.get('source', {})
    if run.kind == 'IMPORT':
        files = list(db.scalars(select(File).where(File.import_run_id == run.id)))
    elif source.get('type') == 'ragflow_files':
        folder = source['folder_id']
        selected = set(run.input_snapshot.get('remote_file_ids', source.get('remote_file_ids', [])))
        files = []
        found = set()
        for item in remote.iter_files(folder):
            if source.get('selection') == 'selected' and item['id'] not in selected:
                continue
            found.add(item['id'])
            if source.get('selection') == 'unmapped_in_folder' and (not item['association_verified'] or item['associations']):
                continue
            file = db.scalar(select(File).where(File.instance_id == run.instance_id, File.remote_file_id == item['id']))
            if file is None:
                file = File(instance_id=run.instance_id, original_name=item['name'], upload_name=item['name'],
                            remote_file_id=item['id'], folder_id=folder, size_bytes=item.get('size_bytes') or 0)
                db.add(file)
                db.flush()
            files.append(file)
        if source.get('selection') == 'selected' and found != selected:
            raise AppError('FILE_NOT_FOUND', '所选文件不属于该实例文件夹', 404)
    else:
        ids = run.input_snapshot.get('file_ids', source.get('file_ids', []))
        files = []
        for identifier in ids:
            file = db.get(File, identifier)
            if file is not None and source.get('type') == 'local_files' and 'upload' in run.config_snapshot.get('steps', []):
                file = workflow_file(db, file, run.workflow_id, run.instance_id)
            if file is None or file.instance_id != run.instance_id:
                raise AppError('FILE_SCOPE_MISMATCH', '文件不属于该实例处理范围', 422)
            files.append(file)
        if source.get('type') == 'local_files':
            run.input_snapshot = {**run.input_snapshot, 'file_ids': [file.id for file in files]}
    db.commit()
    return files


def download_step(db, run, files, settings):
    from .local_storage import download_relative, ensure_download_folder
    ensure_download_folder(db, run, settings)
    db.commit()
    good = []
    for file in files:
        db.commit()
        with resource_locks(db, ['file:' + file.id]):
            db.refresh(file)
            op = operation(db, run, 'download', file=file)
            if op.status == 'SUCCEEDED':
                good.append(file)
                continue
            if op.status != 'PENDING' or not retry_allows(db, op):
                continue
            try:
                check_guard(db)
                if file.remote_file_id or file.receive_status == 'RECEIVED' and file.local_path and data_path(settings, file.local_path).is_file():
                    succeeded(op, {'skipped': True, 'reason': 'BODY_ALREADY_SAVED'})
                else:
                    relative = download_relative(db, run, file, settings)
                    file.local_path = relative
                    op.status = 'RUNNING'
                    db.commit()
                    target = data_path(settings, relative)
                    if target.is_file():
                        # Atomic rename is evidence of a complete body after a crash before DB commit.
                        digest = hashlib.sha256()
                        with target.open('rb') as stream:
                            for chunk in iter(lambda: stream.read(64 * 1024), b''):
                                digest.update(chunk)
                        result = {'size_bytes': target.stat().st_size, 'checksum': digest.hexdigest()}
                    else:
                        from .stage_retry import record_read
                        record_read(db, op)
                        result = download_file(file.source_url, target, settings)
                    file.size_bytes, file.checksum = result['size_bytes'], result['checksum']
                    file.receive_status, file.received_bytes = 'RECEIVED', file.size_bytes
                    succeeded(op, result)
                good.append(file)
            except Exception as error:
                failed(op, error)
                if getattr(error, 'code', None) in {'DISK_FULL', 'WORKER_LOCK_LOST'}:
                    db.commit()
                    break
            db.commit()
    return good


def ensure_folder(db, run, remote):
    from .stage_retry import managed
    if run.folder_id:
        return run.folder_id
    folder = run.config_snapshot['folder']
    if folder['mode'] == 'existing':
        run.folder_id = folder['folder_id']
        db.commit()
        return run.folder_id
    actual_name = remote_folder_name(run, folder['name'])
    op = operation(db, run, 'upload', input_data={'action': 'create_folder', 'name': actual_name,
        **({'folder_run_id': run.id} if automatic(run) or managed(run) else {})})
    if op.status == 'SUCCEEDED':
        run.folder_id = op.result['folder_id']
        return run.folder_id
    if op.status != 'PENDING':
        return None
    try:
        with write_intent(db, remote, [op]):
            result = remote.create_folder(op.input_data['name'])
        if not isinstance(result, dict) or not result.get('id'):
            raise AppError('REMOTE_RESPONSE_INVALID', '创建文件夹结果无法确认', 502)
        run.folder_id = result['id']
        succeeded(op, {'folder_id': run.folder_id})
    except Exception as error:
        failed(op, error, uncertain=op.sent_at is not None)
    db.commit()
    if automatic(run) and op.status == 'UNKNOWN':
        recover_writes(db, run, remote, [op])
    return run.folder_id


def upload_step(db, run, files, remote, settings):
    folder = ensure_folder(db, run, remote)
    if not folder:
        return []
    good, pending = [], []
    unique = run.config_snapshot['folder'].get('filename_unique', False)
    for file in files:
        name = stable_upload_name(file.original_name, file.id, unique=unique)
        op = operation(db, run, 'upload', file=file, input_data={'folder_id': folder, 'upload_name': name,
            'filename_unique': unique, 'size_bytes': file.size_bytes})
        if op.status == 'SUCCEEDED' or file.remote_file_id:
            if op.status == 'PENDING':
                succeeded(op, {'skipped': True, 'reason': 'ALREADY_UPLOADED', 'file_id': file.remote_file_id})
            if op.status == 'SUCCEEDED':
                good.append(file)
            continue
        if op.status == 'PENDING' and retry_allows(db, op):
            try:
                path = data_path(settings, file.local_path)
                if file.receive_status != 'RECEIVED' or not path.is_file() or path.stat().st_size != file.size_bytes:
                    raise AppError('LOCAL_FILE_INCOMPLETE', '本地文件未完整落盘，不能上传')
                pending.append((file, op, path))
            except Exception as error:
                failed(op, error)
    db.commit()
    # A single plain-name upload has an unambiguous receipt even if RAGFlow renames a duplicate.
    batch_size = 10 if unique else 1
    for offset in range(0, len(pending), batch_size):
        batch = pending[offset:offset + batch_size]
        with resource_locks(db, ['file:' + file.id for file, _, _ in batch]):
            ready = []
            for file, op, path in batch:
                db.refresh(file)
                db.refresh(op)
                try:
                    if op.status == 'PENDING':
                        settle_previous_writes(db, run, remote, 'upload', file=file)
                    if op.status == 'SUCCEEDED' or file.remote_file_id:
                        if op.status == 'PENDING':
                            succeeded(op, {'skipped': True, 'reason': 'ALREADY_UPLOADED', 'file_id': file.remote_file_id})
                        if op.status == 'SUCCEEDED':
                            good.append(file)
                    elif op.status == 'PENDING' and retry_allows(db, op):
                        file.upload_name = op.input_data.get('upload_name') or file.upload_name
                        ready.append((file, op, path))
                except Exception as error:
                    failed(op, error)
            db.commit()
            batch = ready
            if not batch:
                continue
            try:
                with write_intent(db, remote, [op for _, op, _ in batch]):
                    result = remote.upload(folder, [(file.upload_name, path) for file, _, path in batch])
                if not isinstance(result, list):
                    raise AppError('REMOTE_RESPONSE_INVALID', '上传响应结构非法', 502)
                receipt_ids = [entry.get('id') for entry in result if isinstance(entry, dict)]
                if (len(receipt_ids) != len(result) or any(not isinstance(value, str) or not value or len(value) > 128 for value in receipt_ids)
                    or len(set(receipt_ids)) != len(receipt_ids)):
                    raise AppError('REMOTE_RESPONSE_INVALID', '上传响应文件 ID 缺失或重复', 502)
                for identifier in receipt_ids:
                    remote_id(identifier)
                for file, op, _ in batch:
                    plain = op.input_data.get('filename_unique') is False
                    matches = [entry for entry in result if (not plain or len(result) == 1)
                        and (plain or entry.get('name') == file.upload_name)
                        and type(entry.get('size_bytes', entry.get('size'))) is int
                        and entry.get('size_bytes', entry.get('size')) == file.size_bytes
                        and isinstance(entry.get('name'), str) and entry['name']
                        and len(entry['name'].encode('utf-8')) <= 255
                        and not any(ord(char) < 32 or char in '/\\' for char in entry['name'])]
                    if len(matches) == 1:
                        file.remote_file_id, file.folder_id = matches[0]['id'], folder
                        file.upload_name = matches[0]['name']
                        succeeded(op, {'file_id': file.remote_file_id, 'folder_id': folder,
                                       'upload_name': file.upload_name})
                        good.append(file)
                    else:
                        failed(op, AppError('UPLOAD_RESULT_UNKNOWN', '上传缺项或返回不唯一，须只读核对'), True)
            except Exception as error:
                for _, op, _ in batch:
                    if op.status != 'SUCCEEDED':
                        failed(op, error, uncertain=op.sent_at is not None)
            db.commit()
        if automatic(run):
            recover_writes(db, run, remote, [op for _, op, _ in batch])
            for file, op, _ in batch:
                if op.status == 'SUCCEEDED' and file not in good:
                    good.append(file)
        from .stage_retry import managed
        if not managed(run) and any(op.status == 'UNKNOWN' for _, op, _ in batch):
            break
    return good


def remote_file(remote, file):
    return remote.find_file(file.folder_id, file.remote_file_id, file.upload_name)


def file_write_key(instance_id, file):
    return ('remote-file:' + instance_id + ':' + file.remote_file_id) if file.remote_file_id else 'file:' + file.id


def save_associations(db, run, file, remote, item):
    verified = {}
    for entry in item['associations']:
        document = remote.get_document(entry['dataset_id'], entry['document_id'])
        if not document or document.get('document_id') != entry['document_id']:
            continue
        db.commit()
        with resource_locks(db, [f'document:{run.instance_id}:{entry["dataset_id"]}:{entry["document_id"]}']):
            local = local_document(db, run.instance_id, entry['dataset_id'], entry['document_id'], file)
            observe_document(local, document)
            succeeded(operation(db, run, 'map', file=file, document=local), {'dataset_id': local.dataset_id, 'document_id': local.document_id})
            db.commit()
            verified[entry['dataset_id']] = local
    return verified


def confirm_creation_receipts(db, run, file, op, documents):
    receipts = op.result.get('convert_receipts', [])
    confirmed = [entry for entry in receipts if entry['dataset_id'] in documents
                 and documents[entry['dataset_id']].document_id == entry['document_id']]
    if confirmed:
        op.result = {**op.result, 'creation_receipts': confirmed}


def map_step(db, run, files, remote):
    from .stage_retry import managed
    good = []
    targets = run.config_snapshot.get('dataset_ids', [])
    for file in files:
        db.commit()
        with resource_locks(db, [file_write_key(run.instance_id, file)]):
            db.refresh(file)
            op = operation(db, run, 'map', file=file, input_data={'dataset_ids': file.mapping_targets or targets})
            if op.status == 'SUCCEEDED':
                good.append(file)
                continue
            if op.status != 'PENDING' or not retry_allows(db, op):
                continue
            try:
                check_guard(db)
                settle_previous_writes(db, run, remote, 'map', file=file)
                item = remote_file(remote, file)
                if item['associations']:
                    associations = save_associations(db, run, file, remote, item)
                    if (automatic(run) or managed(run)) and len(associations) != len(item['associations']):
                        raise AppError('ASSOCIATION_UNVERIFIED', '已有远端关联的文档未能完整核实，保留关联并停止本文件映射')
                    succeeded(op, {'skipped': True, 'reason': 'ALREADY_ASSOCIATED', 'targets': [{'dataset_id': k, 'document_id': v.document_id} for k, v in associations.items()]})
                    good.append(file)
                else:
                    if not file.mapping_targets:
                        file.mapping_targets = list(targets)
                    op.input_data = {'dataset_ids': file.mapping_targets, 'remote_file_id': file.remote_file_id, 'folder_id': file.folder_id}
                    op.result = {**op.result, 'preflight_associations_empty': True}
                    with write_intent(db, remote, [op]):
                        receipt = remote.convert(file.remote_file_id, file.mapping_targets, file.folder_id, file.upload_name)
                    upload = next((entry for entry in current_ops(db, run) if entry.step == 'upload'
                        and entry.file_id == file.id and entry.status == 'SUCCEEDED' and entry.sent_at
                        and entry.result.get('file_id') == file.remote_file_id
                        and not entry.result.get('skipped') and not entry.result.get('reconciled')), None)
                    if upload is not None and isinstance(receipt, list):
                        records = [entry for entry in receipt if isinstance(entry, dict)
                                   and entry.get('file_id') == file.remote_file_id
                                   and entry.get('kb_id') in file.mapping_targets
                                   and isinstance(entry.get('document_id'), str) and entry['document_id']]
                        if len(records) == len(receipt) and records:
                            op.result = {**op.result, 'convert_receipt_confirmed': True,
                                'convert_receipts': [{'remote_file_id': file.remote_file_id,
                                    'dataset_id': entry['kb_id'], 'document_id': entry['document_id'],
                                    'upload_operation_id': upload.id} for entry in records]}
                    db.commit()
                    item = remote_file(remote, file)
                    associations = save_associations(db, run, file, remote, item)
                    confirm_creation_receipts(db, run, file, op, associations)
                    op.result = {**op.result, 'targets': [{'dataset_id': k, 'document_id': v.document_id} for k, v in associations.items()]}
                    if set(associations) == set(file.mapping_targets):
                        succeeded(op)
                        good.append(file)
                    else:
                        failed(op, AppError('MAPPING_PARTIAL', '首次映射缺少目标，保留已成功关联，禁止重放 convert'), True)
                        if associations:
                            good.append(file)
            except Exception as error:
                failed(op, error, uncertain=op.sent_at is not None)
            db.commit()
    return good


def metadata_blocks_readiness(db, document, baseline=None):
    from .metadata_isolation import metadata_target_isolated
    if metadata_target_isolated(db, document.instance_id, document.dataset_id, document.document_id):
        return True
    ops = [item for item in db.scalars(select(Operation).where(
        Operation.document_ref_id == document.id, Operation.step == 'metadata'))
        if not item.result.get('superseded_by') and not item.result.get('duplicate_of')
        and not (item.input_data.get('preview') and not item.result.get('valid')
                 and not (item.input_data.get('force_metadata_overwrite') is True
                          and item.result.get('force_authorized') is True))]
    def attempted(item):
        stamps = [as_utc(item.sent_at or item.created_at)]
        if item.result.get('eligibility_revoked_at'):
            stamps.append(as_utc(datetime.fromisoformat(item.result['eligibility_revoked_at'])))
        return max(stamps)
    if baseline is None:
        succeeded_at = [attempted(item) for item in ops if item.status == 'SUCCEEDED']
        baseline = max(succeeded_at) if succeeded_at else as_utc(datetime.min)
    baseline = as_utc(baseline)
    return any(item.status in {'PENDING', 'RUNNING', 'UNKNOWN'}
               or item.status == 'FAILED' and attempted(item) >= baseline for item in ops)


def parse_ready_step(db, run, files, remote):
    from .parsing import mark_ready
    source = run.config_snapshot.get('source', {})
    documents = []
    if source.get('type') == 'datasets':
        # Historical UNSTART candidates are already eligible without copying them into the local DB.
        ready_op = operation(db, run, 'parse_ready')
        if ready_op.status != 'PENDING' or not retry_allows(db, ready_op):
            return
        from .stage_retry import record_read, tracked_reads
        try:
            if not hasattr(remote, 'before_read'):
                record_read(db, ready_op)
            with tracked_reads(db, remote, ready_op):
                visible = {item['id'] for item in remote.iter_datasets()}
            if not set(run.config_snapshot['dataset_ids']) <= visible:
                raise AppError('INVALID_DATASET_IDS', '知识库不属于当前实例可见范围')
            check_guard(db)
            succeeded(ready_op, {'dataset_ids': run.config_snapshot['dataset_ids']})
            mark_ready(db, run, ready_op)
        except Exception as error:
            failed(ready_op, error)
        db.commit()
    else:
        for file in files:
            documents.extend(db.scalars(select(Document).where(Document.file_id == file.id, Document.instance_id == run.instance_id)))
        for document in documents:
            db.commit()
            with resource_locks(db, [f'document:{run.instance_id}:{document.dataset_id}:{document.document_id}']):
                db.refresh(document)
                ready_op = operation(db, run, 'parse_ready', file=db.get(File, document.file_id), document=document)
                if ready_op.status == 'SUCCEEDED':
                    continue
                if not retry_allows(db, ready_op):
                    continue
                check_guard(db)
                document.ready_to_parse = True
                succeeded(ready_op)
                mark_ready(db, run, ready_op)
                db.commit()
    db.commit()


def observe_document(local, remote):
    local.parse_status = remote.get('parse_status', 'UNKNOWN')
    raw = remote.get('raw_parse_status')
    local.raw_parse_status = str(raw) if raw is not None else None
    local.observed_at = now()


def observe_parse(db, op, remote):
    if remote is None:
        return
    local = db.get(Document, op.document_ref_id)
    if local:
        observe_document(local, remote)
    status = remote.get('parse_status', 'UNKNOWN')
    op.result = {**op.result, 'parse_status': status, 'raw_parse_status': remote.get('raw_parse_status')}
    if status == 'DONE':
        succeeded(op)
    elif status == 'FAIL':
        failed(op, AppError('PARSE_FAIL', redact(remote.get('progress_msg') or status), retryable=True))
        op.result = {**op.result, 'write_uncertain': False}
        op.confirmed_at = now()
    elif status == 'CANCEL':
        failed(op, AppError('PARSE_CANCEL', redact(remote.get('progress_msg') or status)))
        op.result = {**op.result, 'write_uncertain': False}
        op.confirmed_at = now()
    elif status in {'RUNNING', 'SCHEDULE'}:
        op.status = 'RUNNING'
        op.accepted_at = op.accepted_at or now()
        op.error = None
        op.result = {**op.result, 'unstarted_readbacks': 0}
    elif status == 'UNSTART' and op.status == 'UNKNOWN':
        reads = int(op.result.get('unstarted_readbacks') or 0) + 1
        op.result = {**op.result, 'unstarted_readbacks': reads}
        if reads >= 3:
            failed(op, AppError('PARSE_NOT_ACCEPTED', '解析写入未被远端受理，准备自动重试', retryable=True))
            op.result = {**op.result, 'write_uncertain': True}
            op.confirmed_at = now()


def perform_round(db, run, remote):
    from .parsing import (bounded_unstarted_documents, gather_status_documents,
                          initialize_parse_retry, status_document_total)
    config = run.config_snapshot
    selected = list(dict.fromkeys(config.get('dataset_ids', [])))
    selected_set = set(selected)
    summary = {'load_count': None, 'candidate_count': 0, 'submitted_count': 0, 'blocked_reason': None, 'observed_at': now().isoformat()}
    run.result = {**run.result, 'round_summary': dict(summary)}
    def block(reason, error=None):
        summary['blocked_reason'] = reason
        run.result = {**run.result, 'round_summary': dict(summary)}
        run.status, run.finished_at = 'SKIPPED', now()
        if error:
            run.error = error_value(error)
        db.commit()
    with advisory_lock(db.get_bind(), 'instance:' + run.instance_id) as (locked, _):
        if not locked:
            block('INSTANCE_BUSY')
            return
        try:
            check_guard(db)
            active = list(db.scalars(select(Operation).join(Run, Run.id == Operation.run_id).where(
                Run.instance_id == run.instance_id, Operation.step == 'parse',
                Operation.dataset_id.in_(selected),
                Operation.status.in_(['PENDING', 'RUNNING', 'UNKNOWN']))))
            active = [item for item in active if not item.result.get('superseded_by')]
            visible = list(remote.iter_datasets())
            visible_ids = {item['id'] for item in visible}
            if not selected_set <= visible_ids:
                block('STATE_QUERY_INCOMPLETE')
                return
            states, candidates, remote_running = {}, [], set()
            dataset_stats = {}
            for dataset in visible:
                if dataset['id'] not in selected:
                    continue
                dataset_id = dataset['id']
                running, _ = gather_status_documents(remote, dataset_id, 'RUNNING')
                scheduled, _ = gather_status_documents(remote, dataset_id, 'SCHEDULE')
                for item in running + scheduled:
                    key = (dataset['id'], item['document_id'])
                    if key in states:
                        raise AppError('REMOTE_PAGINATION_CHANGED', '远端文档分页出现重复记录')
                    states[key] = item
                    if item.get('parse_status') in {'RUNNING', 'SCHEDULE'}:
                        remote_running.add(key)
                remaining = max(0, config.get('round_limit', 60) - len(candidates))
                if remaining:
                    unstarted, unstarted_total = bounded_unstarted_documents(remote, dataset_id, remaining)
                    for item in unstarted:
                        key = (dataset_id, item['document_id'])
                        states.setdefault(key, item)
                        candidates.append((dataset_id, item))
                else:
                    unstarted_total = status_document_total(remote, dataset_id, 'UNSTART')
                dataset_stats[dataset_id] = {
                    'unstarted_count': unstarted_total,
                    'load_count': sum(key[0] == dataset_id for key in remote_running),
                    'failed_count': status_document_total(remote, dataset_id, 'FAIL')
                                    + status_document_total(remote, dataset_id, 'CANCEL'),
                }
            for op in active:
                item = states.get((op.dataset_id, op.document_id))
                if item is None:
                    item = remote.get_document(op.dataset_id, op.document_id)
                observe_parse(db, op, item)
            db.commit()
            occupying = {(op.dataset_id, op.document_id) for op in active if op.status in {'RUNNING', 'PENDING'}}
            summary['load_count'] = len(remote_running | occupying)
            for dataset_id, stats in dataset_stats.items():
                stats['unstarted_count'] = max(0, stats['unstarted_count'] - sum(
                    key[0] == dataset_id for key in occupying))
                stats['load_count'] += sum(key[0] == dataset_id for key in occupying if key not in remote_running)
            summary['dataset_stats'] = dataset_stats
            if summary['load_count'] >= config.get('running_threshold', 20):
                block('THRESHOLD_REACHED')
                return
            chosen = []
            for dataset, item in candidates:
                if (dataset, item['document_id']) in occupying:
                    continue
                chosen.append((dataset, item))
            local_by_dataset = {}
            for dataset in {item[0] for item in chosen}:
                identifiers = [item[1]['document_id'] for item in chosen if item[0] == dataset]
                local_by_dataset[dataset] = {item.document_id: item for item in db.scalars(
                    select(Document).where(Document.instance_id == run.instance_id,
                        Document.dataset_id == dataset, Document.document_id.in_(identifiers)))}
            chosen = [(dataset, item, local_by_dataset[dataset].get(item['document_id']))
                      for dataset, item in chosen]
            chosen = chosen[:config.get('round_limit', 60)]
            summary['candidate_count'] = len(chosen)
            if not chosen:
                block('NO_CANDIDATES')
                return
            groups = {}
            for dataset, item, local in chosen:
                groups.setdefault(dataset, []).append((item, local))
            for dataset, records in groups.items():
                for offset in range(0, len(records), 10):
                    selected_records = records[offset:offset + 10]
                    keys = [f'document:{run.instance_id}:{dataset}:{item["document_id"]}' for item, _ in selected_records]
                    db.commit()
                    with resource_locks(db, keys):
                        from .parsing import parse_operation_pending, round_allowed
                        if not round_allowed(db, run, dataset):
                            block('PARSE_SESSION_PAUSED')
                            return
                        identifiers = [item['document_id'] for item, _ in selected_records]
                        occupied = set()
                        for previous in db.scalars(select(Operation).join(
                                Run, Run.id == Operation.run_id).where(
                                    Run.instance_id == run.instance_id,
                                    CURRENT_BUSINESS_OPERATIONS,
                                    Operation.step == 'parse',
                                    Operation.dataset_id == dataset,
                                    Operation.document_id.in_(identifiers),
                                    Operation.status.in_(
                                        ['PENDING', 'RUNNING', 'UNKNOWN', 'FAILED']))):
                            if parse_operation_pending(previous):
                                occupied.add(previous.document_id)
                        batch = []
                        for item, local in selected_records:
                            if item['document_id'] in occupied:
                                continue
                            is_history = local is None
                            local = local or local_document(db, run.instance_id, dataset, item['document_id'])
                            # A history document is registered only when actually submitted.
                            if is_history:
                                local.ready_to_parse = True
                            observe_document(local, item)
                            op = operation(db, run, 'parse', document=local)
                            initialize_parse_retry(run, op)
                            batch.append(op)
                        if not batch:
                            continue
                        if not round_allowed(db, run, dataset):
                            for op in batch:
                                if op.sent_at is None:
                                    failed(op, AppError('PARSE_SESSION_PAUSED', '按需解析会话已暂停'))
                            block('PARSE_SESSION_PAUSED')
                            return
                        try:
                            from .parsing import submit_batch
                            response = submit_batch(db, run, dataset, batch, remote)
                            accepted = response.get('accepted_ids') if isinstance(response, dict) else None
                            if accepted is None:
                                accepted = [op.document_id for op in batch]
                            for op in batch:
                                if op.document_id in accepted:
                                    op.status, op.accepted_at = 'RUNNING', now()
                                    op.result = {'submitted': True, 'parse_status': 'UNSTART'}
                                    summary['submitted_count'] += 1
                                    stats = summary['dataset_stats'][dataset]
                                    stats['unstarted_count'] = max(0, stats['unstarted_count'] - 1)
                                    stats['load_count'] += 1
                                else:
                                    failed(op, AppError('PARSE_ACCEPTANCE_UNKNOWN', '解析批次缺少逐项受理结果，须核对'), True)
                        except Exception as error:
                            for op in batch:
                                failed(op, error, uncertain=op.sent_at is not None)
                            if getattr(error, 'code', None) == 'PARSE_SESSION_PAUSED':
                                block('PARSE_SESSION_PAUSED')
                                return
                        run.result = {**run.result, 'round_summary': dict(summary)}
                        db.commit()
            run.status, run.finished_at = 'SUCCEEDED', now()
            run.result = {**run.result, 'round_summary': dict(summary)}
            db.commit()
        except Exception as error:
            block('STATE_QUERY_INCOMPLETE', error)


def reconcile_operation(db, run, op, remote):
    from .stage_retry import tracked_reads
    file = db.get(File, op.file_id) if op.file_id else None
    if op.step in {'metadata', 'parse'} and op.dataset_id and op.document_id:
        keys = [f'document:{run.instance_id}:{op.dataset_id}:{op.document_id}']
    elif file:
        keys = [file_write_key(run.instance_id, file)] if op.step == 'map' else ['file:' + file.id]
    else:
        keys = ['folder-run:' + run.id]
    db.commit()
    with resource_locks(db, keys):
        db.refresh(op)
        if file:
            db.refresh(file)
        with tracked_reads(db, remote, op):
            result = _reconcile_operation(db, run, op, remote)
        db.commit()
        return result


def _reconcile_operation(db, run, op, remote):
    """Queries only. An empty remote search is not evidence of an unsent request."""
    from .stage_retry import managed
    if op.status == 'SUCCEEDED':
        return {'resolved': True, 'status': op.status}
    if op.sent_at is None:
        op.status = 'FAILED'
        op.result = {**op.result, 'safe_to_resume': True}
        return {'resolved': True, 'status': op.status, 'safe_to_resume': True}
    file = db.get(File, op.file_id) if op.file_id else None
    if op.step == 'upload' and op.input_data.get('action') == 'create_folder':
        if (automatic(run) or managed(run)) and op.input_data.get('folder_run_id') != run.id:
            raise AppError('FOLDER_RECEIPT_UNVERIFIED', '旧文件夹创建请求缺少本轮唯一标记，不能按历史同名目录确认')
        page, matches = 1, []
        while True:
            result = remote.folders(page=page, page_size=100)
            matches.extend(item for item in result['items'] if item['name'] == op.input_data['name'])
            if not result['has_more']:
                break
            page += 1
        if len(matches) == 1:
            run.folder_id = matches[0]['id']
            succeeded(op, {'folder_id': run.folder_id, 'reconciled': True})
    elif op.step == 'upload' and file:
        if op.input_data.get('filename_unique') is False:
            op.result = {**op.result, 'unverified_reason': '原文件名可能重名，缺少上传回执，不能仅凭名称确认本次上传'}
            return {'resolved': False, 'status': op.status}
        folder = op.input_data.get('folder_id') or file.folder_id
        name = op.input_data.get('upload_name') or file.upload_name
        size = op.input_data.get('size_bytes', file.size_bytes)
        matches = [item for item in remote.iter_files(folder) if item['name'] == name and item.get('size_bytes') == size]
        if len(matches) == 1:
            file.remote_file_id, file.folder_id = matches[0]['id'], folder
            file.upload_name = matches[0]['name']
            succeeded(op, {'file_id': file.remote_file_id, 'folder_id': folder,
                           'upload_name': file.upload_name, 'reconciled': True})
    elif op.step == 'map' and file:
        item = remote_file(remote, file)
        records = save_associations(db, run, file, remote, item)
        confirm_creation_receipts(db, run, file, op, records)
        op.result = {**op.result, 'targets': [{'dataset_id': k, 'document_id': v.document_id} for k, v in records.items()]}
        if set(records) == set(file.mapping_targets or op.input_data.get('dataset_ids', [])):
            succeeded(op, {'reconciled': True})
    elif op.step == 'metadata':
        actual, verified = remote.read_metadata(op.dataset_id, op.document_id)
        intended = op.input_data.get('merged_metadata')
        from .metadata import metadata_equal
        from .integrations.ragflow import metadata_contains
        matches = (metadata_contains(actual, intended) if op.result.get('metadata_mode') in {'initial', 'force_metadata_overwrite'}
                   or op.result.get('mode') == 'force_metadata_overwrite'
                   else intended is not None and metadata_equal(actual, intended))
        if verified and matches:
            from .metadata import mark_metadata_success
            mark_metadata_success(db, op)
            succeeded(op, {'reconciled': True, **({'force_readback_verified': True}
                      if op.result.get('mode') == 'force_metadata_overwrite' else {})})
    elif op.step == 'parse':
        observe_parse(db, op, remote.get_document(op.dataset_id, op.document_id))
    return {'resolved': op.status != 'UNKNOWN', 'status': op.status}


def reconcile_run(db, run, remote):
    for identifier in run.input_snapshot.get('operation_ids', []):
        source = db.get(Operation, identifier)
        if source is None or source.step in {'_request', '_run_control'}:
            raise AppError('OPERATION_NOT_FOUND', '待核对操作不存在', 404)
        owner = db.get(Run, source.run_id)
        if owner is None or owner.instance_id != run.instance_id:
            raise AppError('OPERATION_SCOPE_MISMATCH', '待核对操作不属于该实例')
        op = Operation(run_id=run.id, file_id=source.file_id, document_ref_id=source.document_ref_id,
                       dataset_id=source.dataset_id, document_id=source.document_id, step='reconcile', input_data={'operation_id': source.id})
        db.add(op)
        try:
            result = reconcile_operation(db, owner, source, remote)
            succeeded(op, result)
            if source.step == 'metadata':
                from .metadata import resolve_duplicates
                resolve_duplicates(db, owner, source)
            # Resolving the upstream run never automatically sends another action.
            if owner.status in {'NEEDS_REVIEW', 'FAILED', 'PARTIAL_FAILED'} and not any(
                    item.status == 'UNKNOWN' for item in current_ops(db, owner)):
                register_downstream(db, owner, source)
                finish_run(db, owner)
        except Exception as error:
            failed(op, error)
        db.commit()
    finish_run(db, run)


def register_downstream(db, run, completed):
    """Expose a safe pending continuation for explicit resume after read-only recovery."""
    steps = run.config_snapshot.get('steps', [])
    if completed.status != 'SUCCEEDED' or completed.step not in steps:
        return
    index = steps.index(completed.step) + 1
    if index == len(steps) or not completed.file_id:
        return
    step = steps[index]
    file = db.get(File, completed.file_id)
    if step in {'download', 'upload', 'map'}:
        op = operation(db, run, step, file=file)
        op.result = {**op.result, 'safe_to_resume': True}
    else:
        for document in db.scalars(select(Document).where(Document.file_id == file.id)):
            op = operation(db, run, step, file=file, document=document, input_data={
                'values': file.metadata_values, 'source_values': file.source_values,
                'source_version': file.source_version, 'metadata_source': 'workflow:' + str(file.workflow_id or file.import_run_id)})
            op.result = {**op.result, 'safe_to_resume': True}


def analyze_run(db, run, remote, settings):
    from .integrations.model import analysis_input, analyze
    connection = db.get(Connection, run.input_snapshot['model_connection_id'])
    if connection is None or connection.type != 'model':
        raise AppError('MODEL_NOT_FOUND', '模型连接不存在', 404)
    model = connection_data(connection, settings)
    for selected in run.input_snapshot['documents']:
        local = local_document(db, run.instance_id, selected['dataset_id'], selected['document_id'])
        op = operation(db, run, 'analyze', document=local)
        if op.status != 'PENDING':
            continue
        try:
            check_guard(db)
            document = remote.get_document(local.dataset_id, local.document_id)
            if document.get('parse_status') != 'FAIL':
                raise AppError('NOT_FAILED_DOCUMENT', '仅分析重新核实为 FAIL 的文档')
            observe_document(local, document)
            op.input_data = analysis_input(document)
            op.status = 'RUNNING'
            db.commit()
            suggestion = analyze(model['config'], model['secrets'], document, settings)
            succeeded(op, suggestion)
        except Exception as error:
            failed(op, error)
        db.commit()
    finish_run(db, run)


def parallel_file_step(db, run, files, remote, settings, step):
    if db.info.get('execution_pool') is None or step not in {'download', 'upload', 'map', 'metadata'}:
        return None
    if step == 'download':
        from .local_storage import ensure_download_folder
        ensure_download_folder(db, run, settings)
    if step == 'upload' and not ensure_folder(db, run, remote):
        return []
    db.commit()
    identifiers = list(dict.fromkeys(file.id for file in files))
    size = 10 if step == 'upload' and run.config_snapshot.get('folder', {}).get('filename_unique', False) else 1
    groups = [identifiers[offset:offset + size] for offset in range(0, len(identifiers), size)]

    def action(child, owner, identifiers, client):
        items = [child.get(File, identifier) for identifier in identifiers]
        if step == 'download':
            completed = download_step(child, owner, items, settings)
        elif step == 'upload':
            completed = upload_step(child, owner, items, client, settings)
        elif step == 'map':
            completed = map_step(child, owner, items, client)
        else:
            from .metadata import file_metadata_step
            file_metadata_step(child, owner, items, client, settings)
            completed = items
        child.commit()
        return [item.id for item in completed]

    results = parallel_items(db, run, settings, groups, action, remote_required=step != 'download')
    completed = {identifier for batch in results for identifier in batch}
    return [db.get(File, identifier) for identifier in identifiers if identifier in completed]


def workflow_step(db, run, files, remote, settings, step):
    from .metadata import file_metadata_step
    concurrent = parallel_file_step(db, run, files, remote, settings, step)
    if concurrent is not None:
        return concurrent
    if step == 'download':
        return download_step(db, run, files, settings)
    if step == 'upload':
        return upload_step(db, run, files, remote, settings)
    if step == 'map':
        return map_step(db, run, files, remote)
    if step == 'metadata':
        file_metadata_step(db, run, files, remote, settings)
    elif step == 'parse_ready':
        parse_ready_step(db, run, files, remote)
    return files


def stage_completed_files(db, run, step, files):
    identifiers = {file.id for file in files}
    complete = {op.file_id for op in current_ops(db, run) if op.step == step and op.status == 'SUCCEEDED'
                and op.file_id in identifiers and (step != 'map' or op.document_ref_id is None)}
    if step == 'map':
        complete.update(db.scalars(select(Document.file_id).where(Document.file_id.in_(identifiers),
                                                                 Document.instance_id == run.instance_id)))
    return [file for file in files if file.id in complete]


def source_stage(db, run, remote, settings):
    from .stage_retry import record_read, run_stage, tracked_reads
    source = run.config_snapshot.get('source', {})
    if source.get('type') not in {'sql', 'ragflow_files'}:
        return input_files(db, run, remote)
    step = 'download' if source.get('type') == 'sql' else run.config_snapshot['steps'][0]
    def scan(_files):
        op = operation(db, run, step, input_data={'source_scan': True})
        if op.status not in {'PENDING', 'RUNNING'}:
            return
        try:
            op.status = 'RUNNING'
            db.commit()
            if source.get('type') == 'sql':
                record_read(db, op)
                source_files(db, run, settings)
            else:
                with tracked_reads(db, remote, op):
                    files = input_files(db, run, remote)
                run.result = {**run.result, 'source_file_ids': [file.id for file in files]}
            succeeded(op)
        except Exception as error:
            db.rollback()
            failed(op, error)
        db.commit()
    run_stage(db, run, step, [], scan, remote, scan=True)
    if source.get('type') == 'ragflow_files':
        return [db.get(File, identifier) for identifier in run.result.get('source_file_ids', [])]
    return list(db.scalars(select(File).where(File.id.in_(select(Operation.file_id).where(
        Operation.run_id == run.id, Operation.step == 'download', Operation.file_id.is_not(None))))))


def metadata_stage(db, run, remote, settings):
    from .metadata import execute_metadata
    from .stage_retry import run_stage
    run_stage(db, run, 'metadata', [],
              lambda _files: execute_metadata(db, run, remote, settings, finalize=False), remote)
    finish_run(db, run)


def metadata_preview_stage(db, run, remote, settings):
    from .metadata import preview_metadata
    from .stage_retry import record_read, run_stage
    def preview(_files):
        op = operation(db, run, 'metadata', input_data={'source_scan': True})
        if op.status not in {'PENDING', 'RUNNING'}:
            return
        op.status = 'RUNNING'
        db.commit()
        try:
            if not run.result.get('preview_source_complete') and not run.result.get('preview_complete'):
                record_read(db, op)
            preview_metadata(db, run, remote, settings)
            succeeded(op)
        except Exception as error:
            db.rollback()
            failed(op, error)
        db.commit()
    run_stage(db, run, 'metadata', [], preview, remote, scan=True)
    complete = any(op.step == 'metadata' and op.input_data.get('source_scan') and op.status == 'SUCCEEDED'
                   for op in current_ops(db, run))
    if not complete:
        finish_run(db, run)
    return complete


def process_run(db, run, settings):
    from .stage_retry import RetryDeferred, managed, run_stage
    from .run_control import RunControlInterrupt, settle, state
    if run.status not in {'QUEUED', 'RUNNING'}:
        return
    if state(db, run.id).get('state') in {'PAUSING', 'PAUSED', 'STOPPING'}:
        settle(db, run)
        return
    due = run.result.get('stage_retry', {}).get('next_attempt_at')
    if due:
        try:
            stamp = datetime.fromisoformat(due)
            if stamp.tzinfo is None or stamp > now():
                return
        except (ValueError, TypeError):
            return
    run.status, run.started_at, run.error = 'RUNNING', run.started_at or now(), None
    db.commit()
    remote = None
    db.info['control_run_id'] = run.id
    try:
        check_guard(db)
        remote = client_for(db, run.instance_id, settings)
        prepare_retry(db, run, remote)
        if automatic(run):
            recover_writes(db, run, remote)
        if run.kind == 'PARSE_ROUND':
            from .parsing import finish_round, round_allowed
            if round_allowed(db, run):
                perform_round(db, run, remote)
                finish_round(db, run)
            else:
                run.status, run.finished_at = 'SKIPPED', now()
                db.commit()
        elif run.kind == 'RECONCILE':
            with advisory_lock(db.get_bind(), 'instance:' + run.instance_id) as (locked, _):
                if not locked:
                    run.status = 'QUEUED'
                    db.commit()
                    return
                reconcile_run(db, run, remote)
        elif run.kind == 'ANALYSIS':
            analyze_run(db, run, remote, settings)
        elif run.kind == 'METADATA':
            from .metadata import confirm_metadata_preview, execute_metadata, preview_metadata
            if run.input_snapshot.get('phase') == 'execute':
                if managed(run):
                    metadata_stage(db, run, remote, settings)
                else:
                    execute_metadata(db, run, remote, settings)
            else:
                if managed(run):
                    if not metadata_preview_stage(db, run, remote, settings):
                        return
                else:
                    preview_metadata(db, run, remote, settings)
                if automatic(run):
                    confirm_metadata_preview(db, run)
                    if managed(run):
                        metadata_stage(db, run, remote, settings)
                    else:
                        execute_metadata(db, run, remote, settings)
        else:
            from .metadata import confirm_metadata_preview, file_metadata_step, preview_metadata, execute_metadata
            config = run.config_snapshot
            source = config.get('source', {})
            if source.get('type') == 'metadata_sql':
                if run.trigger != 'CRON' and not automatic(run):
                    raise AppError('METADATA_PREVIEW_REQUIRED', '手动元数据任务必须预览确认')
                if run.input_snapshot.get('phase') != 'execute':
                    if managed(run):
                        if not metadata_preview_stage(db, run, remote, settings):
                            return
                    else:
                        preview_metadata(db, run, remote, settings)
                    confirm_metadata_preview(db, run)
                if managed(run):
                    metadata_stage(db, run, remote, settings)
                else:
                    execute_metadata(db, run, remote, settings)
                return
            files = (source_stage(db, run, remote, settings) if managed(run) else
                     source_files(db, run, settings) if source.get('type') == 'sql' else input_files(db, run, remote))
            scope = db.info.get('retry_scope')
            if scope and not scope['all_files']:
                files = [file for file in files if file.id in scope['files']]
            for step in config.get('steps', []):
                check_guard(db)
                run.current_step = step
                db.commit()
                if managed(run):
                    run_stage(db, run, step, files,
                              lambda items: workflow_step(db, run, items, remote, settings, step), remote)
                    if step in {'download', 'upload', 'map'}:
                        files = stage_completed_files(db, run, step, files)
                else:
                    files = workflow_step(db, run, files, remote, settings, step)
                if automatic(run):
                    recover_writes(db, run, remote)
                    if step in {'upload', 'map'}:
                        files = completed_files(db, run, step, files)
            finish_run(db, run)
    except RunControlInterrupt:
        db.rollback()
        settle(db, run)
    except RetryDeferred:
        run.status, run.finished_at = 'RUNNING', None
        db.commit()
    except Exception as error:
        db.rollback()
        run.error = error_value(error)
        if getattr(error, 'code', None) == 'INSTANCE_BUSY':
            run.status, run.finished_at = 'QUEUED', None
        else:
            run.status = ('NEEDS_REVIEW' if not automatic(run) and not managed(run)
                          and any(op.status == 'UNKNOWN' for op in current_ops(db, run)) else 'FAILED')
            run.finished_at = now()
        from .parsing import finish_round, wake_finished_run
        if run.kind == 'PARSE_ROUND':
            finish_round(db, run)
        else:
            wake_finished_run(db, run)
        db.commit()
    finally:
        from .run_control import HELD
        if state(db, run.id).get('state') in HELD:
            db.rollback()
            settle(db, run)
        db.info.pop('control_run_id', None)
        db.info.pop('retry_scope', None)
        db.info.pop('recovered_write_ids', None)
        if remote is not None and hasattr(remote, 'close'):
            remote.close()
