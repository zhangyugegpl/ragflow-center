from copy import deepcopy
from datetime import datetime
import re

from croniter import croniter
from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import or_, select, text

from app.core import AppError, connection_data, decrypt_secrets, encrypt_secrets, public_value, redact, workflow_file
from app.integrations.model import test_model
from app.integrations.common import transport_config
from app.integrations.sources import source_preview, test_source
from app.models import Connection, Document, File, NotificationTask, Operation, ParsePolicy, ParseSession, ParseWakeup, Run, Workflow, now
from app.schemas import ConnectionPatch, ConnectionWrite, ParsePolicyWrite, SQLPreview, WorkflowPatch, WorkflowRun, WorkflowWrite
from .common import accepted, busy, connection, connection_json, database, get, paginate, queue, receipt, remote, validate_datasets, validate_folder, validate_workflow, workflow_json
from .validation import connection_config, identifiers, invalid, parameters, timestamp, timezone

router = APIRouter()


def lock_default_instance(db):
    # Serialize before reading connection config, including edits that retain an existing default.
    if db.get_bind().dialect.name == 'postgresql':
        db.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': 1876374282})


def set_default_connection(db, item):
    if item.type == 'ragflow' and item.config.get('is_default') is True:
        for other in db.scalars(select(Connection).where(Connection.type == 'ragflow', Connection.id != item.id)):
            if other.config.get('is_default'):
                other.config = {**other.config, 'is_default': False}


@router.get('/connections')
def connections(request: Request, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100), type: str | None = None, db=Depends(database, scope='function')):
    query = select(Connection).order_by(Connection.updated_at.desc(), Connection.id)
    if type:
        query = query.where(Connection.type == type)
    return paginate(db, query, lambda item: connection_json(item, request.app.state.settings), page, page_size)


@router.post('/connections', status_code=201)
def create_connection(body: ConnectionWrite, request: Request, db=Depends(database, scope='function')):
    lock_default_instance(db)
    config = transport_config(body.type, body.config, request.app.state.settings, new=True)
    if body.type == 'model':
        config.setdefault('timeout_seconds', 60)
    connection_config(body.type, config, body.secrets, request.app.state.settings)
    item = Connection(name=body.name, type=body.type, config=config,
                      secrets_encrypted=encrypt_secrets(body.secrets, request.app.state.settings))
    db.add(item)
    db.flush()
    set_default_connection(db, item)
    db.flush()
    return connection_json(item, request.app.state.settings)


@router.get('/connections/{id}')
def read_connection(id: str, request: Request, db=Depends(database, scope='function')):
    return connection_json(get(db, Connection, id), request.app.state.settings)


@router.patch('/connections/{id}')
def update_connection(id: str, body: ConnectionPatch, request: Request, db=Depends(database, scope='function')):
    lock_default_instance(db)
    item = get(db, Connection, id)
    values = body.model_dump(exclude_unset=True)
    if any(value is None for value in values.values()):
        invalid('修改字段不能为 null')
    if values.get('type', item.type) != item.type:
        invalid('连接类型创建后不能修改')
    config = {**transport_config(item.type, item.config, request.app.state.settings), **values.get('config', {})}
    if item.type == 'ragflow' and config.get('base_url', '').rstrip('/') != item.config.get('base_url', '').rstrip('/'):
        if db.scalar(select(Run.id).where(Run.instance_id == id).limit(1)) or db.scalar(select(File.id).where(File.instance_id == id).limit(1)) or db.scalar(select(Document.id).where(Document.instance_id == id).limit(1)):
            raise AppError('CONNECTION_IDENTITY_LOCKED', '已有处理记录，不能改变实例服务地址，请另建连接', 409)
    if item.type in {'mysql', 'postgresql', 'gaussdb'} and any(config.get(key) != item.config.get(key) for key in ('host', 'port', 'database', 'username')):
        workflow_used = db.scalar(select(Workflow.id).where(Workflow.identity_locked.is_(True),
            Workflow.config['source']['connection_id'].as_string() == id).limit(1))
        run_used = db.scalar(select(Run.id).where(or_(Run.input_snapshot['connection_id'].as_string() == id,
            Run.config_snapshot['source']['connection_id'].as_string() == id)).limit(1))
        if workflow_used or run_used:
            raise AppError('CONNECTION_IDENTITY_LOCKED', '已有处理记录，不能改变源数据库身份，请另建连接', 409)
    secrets = decrypt_secrets(item.secrets_encrypted, request.app.state.settings)
    for key, value in values.get('secrets', {}).items():
        if value:
            secrets[key] = value
    connection_config(item.type, config, secrets, request.app.state.settings)
    item.name = values.get('name', item.name)
    item.config = config
    set_default_connection(db, item)
    item.secrets_encrypted = encrypt_secrets(secrets, request.app.state.settings)
    db.flush()
    return connection_json(item, request.app.state.settings)


