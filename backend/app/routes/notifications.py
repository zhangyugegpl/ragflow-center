from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import exists, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError

from app.core import AppError, as_utc, decrypt_secrets, encrypt_secrets, public_value
from app.integrations.common import tls_context
from app.integrations.notifications import webhook_identity
from app.models import Connection, NotificationChannel, NotificationDelivery, NotificationTask, Run, Workflow, now
from app.notification_schemas import (ChannelPatch, ChannelWrite, DeliveryFilters, DeliveryRetry, DeliveryStatus,
                                      NotificationPreview, TaskBulk, TaskFilters, TaskPatch, TaskWrite)
from app.notifications import cancel_pending_deliveries, notification_guard, preview_notification, queue_test_notification, retry_deliveries
from .common import database, paginate
from .validation import invalid


router = APIRouter(prefix='/notifications')


def _get(db, model, identifier, *, lock=False, shared=False):
    query = select(model).where(model.id == identifier)
    if model in {NotificationChannel, NotificationTask}:
        query = query.where(model.deleted_at.is_(None))
    if lock:
        query = query.with_for_update(read=shared).execution_options(populate_existing=True)
    item = db.scalar(query)
    if item is None:
        raise AppError('NOT_FOUND', '通知资源不存在', 404)
    return item


def _page_size(value):
    if value not in {20, 50, 100}:
        invalid('每页数量仅支持20、50或100')
    return value


def _channel_json(item, settings):
    return public_value({'id': item.id, 'name': item.name, 'type': item.type, 'enabled': item.enabled,
        'config': {key: value for key, value in item.config.items() if key in {'verify_tls', 'ca_bundle_name', 'timeout_seconds'}},
        'secret_configured': bool(decrypt_secrets(item.secrets_encrypted, settings).get('webhook_url')),
        'created_at': item.created_at, 'updated_at': item.updated_at, 'last_test_at': item.last_test_at})


def _task_json(item):
    return public_value({**{key: value for key, value in item.config.items() if key in TaskWrite.model_fields},
                        'id': item.id, 'name': item.name, 'enabled': item.enabled, 'channel_ids': item.channel_ids,
                        'enabled_since': item.enabled_since, 'created_at': item.created_at, 'updated_at': item.updated_at,
                        'last_sent_at': None})


def _channel_config(config, settings):
    result = config.model_dump(exclude_none=True)
    tls_context(result, settings)
    return result


def _save_fingerprint(db, item, webhook):
    fingerprint = webhook_identity(webhook)
    duplicate = db.scalar(select(NotificationChannel.id).where(NotificationChannel.endpoint_fingerprint == fingerprint,
                          NotificationChannel.id != item.id, NotificationChannel.deleted_at.is_(None)).limit(1))
    if duplicate:
        raise AppError('NOTIFICATION_CHANNEL_EXISTS', '此企业微信群已有渠道，请复用现有渠道', 409)
    item.endpoint_fingerprint = fingerprint


def _flush_channel(db):
    try:
        db.flush()
    except IntegrityError:
        raise AppError('NOTIFICATION_CHANNEL_EXISTS', '此企业微信群已有渠道，请复用现有渠道', 409) from None


@router.get('/channels')
def channels(request: Request, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
             name: str | None = Query(None, max_length=200), db=Depends(database, scope='function')):
    query = select(NotificationChannel).where(NotificationChannel.deleted_at.is_(None))
    if name:
        query = query.where(NotificationChannel.name.contains(name, autoescape=True))
    return paginate(db, query.order_by(NotificationChannel.updated_at.desc(), NotificationChannel.id),
                    lambda item: _channel_json(item, request.app.state.settings), page, _page_size(page_size))


@router.post('/channels', status_code=201)
def create_channel(body: ChannelWrite, request: Request, db=Depends(database, scope='function')):
    settings = request.app.state.settings
    webhook = body.secrets.webhook_url
    item = NotificationChannel(name=body.name, type=body.type, enabled=body.enabled,
        config=_channel_config(body.config, settings), secrets_encrypted=encrypt_secrets({'webhook_url': webhook}, settings))
    _save_fingerprint(db, item, webhook)
    db.add(item)
    _flush_channel(db)
    return _channel_json(item, settings)


@router.patch('/channels/{id}')
def update_channel(id: str, body: ChannelPatch, request: Request, db=Depends(database, scope='function')):
    settings = request.app.state.settings
    with notification_guard(settings, channel_ids=[id]):
        item = _get(db, NotificationChannel, id, lock=True)
        values = body.model_dump(exclude_unset=True)
        if any(value is None for value in values.values()):
            invalid('修改字段不能为 null')
        if body.config is not None:
            from app.notification_schemas import ChannelConfig
            item.config = _channel_config(ChannelConfig.model_validate({**item.config, **body.config.model_dump(exclude_unset=True)}), settings)
        if body.secrets is not None and 'webhook_url' in body.secrets.model_fields_set:
            webhook = body.secrets.webhook_url
            fingerprint = webhook_identity(webhook)
            if fingerprint != item.endpoint_fingerprint:
                cancel_pending_deliveries(db, channel_ids=[id])
                item.rate_timestamps = []
            _save_fingerprint(db, item, webhook)
            item.secrets_encrypted = encrypt_secrets({'webhook_url': webhook}, settings)
        if body.name is not None:
            item.name = body.name
        if body.enabled is not None:
            item.enabled = body.enabled
            if not body.enabled:
                cancel_pending_deliveries(db, channel_ids=[id])
        _flush_channel(db)
        db.commit()
        return _channel_json(item, settings)


