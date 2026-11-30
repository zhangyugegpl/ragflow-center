import hashlib
import json
import os
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from fastapi import APIRouter, Depends, File as Upload, Form, Query, Request, UploadFile
from sqlalchemy import select

from app.core import ACTIVE_RUNS, AppError, BUSINESS_OPERATIONS, CURRENT_BUSINESS_OPERATIONS, public_value
from app.db import advisory_lock, engine_for
from app.metadata import metadata_equal
from app.models import Document, File, Operation, Run, Workflow, new_id, now
from app.schemas import AnalysisWrite, MetadataInput, MetadataSQL, OperationRetry, OperationSelection
from .common import accepted, allowed_actions, busy, connection, database, file_json, get, metadata_overwrite_allowed, operation_json, paginate, queue, receipt, remote, retry_allowed, run_json, validate_datasets
from .validation import invalid, metadata_mapping, parameters, source_sql, timezone

router = APIRouter()


@router.get('/runs')
def runs(page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100), instance_id: str | None = None, workflow_id: str | None = None, kind: str | None = None, status: str | None = None, db=Depends(database, scope='function')):
    from ..run_control import visible_query
    query = select(Run).order_by(Run.created_at.desc(), Run.id)
    for field, value in [('instance_id', instance_id), ('workflow_id', workflow_id), ('kind', kind)]:
        if value:
            query = query.where(getattr(Run, field) == value)
    return paginate(db, visible_query(query, status), lambda run: run_json(db, run), page, page_size)


class RunControlWrite(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['pause', 'start', 'stop']


def control_run(db, id, action, request):
    from ..run_control import change, state
    # Separate from the execution lock: publish a request while the worker owns that lock.
    with advisory_lock(db.get_bind(), 'run-control:' + id) as (locked, _):
        if not locked:
            raise AppError('RUN_CONTROL_BUSY', '另一个运行控制请求正在处理，请稍后刷新', 409)
        def create():
            run = db.scalar(select(Run).where(Run.id == id).with_for_update().execution_options(populate_existing=True))
            if run is None:
                get(db, Run, id)
            if not (action == 'delete' and state(db, id).get('deleted_at')):
                with advisory_lock(db.get_bind(), 'run:' + id) as (idle, _):
                    change(db, run, action, idle, commit=False)
            return {**run_json(db, run, detail=True), 'run_id': id}, 200
        if request.headers.get('Idempotency-Key'):
            return receipt(request, db, {'action': action}, create)
        body, _ = create()
        db.commit()
        return body


@router.post('/runs/{id}/control')
def run_control(id: str, body: RunControlWrite, request: Request, db=Depends(database, scope='function')):
    return control_run(db, id, body.action, request)


@router.delete('/runs/{id}')
def delete_run(id: str, request: Request, db=Depends(database, scope='function')):
    return control_run(db, id, 'delete', request)


@router.get('/runs/{id}')
def read_run(id: str, db=Depends(database, scope='function')):
    return run_json(db, get(db, Run, id), detail=True)


@router.get('/runs/{id}/operations')
def operations(id: str, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100), step: str | None = None, status: str | None = None, file_id: str | None = None, document_id: str | None = None, include_history: bool = False, db=Depends(database, scope='function')):
    get(db, Run, id)
    query = select(Operation).where(Operation.run_id == id,
        BUSINESS_OPERATIONS if include_history else CURRENT_BUSINESS_OPERATIONS).order_by(Operation.created_at, Operation.id)
    for field, value in [('step', step), ('status', status), ('file_id', file_id), ('document_id', document_id)]:
        if value:
            query = query.where(getattr(Operation, field) == value)
    return paginate(db, query, lambda op: operation_json(db, op), page, page_size)


