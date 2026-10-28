from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event, select, text
from starlette.requests import Request

from app.db import engine_for, session_factory
from app.executor import finish_run
from app.models import Connection, NotificationChannel, NotificationDelivery, NotificationTask, Operation, Run, Workflow, now
from app.notification_schemas import NotificationPreview, TaskPatch, TaskWrite
from app.routes import notifications
from test_postgresql import pg_settings


@pytest.mark.parametrize('action', ['patch', 'create', 'preview'])
def test_task_management_does_not_reverse_workflow_and_outbox_fk_locks(pg_settings, action):
    factory, prefix = session_factory(pg_settings), uuid4().hex
    with factory() as db:
        db.add(Connection(id=prefix, type='ragflow', name='isolated management lock'))
        db.flush()
        workflow = Workflow(name='isolated cursor', instance_id=prefix, config={})
        db.add(workflow); db.flush()
        channel = NotificationChannel(name='isolated group', endpoint_fingerprint=prefix, config={})
        db.add(channel); db.flush()
        payload = {'name': 'isolated notification', 'enabled': True, 'channel_ids': [channel.id],
            'instance_ids': [prefix], 'workflow_ids': [workflow.id], 'kinds': ['WORKFLOW'],
            'statuses': ['SUCCEEDED'], 'child_anomalies': False, 'parse_mode': 'final',
            'template': {'title': '{{run_name}}', 'body': '{{event_name}}', 'fields': []}, 'base_url': ''}
        task = NotificationTask(name=payload['name'], enabled=True, channel_ids=payload['channel_ids'],
            enabled_since=now() - timedelta(seconds=1),
            config={key: value for key, value in payload.items() if key not in {'name', 'enabled', 'channel_ids'}})
        db.add(task)
        run = Run(kind='WORKFLOW', instance_id=prefix, workflow_id=workflow.id, status='RUNNING',
            config_snapshot={'name': 'isolated cursor', 'source': {'time_parameter': 'updated_at'}},
            input_snapshot={'incremental_window': {'end_at': now().isoformat()}},
            result={'source_scan_complete': True})
        db.add(run); db.flush()
        db.add(Operation(run_id=run.id, step='upload', status='SUCCEEDED'))
        db.commit(); workflow_id, run_id, task_id = workflow.id, run.id, task.id

    engine = engine_for(pg_settings.database_url)
    workflow_locked, management_read = threading.Event(), threading.Event()
    def before_statement(connection, cursor, statement, parameters, context, executemany):
        if 'workflows' in statement and 'FOR KEY SHARE' in statement:
            management_read.set()
    event.listen(engine, 'before_cursor_execute', before_statement)
    def complete_business():
        with factory() as db:
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            db.scalar(select(Workflow).where(Workflow.id == workflow_id).with_for_update())
            workflow_locked.set()
            assert management_read.wait(10), 'management must try its business reference lock'
            finish_run(db, db.get(Run, run_id))
            return 'committed'
    def manage_task():
        assert workflow_locked.wait(10)
        request = Request({'type': 'http', 'method': 'POST', 'path': '/ops/api/v1/notifications/tasks',
            'headers': [], 'app': SimpleNamespace(state=SimpleNamespace(settings=pg_settings))})
        with factory() as db:
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            if action == 'patch':
                result = notifications.update_task(task_id, TaskPatch(name='updated notification'), request, db)
            elif action == 'create':
                result = notifications.create_task(TaskWrite.model_validate(payload), request, db)
            else:
                result = notifications.preview(NotificationPreview(task=TaskWrite.model_validate(payload)), request, db)
            db.commit()
            return result
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            business = pool.submit(complete_business)
            management = pool.submit(manage_task)
            assert business.result(timeout=20) == 'committed'
            assert management.result(timeout=20)
    finally:
        event.remove(engine, 'before_cursor_execute', before_statement)
    with factory() as db:
        assert db.get(Run, run_id).status == 'SUCCEEDED'
        assert db.scalar(select(NotificationDelivery.id).where(NotificationDelivery.task_id == task_id,
                                                              NotificationDelivery.run_id == run_id))
