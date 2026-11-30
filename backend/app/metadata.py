"""Saved SQL/CSV previews and conservative, per-document metadata updates."""

import csv
import hashlib
import math
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import select

from .concurrency import parallel_items, resource_locks
from .core import AppError, as_utc, connection_data
from .integrations.ragflow import metadata_contains
from .models import Connection, Document, File, Operation, Run, now


def version_is_older(candidate, applied):
    if candidate is None or applied is None:
        return False
    try:
        return datetime.fromisoformat(str(candidate).replace('Z', '+00:00')) < datetime.fromisoformat(str(applied).replace('Z', '+00:00'))
    except (ValueError, TypeError):
        return str(candidate) < str(applied)


def normalized_values(row, mapping, timezone='Asia/Shanghai'):
    from .integrations.sources import metadata_values
    for column in mapping.values():
        if column not in row:
            raise AppError('MAPPING_CONFLICT', f'源结果缺少映射列 {column}')
    return metadata_values(row, mapping, timezone)


def metadata_equal(first, second):
    return first.keys() == second.keys() and all(type(value) is type(second[key]) and value == second[key] for key, value in first.items())


def safe_old_metadata(old, verified):
    if not verified:
        raise AppError('METADATA_UNVERIFIED', '元数据字段未返回或读取结果未核实')
    if not isinstance(old, dict) or any(not isinstance(key, str) or not key or
        value is not None and (not isinstance(value, (str, int, float, bool)) or
        type(value) is int and not -(2**63) <= value < 2**63 or
        type(value) is float and not math.isfinite(value)) for key, value in old.items()):
        # shortcut: reject all old arrays/objects, enable them only after verified v0.24 round-trip fixtures.
        raise AppError('UNSAFE_OLD_METADATA', '旧元数据含不能保证保真往返的字段，拒绝更新')


def locate(db, instance, datasets, row, mapping, remote):
    from .executor import local_document
    locator = mapping['locator']
    resolved = {key: row.get(column) for key, column in locator.items()}
    dataset = resolved.get('dataset_id')
    if dataset and str(dataset) not in datasets:
        raise AppError('MAPPING_CONFLICT', '行知识库不属于已确认范围')
    scope = [str(dataset)] if dataset else datasets
    selected = []
    identifier = resolved.get('document_id')
    file_id = resolved.get('local_file_id')
    filename = resolved.get('file_name')
    if identifier is not None and str(identifier).strip():
        for kb in scope:
            try:
                document = remote.get_document(kb, str(identifier))
            except AppError as error:
                if error.code in {'INVALID_DOCUMENT_ID', 'TARGET_NOT_FOUND'} or error.status == 404:
                    continue
                raise
            if document:
                selected.append((kb, document))
        if not selected:
            raise AppError('INVALID_DOCUMENT_ID', '明确文档 ID 无效，不降级按文件名查找')
    elif file_id is not None and str(file_id).strip():
        file = db.get(File, str(file_id))
        if file is None or file.instance_id != instance:
            raise AppError('TARGET_NOT_FOUND', '本地文件不属于所选实例')
        associations = list(db.scalars(select(Document).where(Document.file_id == file.id,
            Document.instance_id == instance, Document.dataset_id.in_(scope))))
        for local in associations:
            current = remote.get_document(local.dataset_id, local.document_id)
            if current:
                selected.append((local.dataset_id, current))
        if not selected:
            raise AppError('TARGET_NOT_FOUND', '本地保存的文档关联失效')
    else:
        if not isinstance(filename, str) or not filename.strip() or not Path(filename).suffix or Path(filename).name != filename:
            raise AppError('TARGET_NOT_FOUND', '缺少包含扩展名的完整文件名或明确目标 ID')
        for kb in scope:
            selected.extend((kb, document) for document in remote.iter_documents(kb) if document.get('name') == filename)
        if not selected:
            raise AppError('TARGET_NOT_FOUND', '未找到完整文件名精确匹配')
    if len(selected) != 1:
        raise AppError('AMBIGUOUS_NAME', '目标在所选范围内不唯一，需要明确知识库和文档 ID')
    kb, document = selected[0]
    db.commit()
    with resource_locks(db, [f"document:{instance}:{kb}:{document['document_id']}"]):
        local = db.scalar(select(Document).where(Document.instance_id == instance,
            Document.dataset_id == kb, Document.document_id == document['document_id'])
            .execution_options(populate_existing=True))
        if local is None:
            local = local_document(db, instance, kb, document['document_id'])
            local.ready_to_parse = True
        if file_id and (local.file_id != str(file_id)):
            raise AppError('MAPPING_CONFLICT', '明确文档 ID 与本地文件关联冲突')
        if filename and document.get('name') != filename:
            raise AppError('MAPPING_CONFLICT', '明确文档 ID 与完整文件名冲突')
        db.commit()
        return local