@router.get('/files')
def files(page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100), instance_id: str | None = None, workflow_id: str | None = None, import_run_id: str | None = None, receive_status: str | None = None, db=Depends(database, scope='function')):
    query = select(File).order_by(File.created_at.desc(), File.id)
    for field, value in [('instance_id', instance_id), ('workflow_id', workflow_id), ('import_run_id', import_run_id), ('receive_status', receive_status)]:
        if value:
            query = query.where(getattr(File, field) == value)
    return paginate(db, query, lambda file: file_json(db, file), page, page_size)


@router.get('/files/{id}')
def read_file(id: str, db=Depends(database, scope='function')):
    return file_json(db, get(db, File, id))


def selected_operations(db, run, identifiers):
    result = []
    for identifier in identifiers:
        op = get(db, Operation, identifier)
        if op.run_id != run.id or op.step in {'_request', '_run_control'}:
            raise AppError('NOT_FOUND', '操作不属于本次运行', 404)
        result.append(op)
    return result


def metadata_overwrite_owner(db, op, run):
    owner_id = op.result.get('duplicate_of')
    if owner_id:
        if (op.run_id != run.id or op.step != 'metadata' or op.status not in {'UNKNOWN', 'FAILED', 'PENDING'}
                or op.result.get('superseded_by')):
            return None
        op = db.get(Operation, owner_id)
    return op if op is not None and metadata_overwrite_allowed(db, op, run) else None


