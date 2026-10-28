from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import hashlib
import threading
from uuid import uuid4

from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from app.db import engine_for, session_factory
from app.metadata import mark_metadata_success
from app.models import Connection, Document, NotificationChannel, NotificationDelivery, NotificationTask, Operation, Run, now
from app.notifications import dispatch_once, queue_test_notification, record_notifications
from test_postgresql import pg_settings


def test_outbox_links_to_business_records_do_not_acquire_foreign_key_locks():
    table = NotificationDelivery.__table__
    assert {key.column.table.name for key in table.foreign_keys} == {'notification_tasks', 'notification_channels'}
    assert table.c.run_id.index and table.c.instance_id.index


def test_concurrent_explicit_resume_cannot_reuse_stale_run_or_duplicate_attempts(pg_settings, monkeypatch):
    from types import SimpleNamespace
    from starlette.requests import Request
    from app.core import AppError
    from app.models import Workflow
    from app.routes import jobs
    from app.schemas import OperationSelection
    factory, prefix = session_factory(pg_settings), uuid4().hex
    with factory() as db:
        db.add(Connection(id=prefix, type='ragflow', name='isolated resume'))
        workflow = Workflow(instance_id=prefix, name='isolated legacy', config={})
        db.add(workflow); db.flush()
        run = Run(kind='WORKFLOW', instance_id=prefix, workflow_id=workflow.id, status='FAILED', config_snapshot={})
        db.add(run); db.flush()
        op = Operation(run_id=run.id, step='upload', status='FAILED')
        db.add(op); db.commit(); run_id, operation_id = run.id, op.id
    barrier, original_get = threading.Barrier(2), jobs.get
    def read(db, model, identifier):
        item = original_get(db, model, identifier)
        if model is Run:
            barrier.wait(timeout=15)
        return item
    monkeypatch.setattr(jobs, 'get', read)
    def resume(index):
        request = Request({'type': 'http', 'method': 'POST', 'path': f'/ops/api/v1/runs/{run_id}/resume',
            'headers': [(b'idempotency-key', f'isolated-resume-{prefix}-{index}'.encode())],
            'app': SimpleNamespace(state=SimpleNamespace(settings=pg_settings))})
        with factory() as db:
            try:
                return jobs.resume(run_id, OperationSelection(operation_ids=[operation_id]), request, db).status_code
            except AppError as error:
                db.rollback()
                return error.status
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(resume, index) for index in range(2)]
        assert sorted(future.result(timeout=25) for future in futures) == [202, 409]
    with factory() as db:
        assert db.get(Run, run_id).notification_cycle == 2
        assert db.scalar(select(func.count()).select_from(Operation).where(Operation.run_id == run_id, Operation.step == 'upload')) == 2


def test_concurrent_business_completions_create_one_anomaly_without_rolling_back_operations(pg_settings):
    factory, prefix = session_factory(pg_settings), uuid4().hex
    with factory() as db:
        db.add(Connection(id=prefix, type='ragflow', name='isolated notifications'))
        run = Run(kind='WORKFLOW', instance_id=prefix, status='RUNNING')
        db.add(run); db.flush()
        operations = [Operation(run_id=run.id, step='upload', status='PENDING') for _ in range(2)]
        db.add_all(operations); db.commit()
        channel = NotificationChannel(name='isolated group', type='wecom', enabled=True,
                                      endpoint_fingerprint=prefix, config={})
        db.add(channel); db.flush()
        task = NotificationTask(name='isolated anomaly', enabled=True, channel_ids=[channel.id],
            enabled_since=now() - timedelta(seconds=1), config={'instance_ids': [prefix], 'kinds': ['WORKFLOW'],
                'statuses': [], 'child_anomalies': True})
        db.add(task); db.commit()
        run_id, operation_ids, task_id = run.id, [item.id for item in operations], task.id
    ready = threading.Barrier(2)
    def complete(identifier):
        with factory() as db:
            db.get(Operation, identifier).status = 'FAILED'
            db.flush(); ready.wait(timeout=15); db.commit()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(complete, identifier) for identifier in operation_ids]
        for future in futures:
            future.result(timeout=25)
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(Operation).where(Operation.id.in_(operation_ids), Operation.status == 'FAILED')) == 2
        assert db.scalar(select(func.count()).select_from(NotificationDelivery).where(NotificationDelivery.task_id == task_id, NotificationDelivery.run_id == run_id)) == 1