def _rows(db, run, settings):
    from .executor import data_path
    from .integrations.sources import iter_metadata_rows
    snapshot = run.input_snapshot
    source = run.config_snapshot.get('source', snapshot)
    if 'rows' in snapshot:
        yield from snapshot['rows']
    elif snapshot.get('source_type') == 'csv' or source.get('type') == 'metadata_csv':
        path = data_path(settings, snapshot['csv_path'])
        if path.stat().st_size > settings.max_csv_bytes:
            raise AppError('INPUT_TOO_LARGE', 'CSV 超过部署限额', 413)
        with path.open('r', encoding='utf-8-sig', newline='') as stream:
            reader = csv.DictReader(stream)
            if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames) or any(not name for name in reader.fieldnames):
                raise AppError('INVALID_CSV', 'CSV 需要非空且唯一的表头')
            for row in reader:
                if None in row or any(value is None for value in row.values()):
                    raise AppError('INVALID_CSV', 'CSV 行列数量与表头不一致')
                yield row
    else:
        connection = db.get(Connection, source['connection_id'])
        if connection is None:
            raise AppError('SOURCE_NOT_FOUND', '元数据源数据库连接不存在', 404)
        data = {**connection_data(connection, settings), '_settings': settings}
        yield from iter_metadata_rows(data, source['sql'], source.get('parameters', {}))


def _metadata_config(run):
    config = run.config_snapshot
    source = config.get('source', {})
    return config.get('mapping', source.get('mapping')), config.get('timezone', source.get('timezone', 'Asia/Shanghai'))


def _preview_row(op):
    row = dict(op.input_data['source_values'])
    restore = {'datetime': datetime.fromisoformat, 'date': date.fromisoformat, 'decimal': Decimal}
    for column, kind in op.input_data.get('_source_types', {}).items():
        row[column] = restore[kind](row[column])
    return row


def _preview_placeholder(db, run, row, number, metadata_source, version):
    from .integrations.sources import serialize_source_value
    saved = serialize_source_value(row)
    kinds = {column: ('datetime' if isinstance(value, datetime) else 'date' if isinstance(value, date) else 'decimal')
             for column, value in row.items() if isinstance(value, (datetime, date, Decimal))}
    op = Operation(run_id=run.id, step='metadata', input_data={'source_values': saved, '_source_types': kinds,
        'preview': True, 'metadata_source': metadata_source, 'source_version': version}, result={'row_number': number,
        'source_values': saved, 'target': None, 'changes': [], 'metadata_read_verified': False, 'valid': False})
    db.add(op)
    db.flush()
    return op