def _references_connection(value, identifier):
    if isinstance(value, dict):
        return any((key in {'instance_id', 'connection_id', 'model_connection_id'} and item == identifier)
                   or (key == 'metadata_source' and isinstance(item, str) and item.startswith('sql:' + identifier + ':'))
                   or _references_connection(item, identifier) for key, item in value.items())
    return isinstance(value, list) and any(_references_connection(item, identifier) for item in value)


@router.delete('/connections/{id}')
def delete_connection(id: str, db=Depends(database, scope='function')):
    item = db.scalar(select(Connection).where(Connection.id == id).with_for_update())
    if item is None:
        raise AppError('NOT_FOUND', '资源不存在', 404)
    for task in db.scalars(select(NotificationTask).where(NotificationTask.deleted_at.is_(None))):
        if id in task.config.get('instance_ids', []):
            raise AppError('CONNECTION_IN_USE', '连接被通知任务引用，请先编辑或删除通知任务', 409)
    for model, label in [(Workflow, '工作流'), (Run, '运行记录'), (File, '文件记录'),
                         (Document, '文档记录'), (ParsePolicy, '解析策略'),
                         (ParseSession, '解析会话'), (ParseWakeup, '解析唤醒记录')]:
        if db.scalar(select(model.instance_id).where(model.instance_id == id).limit(1)):
            raise AppError('CONNECTION_IN_USE', f'连接被{label}引用，不能删除', 409)
    for columns, label in [((Workflow.config,), '工作流'),
                           ((Run.config_snapshot, Run.input_snapshot), '运行记录'),
                           ((Operation.input_data, Operation.result), '操作记录')]:
        for row in db.execute(select(*columns)).yield_per(200):
            if any(_references_connection(value, id) for value in row):
                raise AppError('CONNECTION_IN_USE', f'连接被{label}引用，不能删除', 409)
    if db.scalar(select(Document.id).where(Document.metadata_source.startswith('sql:' + id + ':', autoescape=True)).limit(1)):
        raise AppError('CONNECTION_IN_USE', '连接被文档元数据来源引用，不能删除', 409)
    db.delete(item)
    db.flush()
    return {'id': id, 'deleted': True}


@router.post('/connections/{id}/test')
def test_connection(id: str, request: Request, db=Depends(database, scope='function')):
    item = get(db, Connection, id)
    data = connection_data(item, request.app.state.settings)
    data['_settings'] = request.app.state.settings
    try:
        if item.type == 'ragflow':
            result = remote(db, id, request.app.state.settings).test()
        elif item.type == 'model':
            result = test_model(data['config'], data['secrets'], settings=request.app.state.settings)
        else:
            result = test_source(data)
    except AppError as error:
        rejected = error.code in {'RAGFLOW_BUSINESS_ERROR', 'MODEL_OUTPUT_INVALID'} or (
            error.code in {'RAGFLOW_HTTP_ERROR', 'MODEL_HTTP_ERROR'} and re.search(r'HTTP (401|403)\b', error.message))
        if not rejected:
            raise
        result = {'ok': False, 'checks': ['reachable'], 'error': {'code': error.code, 'message': redact(error.message)},
                  'checked_at': now()}
    return public_value(result)


@router.get('/connections/{id}/datasets')
def datasets(id: str, request: Request, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100), name: str | None = None, db=Depends(database, scope='function')):
    return public_value(remote(db, id, request.app.state.settings).datasets(page=page, page_size=page_size, name=name))


@router.get('/connections/{id}/folders')
def folders(id: str, request: Request, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100), parent_id: str | None = None, db=Depends(database, scope='function')):
    client = remote(db, id, request.app.state.settings)
    if parent_id:
        validate_folder(client, parent_id)
    return public_value(client.folders(parent_id=parent_id, page=page, page_size=page_size))