def test_concurrent_senders_share_the_persisted_webhook_rate_budget(pg_settings):
    factory, prefix, current = session_factory(pg_settings), uuid4().hex, now()
    with factory() as db:
        channel = NotificationChannel(name='isolated rate group', type='wecom', enabled=True,
                                      endpoint_fingerprint=prefix, config={})
        db.add(channel); db.flush()
        for _ in range(21):
            delivery = queue_test_notification(db, channel, pg_settings)
            delivery.next_attempt_at = current
        db.commit(); channel_id = channel.id
    sent, guard = [], threading.Lock()
    def sender(channel, settings, content):
        with guard:
            sent.append(channel.id)
        return {'status': 'SUCCEEDED', 'retryable': False, 'error': None, 'provider_code': 0}
    def work():
        for _ in range(30):
            dispatch_once(pg_settings, sender=sender, current=current)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(work) for _ in range(2)]
        for future in futures:
            future.result(timeout=45)
    with factory() as db:
        assert sent.count(channel_id) == 20
        assert db.scalar(select(func.count()).select_from(NotificationDelivery).where(NotificationDelivery.channel_id == channel_id, NotificationDelivery.status == 'SUCCEEDED')) == 20
        assert len(db.get(NotificationChannel, channel_id).rate_timestamps) == 20


def test_parallel_force_metadata_notifications_lock_current_and_historical_runs_in_one_order(pg_settings):
    """Different document locks do not serialize two force writes touching the same old run."""
    engine, prefix = engine_for(pg_settings.database_url), uuid4().hex
    old_id, current_id = prefix + '_a', prefix + '_z'
    with Session(engine, expire_on_commit=False) as db:
        db.add(Connection(id=prefix, name='isolated force lock order', type='ragflow'))
        db.add_all([Run(id=old_id, instance_id=prefix, kind='METADATA', status='FAILED'),
                    Run(id=current_id, instance_id=prefix, kind='METADATA', status='RUNNING')])
        db.flush()
        identifiers = []
        for index in range(2):
            document = Document(instance_id=prefix, dataset_id='dataset', document_id=f'{prefix}_{index}')
            db.add(document); db.flush()
            db.add(Operation(run_id=old_id, document_ref_id=document.id, step='metadata', status='FAILED',
                             created_at=now() - timedelta(minutes=5)))
            op = Operation(run_id=current_id, document_ref_id=document.id, step='metadata', status='RUNNING',
                sent_at=now(), input_data={'force_metadata_overwrite': True, 'metadata_source': 'test', 'source_version': '2'},
                result={'force_authorized': True})
            db.add(op); db.flush(); identifiers.append(op.id)
        channel = NotificationChannel(name='isolated lock test group', enabled=True, endpoint_fingerprint=prefix)
        db.add(channel); db.flush()
        db.add(NotificationTask(name='isolated lock test task', enabled=True, channel_ids=[channel.id],
            enabled_since=now() - timedelta(seconds=1), config={'instance_ids': [prefix], 'kinds': ['METADATA'],
                'statuses': [], 'child_anomalies': True}))
        db.commit()
    requested, requests_guard = {}, threading.Lock()
    entering, acquired = threading.Barrier(2), threading.Barrier(2)
    thread_state = threading.local()
    event_keys = {int.from_bytes(hashlib.sha256(('notification-event:' + identifier).encode()).digest()[:8],
                                'big', signed=True): identifier for identifier in (old_id, current_id)}
    def before_execute(connection, cursor, statement, parameters, context, many):
        if getattr(thread_state, 'seen_run_lock', False):
            return
        if 'FROM runs' in statement and 'FOR UPDATE' in statement:
            identifier = next((value for value in parameters.values() if value in {old_id, current_id}), None)
        elif 'pg_advisory_xact_lock' in statement:
            identifier = event_keys.get(parameters.get('key'))
        else:
            return
        if identifier is None:
            return
        thread_state.seen_run_lock = True
        thread_state.first_lock = True
        with requests_guard:
            requested[threading.get_ident()] = identifier
        entering.wait(timeout=15)
    def after_execute(connection, cursor, statement, parameters, context, many):
        if getattr(thread_state, 'first_lock', False):
            thread_state.first_lock = False
            # Opposite requested orders must each hold their first lock before asking for the second.
            if len(set(requested.values())) == 2:
                acquired.wait(timeout=15)
    event.listen(engine, 'before_cursor_execute', before_execute)
    event.listen(engine, 'after_cursor_execute', after_execute)
    def finish(index):
        with Session(engine, expire_on_commit=False) as db:
            op = db.get(Operation, identifiers[index])
            mark_metadata_success(db, op)
            op.status = 'SUCCEEDED'
            db.flush()
            order = [current_id, old_id] if index == 0 else [old_id, current_id]
            record_notifications(db, {identifier: {'operations_changed': True} for identifier in order}, pg_settings)
            db.commit()
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(finish, index) for index in range(2)]
            for future in futures:
                future.result(timeout=25)
    finally:
        event.remove(engine, 'before_cursor_execute', before_execute)
        event.remove(engine, 'after_cursor_execute', after_execute)
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(Operation).where(Operation.id.in_(identifiers),
            Operation.status == 'SUCCEEDED')) == 2
        old = list(db.scalars(select(Operation).where(Operation.run_id == old_id)))
        assert len(old) == 2 and all(op.result.get('superseded_by') in identifiers for op in old)