def preview_metadata(db, run, remote, settings):
    from .executor import check_guard, failed
    from .automation import automatic
    from .stage_retry import managed, tracked_reads
    config = run.config_snapshot
    mapping, timezone = _metadata_config(run)
    source = config.get('source', run.input_snapshot)
    metadata_source = 'sql:' + str(source.get('connection_id', 'csv')) + ':' + hashlib.sha256(str(source.get('sql', 'csv')).encode()).hexdigest()
    version = run.created_at.isoformat()
    previous = [op for op in db.scalars(select(Operation).where(Operation.run_id == run.id, Operation.step == 'metadata'))
                if not op.input_data.get('source_scan') and not op.result.get('superseded_by')]
    if run.result.get('preview_complete'):
        run.status = 'RUNNING' if automatic(run) else 'AWAITING_CONFIRMATION'
        db.commit()
        return
    if not run.result.get('preview_source_complete'):
        # Arbitrary SQL has no stable resume key. Only a complete source snapshot may publish targets.
        if any(op.sent_at or op.document_ref_id or 'values' in op.input_data for op in previous):
            raise AppError('SOURCE_SNAPSHOT_INCOMPLETE', '旧预览输入快照不完整，已保留冻结目标和值，不能重新查询覆盖', 409)
        for op in previous:
            db.delete(op)
        db.commit()
        previous = []
        if managed(run):
            for number, row in enumerate(_rows(db, run, settings), 1):
                check_guard(db)
                previous.append(_preview_placeholder(db, run, row, number, metadata_source, version))
                db.commit()
            run.result = {**run.result, 'preview_source_complete': True}
            db.commit()
    if run.result.get('preview_source_complete'):
        records = iter(sorted(previous, key=lambda op: op.result['row_number']))
    else:
        records = (_preview_placeholder(db, run, row, number, metadata_source, version)
                   for number, row in enumerate(_rows(db, run, settings), 1))
    grouped, ops = {}, []
    for op in records:
        check_guard(db)
        if op.document_ref_id or 'values' in op.input_data or op.sent_at:
            if (not op.result.get('valid') and op.sent_at is None and op.error is None
                    and op.status in {'PENDING', 'RUNNING'}):
                revalidate_preview_operation(db, run, op, remote)
                db.commit()
            if op.result.get('valid'):
                grouped.setdefault((op.dataset_id, op.document_id), []).append(op)
            ops.append(op)
            continue
        try:
            row = _preview_row(op)
            values = normalized_values(row, mapping['metadata'], timezone)
            with tracked_reads(db, remote, op):
                local = locate(db, run.instance_id, config['dataset_ids'], row, mapping, remote)
                op.document_ref_id, op.dataset_id, op.document_id = local.id, local.dataset_id, local.document_id
                op.file_id = local.file_id
                op.input_data = {**op.input_data, 'values': values}
                op.result = {**op.result, 'old_metadata_unconfirmed': True}
                old, verified = remote.read_metadata(local.dataset_id, local.document_id)
            op.result = {**op.result, 'target': {'dataset_id': local.dataset_id, 'document_id': local.document_id}, 'metadata_read_verified': verified}
            safe_old_metadata(old, verified)
            changes = [{'field': key, 'old_value': old.get(key), 'new_value': value} for key, value in values.items() if key not in old or old[key] != value or type(old[key]) is not type(value)]
            op.result = {**op.result, 'changes': changes, 'valid': True, 'unchanged': not changes,
                         'old_metadata_unconfirmed': False}
            grouped.setdefault((local.dataset_id, local.document_id), []).append(op)
        except Exception as error:
            failed(op, error)
            if getattr(error, 'code', None) == 'UNSAFE_OLD_METADATA':
                op.result = {**op.result, 'requires_metadata_overwrite': True, 'old_metadata_unconfirmed': False}
        ops.append(op)
        db.commit()
    for duplicates in grouped.values():
        first = duplicates[0]
        if any(not metadata_equal(op.input_data['values'], first.input_data['values']) for op in duplicates[1:]):
            for op in duplicates:
                op.status, op.error = 'FAILED', {'code': 'DUPLICATE_TARGET_CONFLICT', 'message': '同批多个源行指向同一目标且有效内容冲突'}
                op.result = {**op.result, 'valid': False}
        else:
            for op in duplicates[1:]:
                op.result = {**op.result, 'duplicate_of': first.id}
    valid = [op for op in ops if op.result.get('valid')]
    run.result = {**run.result, 'preview_source_complete': True, 'preview_complete': True, 'preview_summary': {
        'total_rows': len(ops), 'valid_rows': len(valid),
        'target_count': sum(not op.result.get('duplicate_of') for op in valid),
        'rejected_rows': len(ops) - len(valid), 'unchanged_rows': sum(op.result.get('unchanged', False) for op in valid)}}
    run.status = 'RUNNING' if automatic(run) else 'AWAITING_CONFIRMATION'
    run.current_step = 'metadata'
    db.commit()