@router.post('/runs/{id}/retry', status_code=202)
def retry(id: str, body: OperationRetry, request: Request, db=Depends(database, scope='function')):
    if body.force_metadata_overwrite and not body.confirm_metadata_overwrite:
        invalid('强制覆盖元数据必须明确确认会写入本次冻结映射字段并覆盖同名旧值')
    if body.all_matching == (body.operation_ids is not None):
        invalid('operation_ids 与 all_matching 必须且只能指定一种')
    if body.operation_ids is not None and any(body.filters.model_dump().values()):
        invalid('指定操作 ID 时不能同时指定筛选条件')

    def create():
        original = get(db, Run, id)
        if not original.workflow_id or original.kind not in {'WORKFLOW', 'IMPORT', 'METADATA'}:
            raise AppError('RETRY_NOT_ALLOWED', '仅工作流运行支持在原记录中重试', 409)
        get(db, Workflow, original.workflow_id)
        run = db.scalar(select(Run).where(Run.id == id).with_for_update().execution_options(populate_existing=True))
        if run.status not in {'FAILED', 'PARTIAL_FAILED', 'NEEDS_REVIEW'}:
            raise AppError('RETRY_NOT_ALLOWED', '运行仍在执行或没有失败步骤', 409)
        from ..run_control import state
        if state(db, id).get('deleted_at'):
            raise AppError('RETRY_NOT_ALLOWED', '已删除的运行仅保留审计，不能恢复执行', 409)
        if db.scalar(select(Run.id).where(Run.workflow_id == run.workflow_id, Run.id != id,
                                         Run.status.in_(ACTIVE_RUNS)).limit(1)):
            raise AppError('WORKFLOW_BUSY', '该工作流已有其他活动运行', 409)
        if body.all_matching:
            query = select(Operation).where(Operation.run_id == id, CURRENT_BUSINESS_OPERATIONS,
                                             Operation.status.in_(['FAILED', 'UNKNOWN', 'PENDING'])).order_by(Operation.created_at, Operation.id)
            for field, value in body.filters.model_dump().items():
                if value:
                    query = query.where(getattr(Operation, field) == value)
            if body.force_metadata_overwrite:
                owners = [metadata_overwrite_owner(db, op, run) for op in db.scalars(query)]
                ops = list({op.id: op for op in owners if op is not None}.values())
            else:
                ops = [op for op in db.scalars(query) if retry_allowed(db, op, run)]
        else:
            ops = selected_operations(db, run, body.operation_ids)
            if body.force_metadata_overwrite:
                owners = [metadata_overwrite_owner(db, op, run) for op in ops]
                if any(op is None for op in owners):
                    raise AppError('METADATA_OVERWRITE_NOT_ALLOWED', '所选操作不是当前运行可覆盖的已定位元数据目标', 409)
                ops = list({op.id: op for op in owners}.values())
            elif any(not retry_allowed(db, op, run) for op in ops):
                raise AppError('RETRY_NOT_ALLOWED', '所选操作已成功、已被替代或不适用于重试', 409)
        if not ops:
            raise AppError('NOTHING_TO_RETRY', '当前筛选范围没有可重试的失败项', 409)
        if body.force_metadata_overwrite:
            owners_by_document = {}
            for op in ops:
                owners = owners_by_document.setdefault(op.document_ref_id, [])
                if owners and not metadata_equal(owners[0].input_data['values'], op.input_data['values']):
                    raise AppError('DUPLICATE_TARGET_CONFLICT', '同一文档的冻结元数据值冲突，不能批量强制覆盖', 409)
                owners.append(op)
        # Duplicate preview rows share one write owner; retry that dependency once.
        if not body.force_metadata_overwrite:
            selected_ids = {op.id for op in ops}
            for op in list(ops):
                owner_id = op.result.get('duplicate_of') if op.step == 'metadata' else None
                if not owner_id or owner_id in selected_ids:
                    continue
                owner = db.get(Operation, owner_id)
                if owner is None or owner.run_id != run.id or owner.step != 'metadata' or owner.result.get('duplicate_of'):
                    raise AppError('RETRY_NOT_ALLOWED', '重复元数据行缺少有效的原写入操作', 409)
                if owner.status != 'SUCCEEDED':
                    if not retry_allowed(db, owner, run):
                        raise AppError('RETRY_NOT_ALLOWED', '重复元数据行的原写入操作当前不可重试', 409)
                    ops.append(owner)
                    selected_ids.add(owner.id)
        inputs = {key: value for key, value in run.input_snapshot.items()
                  if key not in {'retry_prepared_operation_ids', 'stage_retry_limit'}}
        if body.stage_retry_limit is not None:
            inputs['stage_retry_limit'] = body.stage_retry_limit
        if body.force_metadata_overwrite:
            replacements = {}
            identifiers = []
            for owners in owners_by_document.values():
                op = owners[0]
                attempt = Operation(id=new_id(), run_id=run.id, file_id=op.file_id, document_ref_id=op.document_ref_id,
                                    dataset_id=op.dataset_id, document_id=op.document_id, step='metadata', status='PENDING',
                                    attempt=max(owner.attempt for owner in owners) + 1,
                                    input_data={**deepcopy(op.input_data), 'force_metadata_overwrite': True},
                                    result={'force_authorized': True})
                db.add(attempt)
                identifiers.append(attempt.id)
                for owner in owners:
                    replacements[owner.id] = attempt.id
                    owner.result = {**owner.result, 'superseded_by': attempt.id}
            duplicates = db.scalars(select(Operation).where(Operation.run_id == run.id, Operation.step == 'metadata',
                                     Operation.result['duplicate_of'].as_string().is_not(None)))
            for op in duplicates:
                if op.result.get('duplicate_of') in replacements and not op.result.get('superseded_by'):
                    op.result = {**op.result, 'superseded_by': replacements[op.result['duplicate_of']]}
            inputs.update(retry_operation_ids=identifiers, force_metadata_operation_ids=identifiers)
            if run.kind == 'METADATA' or run.config_snapshot.get('source', {}).get('type') in {'metadata_sql', 'metadata_csv'}:
                inputs['phase'] = 'execute'
            run.input_snapshot = inputs
        else:
            run.input_snapshot = {**inputs, 'retry_operation_ids': [op.id for op in ops]}
        run.notification_cycle = (run.notification_cycle or 1) + 1
        run.status, run.finished_at, run.error = 'QUEUED', None, None
        return accepted(run), 202

    payload = body.model_dump()
    if body.stage_retry_limit is None:
        payload.pop('stage_retry_limit')
    if not body.force_metadata_overwrite:
        # Preserve the existing normal-retry idempotency fingerprint after adding optional flags.
        payload.pop('force_metadata_overwrite')
        payload.pop('confirm_metadata_overwrite')
    return receipt(request, db, payload, create)