def test_force_metadata_event_does_not_wait_for_the_run_locked_by_explicit_retry(pg_settings):
    """Force holds the old operation while retry holds its run: the outbox must add no reverse wait."""
    from types import SimpleNamespace
    from starlette.requests import Request
    from app.models import Workflow
    from app.routes import jobs
    from app.schemas import OperationRetry
    factory, prefix = session_factory(pg_settings), uuid4().hex
    engine = engine_for(pg_settings.database_url)
    with Session(engine, expire_on_commit=False) as db:
        db.add(Connection(id=prefix, name='isolated force vs retry', type='ragflow'))
        db.add(Workflow(id=prefix, name='isolated historical workflow', instance_id=prefix))
        db.flush()
        old = Run(kind='METADATA', workflow_id=prefix, instance_id=prefix, status='FAILED',
                  input_snapshot={'phase': 'execute'})
        current = Run(kind='METADATA', instance_id=prefix, status='RUNNING')
        db.add_all([old, current]); db.flush()
        document = Document(instance_id=prefix, dataset_id='dataset', document_id=prefix)
        db.add(document); db.flush()
        previous = Operation(run_id=old.id, document_ref_id=document.id, dataset_id='dataset', document_id=prefix,
            step='metadata', status='FAILED', input_data={'values': {'tag': 'previous'}},
            created_at=now() - timedelta(minutes=5))
        # A separate unresolved item makes the force event enqueue a genuine anomaly for the old run.
        db.add(Operation(run_id=old.id, step='download', status='FAILED'))
        forced = Operation(run_id=current.id, document_ref_id=document.id, step='metadata', status='RUNNING',
            sent_at=now(), input_data={'force_metadata_overwrite': True, 'metadata_source': 'test', 'source_version': '2'},
            result={'force_authorized': True})
        db.add_all([previous, forced]); db.flush()
        channel = NotificationChannel(name='isolated retry lock group', enabled=True, endpoint_fingerprint=prefix)
        db.add(channel); db.flush()
        db.add(NotificationTask(name='isolated retry lock task', enabled=True, channel_ids=[channel.id],
            enabled_since=now() - timedelta(seconds=1), config={'instance_ids': [prefix], 'kinds': ['METADATA'],
                'statuses': ['QUEUED'], 'child_anomalies': True}))
        db.commit()
        old_id, current_id, previous_id, forced_id = old.id, current.id, previous.id, forced.id
    force_flushed, retry_locked = threading.Event(), threading.Event()
    state = threading.local()
    def after_execute(connection, cursor, statement, parameters, context, many):
        if (getattr(state, 'retry', False) and 'FROM runs' in statement and 'FOR UPDATE' in statement
            and old_id in parameters.values()):
            retry_locked.set()
    event.listen(engine, 'after_cursor_execute', after_execute)
    def force_finish():
        with Session(engine, expire_on_commit=False) as db:
            op = db.get(Operation, forced_id)
            mark_metadata_success(db, op)
            op.status = 'SUCCEEDED'
            db.flush()
            force_flushed.set()
            assert retry_locked.wait(15)
            record_notifications(db, {current_id: {'operations_changed': True}, old_id: {'operations_changed': True}}, pg_settings)
            db.commit()
    def retry_run():
        assert force_flushed.wait(15)
        state.retry = True
        app = SimpleNamespace(state=SimpleNamespace(settings=pg_settings))
        request = Request({'type': 'http', 'method': 'POST', 'path': f'/runs/{old_id}/retry', 'app': app,
                           'headers': [(b'idempotency-key', ('force-retry-' + prefix).encode())]})
        with factory() as db:
            response = jobs.retry(old_id, OperationRetry(operation_ids=[previous_id],
                force_metadata_overwrite=True, confirm_metadata_overwrite=True), request, db)
            assert response.status_code == 202
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(force_finish), pool.submit(retry_run)]
            for future in futures:
                future.result(timeout=30)
    finally:
        event.remove(engine, 'after_cursor_execute', after_execute)
    with factory() as db:
        assert db.get(Operation, forced_id).status == 'SUCCEEDED'
        assert db.get(Run, old_id).status == 'QUEUED'
        assert db.get(Run, old_id).notification_cycle == 2
        assert db.scalar(select(func.count()).select_from(NotificationDelivery).where(
            NotificationDelivery.run_id == old_id, NotificationDelivery.event_type == 'child_anomaly')) >= 1