def revalidate_preview_operation(db, run, op, remote):
    from .stage_retry import tracked_reads
    with tracked_reads(db, remote, op):
        return _revalidate_preview_operation(db, run, op, remote)


def _revalidate_preview_operation(db, run, op, remote):
    """Retry the frozen rejected row; never rerun SQL or replace its saved values."""
    from .executor import failed
    mapping, timezone = _metadata_config(run)
    row = _preview_row(op)
    op.result = {**op.result, 'old_metadata_unconfirmed': False, 'requires_metadata_overwrite': False}
    try:
        frozen = op.input_data.get('values')
        values = frozen if isinstance(frozen, dict) else normalized_values(row, mapping['metadata'], timezone)
        if op.document_ref_id or op.dataset_id or op.document_id:
            local = db.get(Document, op.document_ref_id) if op.document_ref_id else None
            if (local is None or local.instance_id != run.instance_id
                    or (local.dataset_id, local.document_id) != (op.dataset_id, op.document_id)
                    or local.dataset_id not in run.config_snapshot['dataset_ids']):
                raise AppError('TARGET_NOT_FOUND', '原预览文档关联已失效，不能按文件名替换目标')
            current = remote.get_document(local.dataset_id, local.document_id)
            if not current or current.get('document_id') != local.document_id:
                raise AppError('TARGET_NOT_FOUND', '原预览文档已失效，不能按文件名替换目标')
        else:
            local = locate(db, run.instance_id, run.config_snapshot['dataset_ids'], row, mapping, remote)
        op.document_ref_id, op.dataset_id, op.document_id = local.id, local.dataset_id, local.document_id
        op.file_id = local.file_id
        op.input_data = {**op.input_data, 'values': values}
        op.result = {**op.result, 'old_metadata_unconfirmed': True, 'requires_metadata_overwrite': False}
        old, verified = remote.read_metadata(local.dataset_id, local.document_id)
        safe_old_metadata(old, verified)
        op.result = {**op.result, 'old_metadata_unconfirmed': False}
        siblings = list(db.scalars(select(Operation).where(Operation.run_id == run.id,
            Operation.step == 'metadata', Operation.document_ref_id == local.id, Operation.id != op.id)))
        siblings = [item for item in siblings if not item.result.get('superseded_by')]
        if any('values' in item.input_data and not metadata_equal(values, item.input_data['values']) for item in siblings):
            raise AppError('DUPLICATE_TARGET_CONFLICT', '同批多个源行指向同一目标且有效内容冲突')
        op.result = {**op.result, 'valid': True, 'metadata_read_verified': True, 'old_metadata_unconfirmed': False,
                     'target': {'dataset_id': local.dataset_id, 'document_id': local.document_id}}
        if siblings:
            owner = next((item for item in siblings if not item.result.get('duplicate_of')), siblings[0])
            op.result = {**op.result, 'duplicate_of': owner.id}
        return True
    except Exception as error:
        failed(op, error)
        if getattr(error, 'code', None) == 'UNSAFE_OLD_METADATA':
            op.result = {**op.result, 'requires_metadata_overwrite': True, 'old_metadata_unconfirmed': False}
        return False