@router.post('/runs/{id}/resume', status_code=202)
def resume(id: str, body: OperationSelection, request: Request, db=Depends(database, scope='function')):
    def create():
        run = get(db, Run, id)
        from ..run_control import state
        if run.status in {'RUNNING', 'QUEUED', 'RECEIVING', 'AWAITING_CONFIRMATION', 'STOPPED'} or state(db, id).get('deleted_at'):
            raise AppError('UNSAFE_RESUME', '当前运行不可通过失败项恢复，请使用运行控制入口', 409)
        if run.workflow_id:
            workflow = db.scalar(select(Workflow).where(Workflow.id == run.workflow_id).with_for_update()
                                 .execution_options(populate_existing=True))
            if workflow is None or workflow.config.get('deleted_at'):
                raise AppError('UNSAFE_RESUME', '已删除工作流的历史运行不能恢复', 409)
        run = db.scalar(select(Run).where(Run.id == id).with_for_update().execution_options(populate_existing=True))
        ops = selected_operations(db, run, body.operation_ids)
        if any('resume' not in allowed_actions(db, op, run) or op.result.get('superseded_by') for op in ops):
            raise AppError('UNSAFE_RESUME', '所选操作不能安全重试，请先核对或检查前置状态', 409)
        if run.workflow_id and db.scalar(select(Run.id).where(Run.workflow_id == run.workflow_id, Run.id != run.id, Run.status.in_(ACTIVE_RUNS)).limit(1)):
            raise AppError('WORKFLOW_BUSY', '该工作流已有其他活动运行', 409)
        for op in ops:
            if op.step == 'map' and op.file_id:
                item = get(db, File, op.file_id)
                if item.remote_file_id:
                    client = remote(db, run.instance_id, request.app.state.settings)
                    from .common import all_remote
                    known = next((row for row in all_remote(client, 'files', folder_id=item.folder_id) if row['id'] == item.remote_file_id), None)
                    if not known or not known.get('association_verified') or known.get('associations'):
                        raise AppError('UNSAFE_RESUME', '首次映射关联不为空或无法核实，禁止重放', 409)
            attempt = Operation(id=new_id(), run_id=run.id, file_id=op.file_id, document_ref_id=op.document_ref_id,
                                dataset_id=op.dataset_id, document_id=op.document_id, step=op.step, status='PENDING',
                                attempt=op.attempt + 1, input_data=deepcopy(op.input_data), result=deepcopy(op.result))
            db.add(attempt)
            op.result = {**op.result, 'superseded_by': attempt.id}
        run.notification_cycle = (run.notification_cycle or 1) + 1
        run.status, run.finished_at, run.error = 'QUEUED', None, None
        return accepted(run), 202
    return receipt(request, db, body.model_dump(), create)


@router.post('/runs/{id}/reconcile', status_code=202)
def reconcile(id: str, body: OperationSelection, request: Request, db=Depends(database, scope='function')):
    def create():
        original = get(db, Run, id)
        if original.config_snapshot.get('execution_mode') == 'automatic' and original.status != 'STOPPED':
            raise AppError('AUTOMATIC_WORKFLOW', '此工作流由后台自动处理，请在原运行记录中重试失败项', 409)
        ops = selected_operations(db, original, body.operation_ids)
        if any('reconcile' not in allowed_actions(db, op, original) for op in ops):
            raise AppError('RECONCILE_NOT_ALLOWED', '仅待核对的远端操作可执行核对', 409)
        run = queue(db, 'RECONCILE', original.instance_id, config=original.config_snapshot,
                    inputs={'operation_ids': body.operation_ids, 'source_run_id': id})
        return accepted(run), 202
    return receipt(request, db, body.model_dump(), create)


