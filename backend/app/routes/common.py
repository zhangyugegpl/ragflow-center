from copy import deepcopy
import hashlib
from datetime import datetime
from urllib.parse import urlsplit, urlunsplit

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.core import ACTIVE_RUNS, AppError, BUSINESS_OPERATIONS, CURRENT_BUSINESS_OPERATIONS, as_utc, connection_data, decrypt_secrets, idempotent, public_value
from app.integrations.ragflow import Ragflow
from app.integrations.common import transport_config
from app.models import Connection, Document, File, Operation, Run, Workflow, now
from .validation import invalid, source_sql, workflow_structure


def database(request: Request):
    with request.app.state.session_factory() as db:
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            for client in db.info.get('remote_clients', []):
                client.close()


def get(db, model, identifier):
    # Keep JSON-only source/model references alive until the request commits.
    if model is Connection:
        record = db.scalar(select(Connection).where(Connection.id == identifier).with_for_update(read=True, key_share=True))
    elif model is Workflow:
        record = db.scalar(select(Workflow).where(Workflow.id == identifier).with_for_update()
                           .execution_options(populate_existing=True))
    else:
        record = db.get(model, identifier)
    if record is None or model is Workflow and record.config.get('deleted_at'):
        raise AppError('NOT_FOUND', '资源不存在', 404)
    return record


def connection(db, identifier, kind=None):
    item = get(db, Connection, identifier)
    if kind and item.type != kind:
        invalid('连接类型与所需资源不符')
    return item


def remote(db, identifier, settings):
    item = connection(db, identifier, 'ragflow')
    client = Ragflow(item.config, decrypt_secrets(item.secrets_encrypted, settings), settings=settings)
    db.info.setdefault('remote_clients', []).append(client)
    return client