@router.delete('/channels/{id}')
def delete_channel(id: str, request: Request, db=Depends(database, scope='function')):
    with notification_guard(request.app.state.settings, channel_ids=[id]):
        item = _get(db, NotificationChannel, id, lock=True)
        for task in db.scalars(select(NotificationTask).where(NotificationTask.deleted_at.is_(None))):
            if id in task.channel_ids:
                raise AppError('NOTIFICATION_CHANNEL_IN_USE', '渠道被通知任务引用，请先调整任务接收群', 409)
        cancel_pending_deliveries(db, channel_ids=[id])
        item.enabled = False
        item.deleted_at = now()
        item.endpoint_fingerprint = None
        db.commit()
        return {'id': id, 'deleted': True}


@router.post('/channels/{id}/test', status_code=202)
def test_channel(id: str, request: Request, db=Depends(database, scope='function')):
    item = _get(db, NotificationChannel, id, lock=True)
    delivery = queue_test_notification(db, item, request.app.state.settings)
    db.flush()
    return {'delivery_id': delivery.id, 'status': delivery.status}


def _task_query(db, filters):
    query = select(NotificationTask).where(NotificationTask.deleted_at.is_(None))
    if filters.name:
        query = query.where(NotificationTask.name.contains(filters.name, autoescape=True))
    if filters.enabled is not None:
        query = query.where(NotificationTask.enabled == filters.enabled)
    if filters.instance_id:
        if db.get_bind().dialect.name == 'postgresql':
            query = query.where(NotificationTask.config.cast(JSONB).contains({'instance_ids': [filters.instance_id]}))
        else:
            values = func.json_each(NotificationTask.config, '$.instance_ids').table_valued('value')
            query = query.where(exists(select(1).select_from(values).where(values.c.value == filters.instance_id)))
    return query


def _validate_task(db, data, settings):
    # Business completion locks workflow/instance before outbox foreign keys.
    for identifier in sorted(data['workflow_ids']):
        workflow = db.scalar(select(Workflow).where(Workflow.id == identifier).with_for_update(read=True, key_share=True))
        if workflow is None or workflow.config.get('deleted_at'):
            raise AppError('NOT_FOUND', '所选工作流不存在', 404)
        if workflow.instance_id not in data['instance_ids']:
            invalid('所选工作流不属于任务实例范围')
    for identifier in sorted(data['instance_ids']):
        instance = db.scalar(select(Connection).where(Connection.id == identifier).with_for_update(read=True, key_share=True))
        if instance is None or instance.type != 'ragflow':
            raise AppError('NOT_FOUND', '所选 RAGFlow 实例不存在', 404)
    for identifier in sorted(data['channel_ids']):
        # SHARE prevents channel edits but permits the sender's foreign-key checks.
        _get(db, NotificationChannel, identifier, lock=True, shared=True)
    # Render once at the trust boundary to catch a template that cannot preserve its required fields.
    preview_notification(db, data, settings=settings)


@router.get('/tasks')
def tasks(page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100), name: str | None = Query(None, max_length=200),
          enabled: bool | None = None, instance_id: str | None = Query(None, max_length=64), db=Depends(database, scope='function')):
    query = _task_query(db, TaskFilters(name=name, enabled=enabled, instance_id=instance_id))
    result = paginate(db, query.order_by(NotificationTask.updated_at.desc(), NotificationTask.id), _task_json, page, _page_size(page_size))
    identifiers = [item['id'] for item in result['items']]
    if identifiers:
        sent = dict(db.execute(select(NotificationDelivery.task_id, func.max(NotificationDelivery.sent_at))
            .where(NotificationDelivery.task_id.in_(identifiers), NotificationDelivery.status == 'SUCCEEDED')
            .group_by(NotificationDelivery.task_id)).all())
        for item in result['items']:
            item['last_sent_at'] = public_value(as_utc(sent.get(item['id'])))
    return result


@router.post('/tasks', status_code=201)
def create_task(body: TaskWrite, request: Request, db=Depends(database, scope='function')):
    data = body.model_dump()
    _validate_task(db, data, request.app.state.settings)
    item = NotificationTask(name=body.name, enabled=body.enabled, channel_ids=body.channel_ids,
        config={key: value for key, value in data.items() if key not in {'name', 'enabled', 'channel_ids'}},
        enabled_since=now() if body.enabled else None)
    db.add(item)
    db.flush()
    return _task_json(item)