def mark_metadata_success(db, op):
    local = db.get(Document, op.document_ref_id)
    if local:
        force = op.input_data.get('force_metadata_overwrite') is True and op.result.get('force_authorized') is True
        if not force and local.metadata_source == op.input_data.get('metadata_source') and version_is_older(op.input_data.get('source_version'), local.metadata_version):
            return
        local.metadata_source = op.input_data.get('metadata_source')
        local.metadata_version = op.input_data.get('source_version')
        local.ready_to_parse = True
        run = db.get(Run, op.run_id)
        if (run is not None and 'parse_ready' in run.config_snapshot.get('steps', [])
                and (run.kind == 'METADATA' or run.config_snapshot.get('source', {}).get('type') == 'metadata_sql')):
            from .executor import operation, succeeded
            from .parsing import mark_ready
            ready = operation(db, run, 'parse_ready', file=db.get(File, op.file_id) if op.file_id else None,
                              document=local)
            if ready.status != 'SUCCEEDED':
                succeeded(ready)
                mark_ready(db, run, ready)
        if force:
            for previous in db.scalars(select(Operation).where(Operation.document_ref_id == local.id,
                    Operation.step == 'metadata', Operation.id != op.id,
                    Operation.status.in_(['PENDING', 'RUNNING', 'UNKNOWN', 'FAILED']))):
                # A prior writer can send while this force attempt is queued for the document lock.
                cutoff = op.sent_at if previous.sent_at and op.sent_at else op.created_at
                if not previous.result.get('superseded_by') and as_utc(previous.sent_at or previous.created_at) <= as_utc(cutoff):
                    previous.result = {**previous.result, 'superseded_by': op.id, 'superseded_by_force': True}


def resolve_duplicates(db, run, owner):
    from .executor import succeeded
    if owner.status != 'SUCCEEDED':
        return
    for duplicate in db.scalars(select(Operation).where(Operation.run_id == run.id, Operation.step == 'metadata')):
        if duplicate.result.get('duplicate_of') == owner.id and duplicate.status in {'PENDING', 'UNKNOWN', 'FAILED'}:
            succeeded(duplicate, {'skipped': True, 'reason': 'DUPLICATE_IDENTICAL_TARGET', 'reconciled': True})


def first_write_proven(db, op):
    """Only this run's confirmed upload and exact convert receipt establish newness."""
    run, file = db.get(Run, op.run_id), db.get(File, op.file_id) if op.file_id else None
    local = db.get(Document, op.document_ref_id) if op.document_ref_id else None
    if (run is None or file is None or local is None or file.instance_id != run.instance_id
            or local.instance_id != run.instance_id or local.file_id != file.id
            or (local.dataset_id, local.document_id) != (op.dataset_id, op.document_id)
            or not file.remote_file_id):
        return False
    mappings = db.scalars(select(Operation).where(Operation.run_id == run.id, Operation.file_id == file.id,
                                                Operation.step == 'map', Operation.document_ref_id.is_(None)))
    for mapping in mappings:
        proof = mapping.result or {}
        if (mapping.sent_at is None or proof.get('preflight_associations_empty') is not True
                or proof.get('convert_receipt_confirmed') is not True
                or mapping.input_data.get('remote_file_id') != file.remote_file_id):
            continue
        for receipt in proof.get('creation_receipts', []):
            if (not isinstance(receipt, dict) or receipt.get('remote_file_id') != file.remote_file_id
                    or receipt.get('dataset_id') != local.dataset_id or receipt.get('document_id') != local.document_id
                    or not isinstance(receipt.get('upload_operation_id'), str)):
                continue
            upload = db.get(Operation, receipt['upload_operation_id'])
            if (upload is not None and upload.run_id == run.id and upload.file_id == file.id
                    and upload.step == 'upload' and upload.status == 'SUCCEEDED' and upload.sent_at is not None
                    and upload.result.get('file_id') == file.remote_file_id
                    and not upload.result.get('skipped') and not upload.result.get('reconciled')):
                return True
    return False


def update_operation(db, op, remote):
    if (op.status != 'PENDING' or op.result.get('duplicate_of') or op.result.get('superseded_by')
            or op.sent_at is not None or op.result.get('write_uncertain')):
        return
    from .stage_retry import tracked_reads
    with tracked_reads(db, remote, op):
        return _update_operation(db, op, remote)