def snapshot_value(value):
    value = public_value(value)
    if isinstance(value, dict):
        return {key: snapshot_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [snapshot_value(item) for item in value]
    if isinstance(value, str) and value.lstrip().lower().startswith(('http://', 'https://')):
        try:
            url = urlsplit(value.lstrip())
            return urlunsplit((url.scheme, url.netloc.rsplit('@', 1)[-1], url.path, '', ''))
        except ValueError:
            return '[无效 URL]'
    return value


def all_remote(client, method, **kwargs):
    page = 1
    while True:
        result = getattr(client, method)(page=page, page_size=100, **kwargs)
        yield from result['items']
        if not result['has_more']:
            return
        page += 1


def validate_datasets(client, identifiers):
    if identifiers:
        found = {item['id'] for item in all_remote(client, 'datasets')}
        if set(identifiers) - found:
            raise AppError('TARGET_NOT_FOUND', '知识库不属于所选实例或当前 Key 不可访问', 404)


def validate_folder(client, identifier):
    client.ensure_folder(identifier)


def paginate(db, statement, serializer, page, page_size):
    total = db.scalar(select(func.count()).select_from(statement.order_by(None).subquery()))
    rows = db.scalars(statement.offset((page - 1) * page_size).limit(page_size)).all()
    return {'items': [serializer(row) for row in rows], 'page': page, 'page_size': page_size,
            'total': total, 'has_more': page * page_size < total}


def connection_json(item, settings):
    config = transport_config(item.type, item.config, settings)
    if item.type == 'ragflow':
        config.setdefault('is_default', False)
    return {'id': item.id, 'name': item.name, 'type': item.type, 'config': config,
            'secret_configured': {key: bool(value) for key, value in decrypt_secrets(item.secrets_encrypted, settings).items()},
            'updated_at': as_utc(item.updated_at)}


def workflow_json(item):
    cursor = item.cursor
    if cursor:
        cursor = {key: value.get('value') if isinstance(value, dict) else str(value)
                  for key, value in cursor.items()}
    return public_value({**item.config, 'id': item.id, 'name': item.name, 'instance_id': item.instance_id,
                         'stage_retry_limit': item.config.get('stage_retry_limit', 0),
                         'cursor': cursor, 'identity_locked': item.identity_locked,
                         'next_due_at': item.next_due_at, 'updated_at': item.updated_at})


def file_json(db, item):
    documents = db.scalars(select(Document).where(Document.file_id == item.id)).all()
    ops = db.scalars(select(Operation).where(Operation.file_id == item.id, BUSINESS_OPERATIONS).order_by(Operation.created_at)).all()
    current = {}
    for op in ops:
        if not op.result.get('superseded_by'):
            current[(op.step, op.document_ref_id)] = op
    groups = {}
    for op in current.values():
        groups.setdefault(op.step, []).append(op)
    priority = {'UNKNOWN': 0, 'FAILED': 1, 'RUNNING': 2, 'PENDING': 3, 'SUCCEEDED': 4}
    latest = {}
    for step, candidates in groups.items():
        if step == 'map' and ('map', None) in current:
            candidates = [current[('map', None)]]
        selected = min(candidates, key=lambda op: priority[op.status])
        latest[step] = {'step': step, 'status': selected.status, 'error': selected.error}
    return public_value({key: getattr(item, key) for key in ['id', 'instance_id', 'workflow_id', 'import_run_id',
        'business_key', 'relative_path', 'original_name', 'upload_name', 'size_bytes', 'receive_status', 'folder_id', 'remote_file_id']} | {
        'step_results': list(latest.values()), 'documents': [{
            'dataset_id': doc.dataset_id, 'document_id': doc.document_id,
            'mapping_status': 'SUCCEEDED',
            'metadata_status': next((op.status for op in reversed(ops) if op.step == 'metadata' and op.document_id == doc.document_id and op.dataset_id == doc.dataset_id), None),
            'ready_to_parse': doc.ready_to_parse, 'parse_status': doc.parse_status} for doc in documents]})


def retry_allowed(db, op, run):
    from ..run_control import state
    if state(db, run.id).get('deleted_at') or run.status == 'STOPPED':
        return False
    if not run.workflow_id or run.kind not in {'WORKFLOW', 'IMPORT', 'METADATA'}:
        return False
    if run.status not in {'FAILED', 'PARTIAL_FAILED', 'NEEDS_REVIEW'}:
        return False
    if op.step in {'_request', 'parse', 'reconcile'} or op.status not in {'FAILED', 'UNKNOWN', 'PENDING'} or op.result.get('superseded_by'):
        return False
    if op.input_data.get('preview') and not op.result.get('valid') and run.config_snapshot.get('execution_mode') != 'automatic':
        return False
    if run.kind == 'METADATA' and run.input_snapshot.get('phase') != 'execute':
        return False
    workflow = db.get(Workflow, run.workflow_id)
    return workflow is not None and not workflow.config.get('deleted_at')


def metadata_overwrite_allowed(db, op, run):
    from ..run_control import state
    if state(db, run.id).get('deleted_at'):
        return False
    if (not run.workflow_id or run.kind not in {'WORKFLOW', 'IMPORT', 'METADATA'}
            or run.status not in {'FAILED', 'PARTIAL_FAILED', 'NEEDS_REVIEW'}):
        return False
    if (op.run_id != run.id or op.step != 'metadata' or op.status not in {'UNKNOWN', 'FAILED', 'PENDING'}
            or op.result.get('superseded_by') or op.result.get('duplicate_of')
            or (op.error or {}).get('code') == 'DUPLICATE_TARGET_CONFLICT'
            or not isinstance(op.input_data.get('values'), dict) or not op.input_data['values']):
        return False
    workflow = db.get(Workflow, run.workflow_id)
    document = db.get(Document, op.document_ref_id) if op.document_ref_id else None
    return (workflow is not None and not workflow.config.get('deleted_at') and document is not None
            and document.instance_id == run.instance_id
            and bool(document.dataset_id) and document.dataset_id == op.dataset_id
            and bool(document.document_id) and document.document_id == op.document_id)


def _allowed_actions(db, op, run):
    if op.step == '_request' or op.step == 'parse' or op.result.get('superseded_by'):
        return []
    if run.workflow_id:
        workflow = db.scalar(select(Workflow).where(Workflow.id == run.workflow_id).with_for_update()
                             .execution_options(populate_existing=True))
        if workflow is None or workflow.config.get('deleted_at'):
            return []
    if run.config_snapshot.get('execution_mode') == 'automatic':
        return ['retry'] if retry_allowed(db, op, run) else []
    if op.input_data.get('preview') and not op.result.get('valid'):
        return []
    if op.status == 'UNKNOWN' or op.sent_at and op.status == 'FAILED' and op.step in {'upload', 'map'}:
        return ['reconcile']
    if op.status not in {'FAILED', 'PENDING'} or op.step == 'parse' or run.status in {'RECEIVING', 'AWAITING_CONFIRMATION', 'RUNNING', 'QUEUED'}:
        return []
    if run.kind == 'METADATA' and run.input_snapshot.get('phase') != 'execute':
        return []
    if op.step == 'map':
        item = db.get(File, op.file_id) if op.file_id else None
        if item and db.scalar(select(Document.id).where(Document.file_id == item.id).limit(1)):
            return ['reconcile']
    if op.step == 'metadata' and op.document_ref_id:
        from app.metadata import version_is_older
        doc = db.get(Document, op.document_ref_id)
        version = op.input_data.get('source_version')
        source = op.input_data.get('metadata_source')
        if doc and source and doc.metadata_source == source and version_is_older(version, doc.metadata_version):
            return []
    return ['resume']


def allowed_actions(db, op, run):
    from ..run_control import state
    if state(db, run.id).get('deleted_at') or op.step == '_run_control' or op.result.get('superseded_by'):
        return []
    if run.status == 'STOPPED':
        uncertain = op.status == 'UNKNOWN' or op.status == 'FAILED' and op.result.get('write_uncertain')
        return ['reconcile'] if uncertain and op.sent_at and op.step in {'upload', 'map', 'metadata'} else []
    actions = _allowed_actions(db, op, run)
    if metadata_overwrite_allowed(db, op, run):
        actions.append('force_metadata_overwrite')
    return actions


def operation_json(db, op):
    run = get(db, Run, op.run_id)
    identity = None
    if op.step == 'download' and op.file_id:
        if '_source_identity' in op.input_data:
            identity = op.input_data['_source_identity']
        else:
            from ..core import download_identity
            file = db.get(File, op.file_id)
            if file is not None:
                candidate = download_identity(run, file)
                version_matches = (op.input_data.get('source_version') is not None
                                   and op.input_data['source_version'] == file.source_version)
                url_matches = (file.source_url is not None and file.business_key ==
                               'url:' + hashlib.sha256(file.source_url.encode()).hexdigest())
                if candidate and (candidate['kind'] == 'primary_key' or version_matches or url_matches):
                    identity = candidate
    return snapshot_value({key: getattr(op, key) for key in ['id', 'run_id', 'file_id', 'dataset_id', 'document_id',
        'step', 'status', 'attempt', 'sent_at', 'accepted_at', 'confirmed_at', 'error', 'result']} | {
            'source_identity': identity,
            'allowed_actions': allowed_actions(db, op, run), 'retry_allowed': retry_allowed(db, op, run)})


def run_json(db, run, detail=False):
    from ..run_control import describe
    result = {key: getattr(run, key) for key in ['id', 'kind', 'instance_id', 'workflow_id', 'status', 'trigger',
        'current_step', 'created_at', 'started_at', 'finished_at', 'folder_id', 'error']}
    result['workflow_name'] = run.config_snapshot.get('name')
    if db is not None:
        result.update(describe(db, run))
    if detail:
        counts = dict(db.execute(select(Operation.status, func.count()).where(Operation.run_id == run.id,
                       CURRENT_BUSINESS_OPERATIONS).group_by(Operation.status)).all())
        result.update(config_snapshot=run.config_snapshot, input_snapshot=run.input_snapshot,
                      operation_counts={status: counts.get(status, 0) for status in ['PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'UNKNOWN']},
                      preview_summary=run.result.get('preview_summary'), round_summary=run.result.get('round_summary'),
                       stage_retry=run.result.get('stage_retry'), stage_retries=run.result.get('stage_retries'),
                       retry_summary=run.result.get('retry_summary'),
                      incremental_window=run.input_snapshot.get('incremental_window'),
                      execution_mode=run.config_snapshot.get('execution_mode', 'manual'),
                      download_folder={key: value for key, value in run.result.get('download_folder', {}).items() if key != 'path'} or None)
    return snapshot_value(result)


def busy(db, workflow_id):
    get(db, Workflow, workflow_id)
    if db.scalar(select(Run.id).where(Run.workflow_id == workflow_id, Run.status.in_(ACTIVE_RUNS)).limit(1)):
        raise AppError('WORKFLOW_BUSY', '此工作流已有活动运行', 409)


def queue(db, kind, instance_id=None, workflow_id=None, config=None, inputs=None):
    if workflow_id:
        busy(db, workflow_id)
    run = Run(kind=kind, instance_id=instance_id, workflow_id=workflow_id,
              config_snapshot=deepcopy(config or {}), input_snapshot=deepcopy(inputs or {}), status='QUEUED')
    db.add(run)
    db.flush()
    return run


def accepted(run):
    return {'run_id': run.id, 'status': run.status}


def receipt(request, db, payload, create):
    key, scope = request.headers.get('Idempotency-Key'), request.url.path
    try:
        body, status = idempotent(db, key, scope, payload, create)
        db.commit()
    except IntegrityError:
        db.rollback()
        # A concurrent identical request may have committed its receipt first.
        def conflict():
            raise AppError('WORKFLOW_BUSY', '已有活动运行或请求正在执行', 409)
        body, status = idempotent(db, key, scope, payload, conflict)
    return JSONResponse(public_value(body), status_code=status)


def validate_workflow(db, config, settings, running=False):
    workflow_structure(config)
    client = remote(db, config['instance_id'], settings)
    validate_datasets(client, config.get('dataset_ids', []))
    folder = config.get('folder')
    if folder and folder['mode'] == 'existing':
        validate_folder(client, folder['folder_id'])
    source, steps = config['source'], config['steps']
    kind = source['type']
    if kind in {'sql', 'metadata_sql'}:
        source_connection = connection(db, source['connection_id'])
        if source_connection.type not in {'mysql', 'postgresql', 'gaussdb'}:
            invalid('SQL 来源必须为数据库连接')
        source_sql(source, source_connection.type)
    if kind == 'local_files':
        from app.local_storage import complete_local_file
        ids = source.get('file_ids', [])
        if running and not ids:
            invalid('运行必须选择已落盘文件', 'INVALID_STEP_INPUT')
        for identifier in ids:
            item = get(db, File, identifier)
            if not complete_local_file(settings, item):
                invalid('本地文件未完整落盘', 'INVALID_STEP_INPUT')
            if 'map' in steps and 'upload' not in steps and (item.instance_id != config['instance_id'] or not item.remote_file_id):
                invalid('独立映射缺少所选实例已上传文件', 'INVALID_STEP_INPUT')
            if 'metadata' in steps:
                if not (item.source_values or item.source_version is not None) or ('map' not in steps and not db.scalar(select(Document.id).where(Document.file_id == item.id, Document.instance_id == config['instance_id']).limit(1))):
                    invalid('元数据缺少已保存来源或文档关联', 'INVALID_STEP_INPUT')
            if 'parse_ready' in steps and 'map' not in steps and not db.scalar(select(Document.id).where(Document.file_id == item.id, Document.instance_id == config['instance_id']).limit(1)):
                invalid('解析候选缺少文档关联', 'INVALID_STEP_INPUT')
        if not ids and steps[0] != 'upload':
            invalid('步骤缺少已保存文件输入', 'INVALID_STEP_INPUT')
        if not ids and 'metadata' in steps:
            invalid('目录导入无元数据来源', 'INVALID_STEP_INPUT')
    elif kind == 'ragflow_files':
        validate_folder(client, source['folder_id'])
        if source['selection'] == 'selected':
            ids = source.get('remote_file_ids', [])
            if running and not ids:
                invalid('必须选择远端文件', 'INVALID_STEP_INPUT')
            known = {item['id']: item for item in all_remote(client, 'files', folder_id=source['folder_id'])} if ids else {}
            if set(ids) - set(known):
                raise AppError('TARGET_NOT_FOUND', '远端文件不属于所选文件夹', 404)
            if any(not known[identifier]['association_verified'] for identifier in ids):
                invalid('远端关联无法完整核实', 'INVALID_STEP_INPUT')