@router.patch('/tasks/{id}')
def update_task(id: str, body: TaskPatch, request: Request, db=Depends(database, scope='function')):
    with notification_guard(request.app.state.settings, task_ids=[id]):
        item = _get(db, NotificationTask, id)
        changes = body.model_dump(exclude_unset=True)
        if any(value is None for value in changes.values()):
            invalid('修改字段不能为 null')
        data = TaskWrite.model_validate({**item.config, 'name': item.name, 'enabled': item.enabled,
                                        'channel_ids': item.channel_ids, **changes}).model_dump()
        if changes != {'enabled': False}:
            _validate_task(db, data, request.app.state.settings)
        item = _get(db, NotificationTask, id, lock=True)
        if data['enabled'] and not item.enabled:
            item.enabled_since = now()
        # Edits must not send a previously queued message to removed recipients.
        if not data['enabled'] or data['channel_ids'] != item.channel_ids:
            cancel_pending_deliveries(db, task_ids=[id])
        item.name, item.enabled, item.channel_ids = data['name'], data['enabled'], data['channel_ids']
        item.config = {key: value for key, value in data.items() if key not in {'name', 'enabled', 'channel_ids'}}
        db.commit()
        return _task_json(item)


def _apply_task_action(db, item, action):
    if action == 'enable':
        if item.enabled:
            return False
        item.enabled, item.enabled_since = True, now()
    else:
        cancel_pending_deliveries(db, task_ids=[item.id])
        if action == 'delete':
            item.deleted_at = now()
        elif not item.enabled:
            return False
        item.enabled = False
    return True


@router.delete('/tasks/{id}')
def delete_task(id: str, request: Request, db=Depends(database, scope='function')):
    with notification_guard(request.app.state.settings, task_ids=[id]):
        _apply_task_action(db, _get(db, NotificationTask, id, lock=True), 'delete')
        db.commit()
        return {'id': id, 'deleted': True}


@router.post('/tasks/bulk')
def bulk_tasks(body: TaskBulk, request: Request, db=Depends(database, scope='function')):
    query = _task_query(db, body.filters)
    if not body.all_matching:
        query = query.where(NotificationTask.id.in_(body.task_ids))
    identifiers = db.scalars(query.with_only_columns(NotificationTask.id).order_by(NotificationTask.id)).all()
    with notification_guard(request.app.state.settings, task_ids=identifiers):
        rows = db.scalars(select(NotificationTask).where(NotificationTask.id.in_(identifiers),
            NotificationTask.deleted_at.is_(None)).order_by(NotificationTask.id).with_for_update()
            .execution_options(populate_existing=True)).all()
        updated = sum(_apply_task_action(db, item, body.action) for item in rows)
        db.commit()
        return {'updated_count': updated, 'skipped_count': (len(identifiers) if body.all_matching else len(body.task_ids)) - updated}


@router.post('/preview')
def preview(body: NotificationPreview, request: Request, db=Depends(database, scope='function')):
    data = body.task.model_dump()
    _validate_task(db, data, request.app.state.settings)
    if body.run_id:
        run = _get(db, Run, body.run_id)
        if run.instance_id not in data['instance_ids'] or run.kind not in data['kinds'] or (data['workflow_ids'] and run.workflow_id not in data['workflow_ids']):
            invalid('预览运行不属于通知任务范围')
    return preview_notification(db, data, run_id=body.run_id, settings=request.app.state.settings)


def _delivery_query(filters):
    query = select(NotificationDelivery)
    for field, value in filters.model_dump(exclude_none=True).items():
        query = query.where(getattr(NotificationDelivery, field) == value)
    return query


def _delivery_json(item, detail=False):
    fields = ['id', 'task_id', 'channel_id', 'run_id', 'instance_id', 'task_name', 'channel_name', 'run_name',
              'status', 'attempt_count', 'event_at', 'created_at', 'sent_at', 'error', 'notification_cycle', 'event_type']
    if detail:
        fields += ['content', 'title', 'snapshot', 'attempt_log', 'retry_count', 'provider_code', 'updated_at']
    return public_value({key: getattr(item, key) for key in fields})


@router.get('/deliveries')
def deliveries(page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
               task_id: str | None = Query(None, max_length=64), channel_id: str | None = Query(None, max_length=64),
               run_id: str | None = Query(None, max_length=64), status: DeliveryStatus | None = None,
               db=Depends(database, scope='function')):
    query = _delivery_query(DeliveryFilters(task_id=task_id, channel_id=channel_id, run_id=run_id, status=status))
    return paginate(db, query.order_by(NotificationDelivery.created_at.desc(), NotificationDelivery.id),
                    _delivery_json, page, _page_size(page_size))


@router.get('/deliveries/{id}')
def read_delivery(id: str, db=Depends(database, scope='function')):
    return _delivery_json(_get(db, NotificationDelivery, id), detail=True)


@router.post('/deliveries/retry')
def retry(body: DeliveryRetry, db=Depends(database, scope='function')):
    query = _delivery_query(body.filters)
    if not body.all_matching:
        query = query.where(NotificationDelivery.id.in_(body.delivery_ids))
    rows = db.scalars(query.order_by(NotificationDelivery.id).with_for_update().execution_options(populate_existing=True)).all()
    result = retry_deliveries(db, rows)
    if not body.all_matching:
        result['skipped_count'] += len(body.delivery_ids) - len(rows)
    db.flush()
    return result