def _update_operation(db, op, remote):
    from .executor import check_guard, failed, succeeded
    from .automation import retry_allows, settle_previous_writes, write_intent
    if op.status != 'PENDING' or op.result.get('duplicate_of') or not retry_allows(db, op):
        return
    local = db.get(Document, op.document_ref_id)
    if local is None:
        failed(op, AppError('TARGET_NOT_FOUND', '元数据文档关联不存在'))
        db.commit()
        return
    key = f'document:{local.instance_id}:{local.dataset_id}:{local.document_id}'
    db.commit()
    with resource_locks(db, [key]):
        db.refresh(op)
        local = db.get(Document, op.document_ref_id, populate_existing=True)
        force = op.input_data.get('force_metadata_overwrite') is True and op.result.get('force_authorized') is True
        if (op.status != 'PENDING' or op.result.get('duplicate_of') or op.result.get('superseded_by')
                or op.sent_at is not None or op.result.get('write_uncertain') or not retry_allows(db, op)):
            return
        if op.input_data.get('preview') and not op.result.get('valid') and not force:
            failed(op, AppError('INVALID_METADATA_PREVIEW', '预览拒绝的源行不能恢复为写入操作'))
            db.commit()
            return
        if local is None:
            failed(op, AppError('TARGET_NOT_FOUND', '元数据文档关联不存在'))
            db.commit()
            return
        # Keep revocation, recovery, version checking and the write receipt under one document lock.
        local.ready_to_parse = False
        op.result = {**op.result, 'eligibility_revoked_at': now().isoformat()}
        db.commit()
        try:
            check_guard(db)
            from .metadata_isolation import assert_metadata_target_available
            assert_metadata_target_available(db, local.instance_id, local.dataset_id, local.document_id)
            from .models import Run
            try:
                if not force:
                    settle_previous_writes(db, db.get(Run, op.run_id), remote, 'metadata', document=local)
            finally:
                # Recovering an earlier write may restore eligibility before this update is validated.
                local.ready_to_parse = False
                op.result = {**op.result, 'eligibility_revoked_at': now().isoformat()}
                db.commit()
            if not force and local.metadata_source == op.input_data.get('metadata_source') and version_is_older(op.input_data.get('source_version'), local.metadata_version):
                raise AppError('STALE_SOURCE_VERSION', '较旧源版本不能覆盖同源已同步的新版本', 409)
            new_document = first_write_proven(db, op) if not force else False
            op.result = {**op.result, 'requires_metadata_overwrite': False, 'old_metadata_unconfirmed': False}
            try:
                document = remote.get_document(local.dataset_id, local.document_id)
            except Exception as error:
                if (not force and not new_document and not getattr(error, 'request_rejected', False)
                        and getattr(error, 'code', None) not in {'TARGET_NOT_FOUND', 'INVALID_DOCUMENT_ID'}):
                    op.result = {**op.result, 'old_metadata_unconfirmed': True, 'metadata_read_verified': False}
                raise
            if not document or document.get('document_id') != local.document_id:
                raise AppError('TARGET_NOT_FOUND', '确认后文档目标已失效')
            values = {key: value for key, value in op.input_data['values'].items()
                      if value is not None and not (isinstance(value, str) and not value.strip())}
            try:
                safe_old_metadata(values, True)
            except AppError:
                raise AppError('INVALID_METADATA', '本次冻结映射含不能保真写入的元数据值') from None
            if force:
                op.input_data = {**op.input_data, 'merged_metadata': values}
                op.result = {**op.result, 'mode': 'force_metadata_overwrite', 'metadata_read_verified': False,
                             'metadata_mode': 'force_metadata_overwrite', 'old_metadata_unconfirmed': False,
                             'requires_metadata_overwrite': False}
                with write_intent(db, remote, [op]):
                    remote.overwrite_metadata(local.dataset_id, local.document_id, values)
                actual, readback_verified = remote.read_metadata(local.dataset_id, local.document_id)
                if not readback_verified or not metadata_contains(actual, values):
                    raise AppError('METADATA_READBACK_MISMATCH', '强制覆盖后元数据未完整确认，保留已发送状态')
                mark_metadata_success(db, op)
                succeeded(op, {'force_readback_verified': True, 'verified': True})
                db.commit()
                return
            try:
                raw = document.get('_raw')
                if isinstance(raw, dict):
                    old = raw.get('meta_fields')
                    verified = 'meta_fields' in raw and (old is None or isinstance(old, dict))
                    old = {} if old is None or not isinstance(old, dict) else old
                else:
                    old, verified = remote.read_metadata(local.dataset_id, local.document_id)
            except Exception:
                if not new_document:
                    op.result = {**op.result, 'old_metadata_unconfirmed': True, 'metadata_read_verified': False}
                    raise
                old, verified = {}, False
            op.result = {**op.result, 'metadata_read_verified': verified}
            if not verified and not new_document:
                op.result = {**op.result, 'old_metadata_unconfirmed': True}
                raise AppError('METADATA_UNVERIFIED', '旧值未能确认，等待自动读取重试')
            if verified:
                safe_old_metadata(old, True)
            initial = not old and (verified or new_document)
            if initial:
                op.input_data = {**op.input_data, 'merged_metadata': values}
                op.result = {**op.result, 'metadata_mode': 'initial', 'initial_write_proven': new_document,
                             'old_metadata_state': 'empty' if verified else 'unconfirmed'}
                if not values and not verified:
                    raise AppError('INVALID_METADATA', '首次元数据写入没有有效映射值，不能确认元数据完成')
                if values:
                    with write_intent(db, remote, [op]):
                        remote.initialize_metadata(local.dataset_id, local.document_id, values)
                mark_metadata_success(db, op)
                succeeded(op, {'verified': True, 'skipped': not values})
                db.commit()
                return
            op.result = {**op.result, 'metadata_mode': 'merge', 'old_metadata_state': 'nonempty'}
            merged = {**old, **values}
            op.input_data = {**op.input_data, 'merged_metadata': merged}
            if metadata_equal(merged, old):
                mark_metadata_success(db, op)
                succeeded(op, {'skipped': True, 'reason': 'METADATA_UNCHANGED', 'metadata_read_verified': True})
            else:
                with write_intent(db, remote, [op]):
                    remote.update_metadata(local.dataset_id, local.document_id, merged)
                actual, verified = remote.read_metadata(local.dataset_id, local.document_id)
                if not verified or not metadata_equal(actual, merged):
                    raise AppError('METADATA_READBACK_MISMATCH', '写入后元数据回读不一致，须只读核对')
                mark_metadata_success(db, op)
                succeeded(op, {'metadata_read_verified': True, 'verified': True})
        except Exception as error:
            failed(op, error, uncertain=op.sent_at is not None)
            if getattr(error, 'code', None) == 'METADATA_TARGET_ISOLATED':
                op.result = {**op.result, 'requires_metadata_overwrite': False, 'old_metadata_unconfirmed': False}
            if not force and op.result.get('metadata_mode') == 'initial' and op.sent_at is not None:
                op.status = 'FAILED'
                op.result = {**op.result, 'write_uncertain': bool(op.result.get('write_uncertain')),
                             'requires_metadata_overwrite': False}
            elif not force and getattr(error, 'code', None) == 'UNSAFE_OLD_METADATA':
                op.status = 'FAILED'
                op.result = {**op.result, 'requires_metadata_overwrite': True, 'old_metadata_unconfirmed': False}
            elif not force and op.result.get('old_metadata_unconfirmed'):
                op.status = 'FAILED'
                op.result = {**op.result, 'requires_metadata_overwrite': False}
        db.commit()