async def empty_body(request):
    if (await request.body()).strip():
        invalid('本接口不接受请求正文')


@router.post('/runs/{id}/discard')
async def discard(id: str, request: Request, db=Depends(database, scope='function')):
    await empty_body(request)
    run = get(db, Run, id)
    if run.status == 'SKIPPED' and run.error and run.error.get('code') == 'INPUT_DISCARDED':
        return accepted(run)
    if run.status not in {'RECEIVING', 'AWAITING_CONFIRMATION'} or run.kind not in {'IMPORT', 'METADATA'} or db.scalar(select(Operation.id).where(Operation.run_id == run.id, Operation.sent_at.is_not(None), BUSINESS_OPERATIONS).limit(1)):
        raise AppError('RUN_NOT_DISCARDABLE', '此运行已提交或不处于可放弃的输入状态', 409)
    if run.kind == 'IMPORT':
        from .imports import discard_import
        return discard_import(db, run, request.app.state.settings)
    run.status, run.finished_at = 'SKIPPED', now()
    run.error = {'code': 'INPUT_DISCARDED', 'message': '用户已放弃尚未执行的输入'}
    return accepted(run)


def metadata_config(db, body, settings, source_type):
    metadata_mapping(body.mapping)
    timezone(body.timezone)
    validate_datasets(remote(db, body.instance_id, settings), body.dataset_ids)
    if len(body.dataset_ids) != len(set(body.dataset_ids)):
        invalid('知识库范围不能重复')
    steps = ['metadata', 'parse_ready']
    execution = {}
    if body.workflow_id:
        workflow = get(db, Workflow, body.workflow_id)
        config, source = workflow.config, workflow.config['source']
        if source['type'] != 'metadata_' + source_type or config['instance_id'] != body.instance_id or set(config['dataset_ids']) != set(body.dataset_ids) or source['mapping'] != body.mapping or source.get('timezone', 'Asia/Shanghai') != body.timezone:
            invalid('预览输入与已保存工作流配置不一致')
        if source_type == 'sql' and any(getattr(body, key) != source.get(key, {}) for key in ['connection_id', 'sql', 'parameters']):
            invalid('SQL 预览输入与已保存工作流配置不一致')
        steps = config['steps']
        execution['stage_retry_limit'] = config.get('stage_retry_limit', 0)
        if config.get('execution_mode') == 'automatic':
            execution['execution_mode'] = 'automatic'
        workflow.identity_locked = True
    return {'instance_id': body.instance_id, 'dataset_ids': body.dataset_ids, 'mapping': body.mapping,
            'timezone': body.timezone, 'steps': steps, **execution}


@router.post('/metadata/previews/sql', status_code=202)
def preview_metadata_sql(body: MetadataSQL, request: Request, db=Depends(database, scope='function')):
    def create():
        config = metadata_config(db, body, request.app.state.settings, 'sql')
        source = connection(db, body.connection_id)
        if source.type not in {'mysql', 'postgresql', 'gaussdb'}:
            invalid('SQL 来源必须为数据库连接')
        source_sql(body.model_dump(), source.type)
        run = queue(db, 'METADATA', body.instance_id, body.workflow_id, config,
                    {'phase': 'preview', 'source_type': 'sql', 'connection_id': body.connection_id,
                     'sql': body.sql, 'parameters': body.parameters})
        return accepted(run), 202
    return receipt(request, db, body.model_dump(), create)