@router.get('/connections/{id}/files')
def remote_files(id: str, request: Request, folder_id: str = Query(..., min_length=1), page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100), name: str | None = None, db=Depends(database, scope='function')):
    client = remote(db, id, request.app.state.settings)
    validate_folder(client, folder_id)
    return public_value(client.files(folder_id=folder_id, page=page, page_size=page_size, name=name))


@router.get('/connections/{id}/documents')
def documents(id: str, request: Request, dataset_id: str = Query(..., min_length=1), page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100), document_id: str | None = None, name: str | None = None, parse_status: str | None = None, db=Depends(database, scope='function')):
    client = remote(db, id, request.app.state.settings)
    validate_datasets(client, [dataset_id])
    if parse_status and parse_status not in {'UNSTART', 'RUNNING', 'SCHEDULE', 'CANCEL', 'DONE', 'FAIL', 'UNKNOWN'}:
        invalid('解析状态非法')
    result = client.documents(dataset_id=dataset_id, page=page, page_size=page_size, document_id=document_id, name=name, parse_status=parse_status)
    for item in result['items']:
        doc_id = item.get('document_id', item.get('id'))
        local = db.scalar(select(Document).where(Document.instance_id == id, Document.dataset_id == dataset_id, Document.document_id == doc_id))
        item.update(instance_id=id, dataset_id=dataset_id, document_id=doc_id, ready_to_parse=local.ready_to_parse if local else None)
    return public_value(result)


@router.post('/sql/preview')
def preview_sql(body: SQLPreview, request: Request, db=Depends(database, scope='function')):
    item = connection(db, body.connection_id)
    if item.type not in {'mysql', 'postgresql', 'gaussdb'}:
        invalid('SQL 来源必须为数据库连接')
    parameters(body.parameters)
    data = connection_data(item, request.app.state.settings)
    data['_settings'] = request.app.state.settings
    if body.time_parameter is not None:
        if body.purpose != 'download':
            invalid('自动时间参数仅适用于 SQL 增量下载')
        return source_preview(data, body.sql, body.parameters, body.mapping, body.purpose, body.limit,
                              time_parameter=body.time_parameter, timezone_name=body.timezone)
    return source_preview(data, body.sql, body.parameters, body.mapping, body.purpose, body.limit)


def next_due(config):
    schedule = config.get('schedule')
    return croniter(schedule['cron'], now().astimezone(timezone(schedule.get('timezone', 'Asia/Shanghai')))).get_next(datetime) if schedule and schedule.get('enabled') else None


@router.get('/workflows')
def workflows(page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100), instance_id: str | None = None, db=Depends(database, scope='function')):
    query = select(Workflow).where(Workflow.config['deleted_at'].as_string().is_(None)).order_by(Workflow.updated_at.desc(), Workflow.id)
    if instance_id:
        query = query.where(Workflow.instance_id == instance_id)
    return paginate(db, query, workflow_json, page, page_size)


@router.post('/workflows', status_code=201)
def create_workflow(body: WorkflowWrite, request: Request, db=Depends(database, scope='function')):
    config = {**body.model_dump(), 'execution_mode': 'automatic'}
    validate_workflow(db, config, request.app.state.settings)
    item = Workflow(name=body.name, instance_id=body.instance_id, config=config, next_due_at=next_due(config))
    db.add(item)
    db.flush()
    return workflow_json(item)


@router.get('/workflows/{id}')
def read_workflow(id: str, db=Depends(database, scope='function')):
    return workflow_json(get(db, Workflow, id))


def identity(config):
    source = config['source']
    timed = source.get('time_parameter')
    mapping = source.get('mapping', {})
    return (config['instance_id'], source['type'], source.get('connection_id'),
            mapping.get('business_key') or None, mapping.get('file_url') if not mapping.get('business_key') else None, timed,
            (mapping.get('updated_at') or None) if source['type'] == 'sql' else None,
            source.get('timezone', 'Asia/Shanghai') if timed else None)


@router.patch('/workflows/{id}')
def update_workflow(id: str, body: WorkflowPatch, request: Request, db=Depends(database, scope='function')):
    item = get(db, Workflow, id)
    changes = body.model_dump(exclude_unset=True)
    if any(value is None for key, value in changes.items() if key not in {'folder', 'schedule'}):
        invalid('修改字段不能为 null')
    config = {**item.config, **changes}
    if (item.identity_locked or db.scalar(select(Run.id).where(Run.workflow_id == id).limit(1))) and identity(config) != identity(item.config):
        raise AppError('WORKFLOW_IDENTITY_LOCKED', '已有处理记录，来源身份、增量方式、时间参数及时间字段不能修改，请另建配置', 409)
    validate_workflow(db, config, request.app.state.settings)
    item.name, item.instance_id, item.config = config['name'], config['instance_id'], config
    item.next_due_at = next_due(config)
    db.flush()
    return workflow_json(item)