def confirm_metadata_preview(db, run):
    from .executor import check_guard, current_ops
    ops = [op for op in current_ops(db, run) if op.step == 'metadata' and not op.input_data.get('source_scan') and op.result.get('valid')
           and not op.result.get('duplicate_of') and op.document_ref_id]
    targets = [db.get(Document, op.document_ref_id) for op in ops]
    keys = [f'document:{item.instance_id}:{item.dataset_id}:{item.document_id}' for item in targets if item]
    db.commit()
    with resource_locks(db, keys):
        check_guard(db)
        for op in ops:
            db.refresh(op)
            if op.step == 'metadata' and op.result.get('valid') and not op.result.get('duplicate_of') and op.document_ref_id:
                document = db.get(Document, op.document_ref_id, populate_existing=True)
                if document:
                    document.ready_to_parse = False
                    op.result = {**op.result, 'eligibility_revoked_at': now().isoformat()}
        run.input_snapshot = {**run.input_snapshot, 'phase': 'execute'}
        run.status = 'RUNNING'
        db.commit()


def register_file_metadata(db, run, file, from_source_page=False, documents=None):
    from .executor import operation
    ops = []
    if documents is None:
        documents = db.scalars(select(Document).where(Document.file_id == file.id, Document.instance_id == run.instance_id)
                               .execution_options(populate_existing=True))
    for document in documents:
        data = {'values': file.metadata_values, 'source_values': file.source_values,
                'source_version': file.source_version, 'metadata_source': 'workflow:' + str(file.workflow_id or file.import_run_id)}
        op = operation(db, run, 'metadata', file=file, document=document, input_data=data)
        if from_source_page and op.input_data.get('source_version') != data['source_version']:
            if op.status != 'PENDING' or op.sent_at is not None:
                raise AppError('SOURCE_METADATA_UNRESOLVED', '源版本已更新，但已有元数据尝试已开始；先核对，源页游标未推进', 409)
            replacement = Operation(run_id=run.id, file_id=file.id, document_ref_id=document.id,
                dataset_id=document.dataset_id, document_id=document.document_id, step='metadata',
                attempt=op.attempt + 1, input_data=data)
            db.add(replacement)
            db.flush()
            op.result = {**op.result, 'superseded_by': replacement.id}
            op = replacement
        if op.status == 'PENDING' and not op.result.get('duplicate_of'):
            document.ready_to_parse = False
            op.result = {**op.result, 'eligibility_revoked_at': now().isoformat()}
        ops.append(op)
    return ops