@router.post('/metadata/previews/csv', status_code=202)
async def preview_metadata_csv(request: Request, file: UploadFile = Upload(...), config: str = Form(...), db=Depends(database, scope='function')):
    settings = request.app.state.settings
    try:
        body = MetadataInput.model_validate_json(config)
    except ValueError:
        invalid('config 必须为合法的元数据配置 JSON 字符串')
    temporary = None
    saved = False
    try:
        location = settings.data_dir / 'metadata'
        location.mkdir(parents=True, exist_ok=True)
        size, digest = 0, hashlib.sha256()
        with tempfile.NamedTemporaryFile(dir=location, suffix='.csv', delete=False) as output:
            temporary = Path(output.name)
            while chunk := await file.read(64 * 1024):
                size += len(chunk)
                if size > settings.max_csv_bytes:
                    raise AppError('INPUT_TOO_LARGE', 'CSV 超过部署限额，请拆分后上传', 413)
                output.write(chunk)
                digest.update(chunk)
            output.flush()
            os.fsync(output.fileno())
        def create():
            nonlocal saved
            frozen = metadata_config(db, body, settings, 'csv')
            run = queue(db, 'METADATA', body.instance_id, body.workflow_id, frozen,
                        {'phase': 'preview', 'source_type': 'csv', 'csv_path': temporary.relative_to(settings.data_dir).as_posix(),
                         'csv_checksum': digest.hexdigest()})
            saved = True
            return accepted(run), 202
        return receipt(request, db, {'config': body.model_dump(), 'csv_checksum': digest.hexdigest()}, create)
    finally:
        if temporary is not None and not saved:
            temporary.unlink(missing_ok=True)
        await file.close()


@router.post('/metadata/previews/{run_id}/execute', status_code=202)
async def execute_metadata(run_id: str, request: Request, db=Depends(database, scope='function')):
    await empty_body(request)
    settings = request.app.state.settings
    def create():
        run = get(db, Run, run_id)
        if run.kind != 'METADATA':
            raise AppError('NOT_FOUND', '元数据预览不存在', 404)
        if run.input_snapshot.get('phase') == 'execute':
            return accepted(run), 202
        if run.status != 'AWAITING_CONFIRMATION':
            raise AppError('PREVIEW_NOT_READY', '预览尚未完成或已放弃', 409)
        if run.result.get('preview_summary', {}).get('target_count', 0) <= 0:
            raise AppError('NO_VALID_TARGETS', '没有可执行的有效目标', 409)
        ops = db.scalars(select(Operation).where(Operation.run_id == run.id, Operation.step == 'metadata')).all()
        for op in ops:
            if op.result.get('valid') and not op.result.get('duplicate_of') and op.document_ref_id:
                get(db, Document, op.document_ref_id).ready_to_parse = False
        run.input_snapshot = {**run.input_snapshot, 'phase': 'execute'}
        run.status, run.error, run.finished_at = 'QUEUED', None, None
        return accepted(run), 202
    run = get(db, Run, run_id)
    with advisory_lock(engine_for(settings.database_url), 'instance:' + str(run.instance_id)) as (locked, _):
        if not locked:
            raise AppError('INSTANCE_BUSY', '实例正在处理其他写操作，请稍后确认', 409)
        return receipt(request, db, {}, create)


@router.post('/analyses', status_code=202)
def analyses(body: AnalysisWrite, request: Request, db=Depends(database, scope='function')):
    def create():
        connection(db, body.model_connection_id, 'model')
        client = remote(db, body.instance_id, request.app.state.settings)
        validate_datasets(client, [target.dataset_id for target in body.documents])
        documents = [target.model_dump() for target in body.documents]
        if len({(row['dataset_id'], row['document_id']) for row in documents}) != len(documents):
            invalid('文档不能重复')
        for target in documents:
            found = client.documents(target['dataset_id'], document_id=target['document_id'])['items']
            item = next((item for item in found if item.get('document_id', item.get('id')) == target['document_id']), None)
            if item is None:
                raise AppError('TARGET_NOT_FOUND', '文档不属于所选实例和知识库', 404)
            if item['parse_status'] != 'FAIL':
                invalid('仅允许分析当前解析失败文档')
        run = queue(db, 'ANALYSIS', body.instance_id, config={'model_connection_id': body.model_connection_id},
                    inputs={'documents': documents, 'model_connection_id': body.model_connection_id})
        return accepted(run), 202
    return receipt(request, db, body.model_dump(), create)