@router.post('/workflows/{id}/runs', status_code=202)
def run_workflow(id: str, body: WorkflowRun, request: Request, db=Depends(database, scope='function')):
    values = body.model_dump(exclude_unset=True)
    def create():
        workflow = get(db, Workflow, id)
        config = deepcopy(workflow.config)
        source = config['source']
        if source['type'] == 'metadata_csv' or source['type'] == 'metadata_sql' and config.get('execution_mode') != 'automatic':
            invalid('独立元数据运行必须经过预览确认', 'METADATA_PREVIEW_REQUIRED')
        for key, kind in [('file_ids', 'local_files'), ('remote_file_ids', 'ragflow_files')]:
            if key in values:
                if source['type'] != kind:
                    invalid('运行输入与来源类型不符')
                identifiers(values[key], key)
                source[key] = values[key]
        if 'start_at_override' in values:
            if source['type'] != 'sql':
                invalid('补数起始时间只适用于 SQL 下载')
            if not source.get('time_parameter') and not source.get('mapping', {}).get('updated_at'):
                invalid('未配置时间参数或更新时间列时，不能指定补数起点')
            timestamp(values['start_at_override'], source.get('timezone', 'Asia/Shanghai'))
        validate_workflow(db, config, request.app.state.settings, running=True)
        inputs = deepcopy(values)
        if source['type'] == 'local_files':
            inputs['file_ids'] = [workflow_file(db, get(db, File, file_id), id, workflow.instance_id).id
                                  for file_id in source.get('file_ids', [])]
        run = queue(db, 'WORKFLOW', workflow.instance_id, id, config, inputs)
        workflow.identity_locked = True
        return accepted(run), 202
    return receipt(request, db, values, create)


def policy_json(db, item, instance_id):
    from app.parsing import policy_json as serialize
    return serialize(db, item, instance_id)


@router.get('/connections/{id}/parse-policy')
def parse_policy(id: str, db=Depends(database, scope='function')):
    connection(db, id, 'ragflow')
    return policy_json(db, db.get(ParsePolicy, id), id)


@router.put('/connections/{id}/parse-policy')
def save_policy(id: str, body: ParsePolicyWrite, request: Request, db=Depends(database, scope='function')):
    item_connection = db.scalar(select(Connection).where(Connection.id == id).with_for_update())
    if item_connection is None:
        raise AppError('NOT_FOUND', '资源不存在', 404)
    if item_connection.type != 'ragflow':
        invalid('解析策略必须属于 RAGFlow 实例')
    identifiers(body.dataset_ids, 'dataset_ids')
    validate_datasets(remote(db, id, request.app.state.settings), body.dataset_ids)
    item = db.get(ParsePolicy, id)
    if item is None:
        item = ParsePolicy(instance_id=id)
        db.add(item)
    for key, value in body.model_dump().items():
        setattr(item, key, value)
    item.next_due_at = None
    db.flush()
    return policy_json(db, item, id)


@router.post('/connections/{id}/parse-policy/run', status_code=202)
def run_policy(id: str, request: Request, db=Depends(database, scope='function')):
    def create():
        item_connection = db.scalar(select(Connection).where(Connection.id == id).with_for_update())
        if item_connection is None:
            raise AppError('NOT_FOUND', '资源不存在', 404)
        if item_connection.type != 'ragflow':
            invalid('解析策略必须属于 RAGFlow 实例')
        item = get(db, ParsePolicy, id)
        from app.parsing import start_sessions
        run, sessions = start_sessions(db, item, item.dataset_ids)
        return accepted(run) | {'session_ids': [session.id for session in sessions]}, 202
    return receipt(request, db, {}, create)


@router.post('/connections/{id}/parse-policy/stop')
def stop_policy(id: str, db=Depends(database, scope='function')):
    connection(db, id, 'ragflow')
    from app.parsing import stop_sessions
    stop_sessions(db, id)
    return policy_json(db, db.get(ParsePolicy, id), id)