def _execute_metadata_owner(db, run, identifier, remote):
    from .automation import automatic, recover_writes
    op = db.get(Operation, identifier)
    if op is None or op.result.get('duplicate_of'):
        return
    update_operation(db, op, remote)
    if automatic(run):
        recover_writes(db, run, remote, [op])


def execute_metadata(db, run, remote, settings, finalize=True):
    from .executor import current_ops, finish_run, succeeded
    ops = [op for op in current_ops(db, run) if op.step == 'metadata' and not op.input_data.get('source_scan')]
    owners = [op.id for op in ops if not op.result.get('duplicate_of')]
    if parallel_items(db, run, settings, owners, _execute_metadata_owner) is None:
        for identifier in owners:
            _execute_metadata_owner(db, run, identifier, remote)
    ops = [op for op in current_ops(db, run) if op.step == 'metadata' and not op.input_data.get('source_scan')]
    for op in ops:
        if not op.result.get('duplicate_of'):
            resolve_duplicates(db, run, op)
    for op in ops:
        if op.result.get('duplicate_of') and op.status == 'PENDING':
            owner = db.get(Operation, op.result['duplicate_of'])
            if owner.status == 'SUCCEEDED':
                succeeded(op, {'skipped': True, 'reason': 'DUPLICATE_IDENTICAL_TARGET'})
            else:
                op.status, op.error = owner.status, owner.error
                op.sent_at = owner.sent_at
            db.commit()
    if finalize:
        finish_run(db, run)


def file_metadata_step(db, run, files, remote, settings):
    from .executor import failed, operation
    for file in files:
        documents = list(db.scalars(select(Document).where(Document.file_id == file.id,
                                                            Document.instance_id == run.instance_id)))
        keys = [f'document:{item.instance_id}:{item.dataset_id}:{item.document_id}' for item in documents]
        db.commit()
        with resource_locks(db, keys):
            db.refresh(file)
            documents = [db.get(Document, item.id, populate_existing=True) for item in documents]
            documents = [item for item in documents if item and item.file_id == file.id]
            ops = register_file_metadata(db, run, file, documents=documents)
            if not ops:
                failed(operation(db, run, 'metadata', file=file), AppError('TARGET_NOT_FOUND', '文件没有已核实的目标文档'))
                db.commit()
            db.commit()
        for op in ops:
            update_operation(db, op, remote)
