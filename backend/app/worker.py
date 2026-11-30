"""One leader dispatches bounded run coordinators beside independent schedule/parse checks."""

import logging
import signal
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from croniter import croniter
from sqlalchemy import or_, select, text, update

from .core import ACTIVE_RUNS, CURRENT_BUSINESS_OPERATIONS, as_utc
from .db import advisory_lock, advisory_locks, engine_for, init_db, mark_notification_run, session_factory
from .execution_pool import ExecutionPool
from .executor import check_guard, client_for, observe_parse, process_run
from .automation import automatic
from .models import Operation, Run, Workflow, now
from .settings import get_settings


log = logging.getLogger(__name__)


def recover_interrupted(db):
    from .stage_retry import managed
    from .run_control import settle
    for op in db.scalars(select(Operation).where(CURRENT_BUSINESS_OPERATIONS, Operation.status == 'RUNNING')):
        if op.step == 'parse' and op.accepted_at:
            continue
        if op.sent_at is not None and op.step in {'upload', 'map', 'metadata', 'parse'}:
            op.status = 'UNKNOWN'
            op.error = {'code': 'INTERRUPTED_WRITE', 'message': '远端写入被中断，先只读核对，禁止重放'}
        else:
            op.status = 'PENDING'
    db.flush()
    for run in db.scalars(select(Run).where(Run.status.in_(['RUNNING', 'QUEUED']))):
        if settle(db, run):
            continue
        if run.status != 'RUNNING':
            continue
        unknown = db.scalar(select(Operation.id).where(Operation.run_id == run.id,
                            CURRENT_BUSINESS_OPERATIONS, Operation.step != 'parse',
                            Operation.status == 'UNKNOWN').limit(1))
        run.status = 'NEEDS_REVIEW' if unknown and not automatic(run) and not managed(run) else 'QUEUED'
    db.commit()


def schedule_due(db, current=None):
    current = current or now()
    for identifier in list(db.scalars(select(Workflow.id))):
        check_guard(db)
        workflow = db.scalar(select(Workflow).where(Workflow.id == identifier).with_for_update()
                             .execution_options(populate_existing=True))
        if workflow is None or workflow.config.get('deleted_at'):
            db.commit()
            continue
        schedule = workflow.config.get('schedule', {})
        if not schedule.get('enabled'):
            db.commit()
            continue
        if workflow.next_due_at is not None and as_utc(workflow.next_due_at) > current:
            db.commit()
            continue
        busy = db.scalar(select(Run.id).where(Run.workflow_id == workflow.id, Run.status.in_(ACTIVE_RUNS)).limit(1))
        run = Run(kind='WORKFLOW', workflow_id=workflow.id, instance_id=workflow.instance_id, trigger='CRON',
                  status='SKIPPED' if busy else 'QUEUED', config_snapshot=workflow.config,
                  input_snapshot={})
        if busy:
            run.error, run.finished_at = {'code': 'WORKFLOW_BUSY', 'message': '上次运行仍活动，本次调度已跳过'}, current
        db.add(run)
        local_now = current.astimezone(ZoneInfo(schedule.get('timezone', 'Asia/Shanghai')))
        workflow.next_due_at = croniter(schedule['cron'], local_now).get_next(type(current))
        # Advance from current time, never enqueue a backlog of missed Cron ticks.
        db.commit()
    from .parsing import schedule_sessions
    check_guard(db)
    schedule_sessions(db, current)


def observe_active_parse(db, settings):
    from .parsing import (gather_status_documents, parse_operation_pending,
                          parse_retry_marker, retry_parse_operation)
    retry_marked = Operation.input_data['parse_retry'].as_string().is_not(None)
    active_parse = Operation.status.in_(['PENDING', 'RUNNING', 'UNKNOWN']) | (
        (Operation.status == 'FAILED') & retry_marked)
    candidates = list(db.scalars(select(Operation).join(
        Run, Run.id == Operation.run_id).where(
            CURRENT_BUSINESS_OPERATIONS, Operation.step == 'parse', active_parse)))
    grouped = {}
    for op in candidates:
        if parse_operation_pending(op):
            instance_id = db.get(Run, op.run_id).instance_id
            grouped.setdefault(instance_id, []).append(op)
    for instance_id, ops in grouped.items():
        check_guard(db)
        remote = None
        with advisory_lock(db.get_bind(), 'instance:' + instance_id) as (locked, _):
            if not locked:
                continue
            try:
                remote = client_for(db, instance_id, settings)
                remote_states = {}
                for dataset_id in {item.dataset_id for item in ops if item.dataset_id}:
                    for status in ('RUNNING', 'SCHEDULE'):
                        records, _ = gather_status_documents(remote, dataset_id, status)
                        remote_states.update({item['document_id']: item for item in records})
                for op in ops:
                    item = remote_states.get(op.document_id)
                    if item is None:
                        item = remote.get_document(op.dataset_id, op.document_id)
                    observe_parse(db, op, item)
                    if parse_retry_marker(op) is not None and op.status in {'PENDING', 'FAILED'}:
                        retry_parse_operation(db, db.get(Run, op.run_id), op, remote, item)
                db.commit()
            except Exception:
                db.rollback()
                # Read failures retain occupancy and never enable another remote submission.
                log.warning('解析状态读取未完成；保留活动占位')
            finally:
                if remote is not None and hasattr(remote, 'close'):
                    remote.close()


def _run_ready(run):
    if run is None or run.status not in {'QUEUED', 'RUNNING'}:
        return False
    from sqlalchemy.orm import object_session
    from .run_control import state
    db = object_session(run)
    if db is not None and state(db, run.id).get('state') in {'PAUSING', 'PAUSED', 'STOPPING', 'STOPPED'}:
        return False
    retry = (run.result or {}).get('stage_retry')
    if retry is None:
        return run.status == 'QUEUED'
    if not isinstance(retry, dict):
        return False
    due_value = retry.get('next_attempt_at')
    if due_value is None or due_value == '':
        return run.status == 'QUEUED'
    try:
        due = datetime.fromisoformat(due_value)
        return due.tzinfo is not None and due <= now()
    except (KeyError, TypeError, ValueError):
        return False


def execute_queued_run(settings, identifier, execution_pool=None, action_guard=None):
    factory = session_factory(settings)
    with factory() as db:
        candidate = db.get(Run, identifier)
        if not _run_ready(candidate):
            return False
    names = ['run:' + identifier]
    if candidate.workflow_id:
        names.append('workflow:' + candidate.workflow_id)
    with advisory_locks(engine_for(settings.database_url), names) as (locked, lock_connection):
        if not locked:
            return False
        connection_guard = threading.Lock()
        def guarded():
            if action_guard and not action_guard():
                return False
            with connection_guard:
                if lock_connection is None:
                    return True
                if lock_connection.closed or lock_connection.invalidated:
                    return False
                try:
                    lock_connection.execute(text('SELECT 1'))
                    lock_connection.commit()
                    return True
                except Exception:
                    return False
        with factory() as db:
            db.info['action_guard'] = guarded
            if execution_pool is not None:
                db.info['execution_pool'] = execution_pool
            run = db.scalar(select(Run).where(Run.id == identifier).with_for_update())
            if not _run_ready(run) or not guarded():
                from .run_control import settle
                if run is not None:
                    settle(db, run)
                return False
            if run.workflow_id and db.scalar(select(Run.id).where(
                    Run.workflow_id == run.workflow_id, Run.id != identifier, Run.status == 'RUNNING').limit(1)):
                return False
            previous_status = run.status
            claimed = db.execute(update(Run).where(Run.id == identifier, Run.status == previous_status)
                                 .values(status='RUNNING', started_at=run.started_at or now(), error=None))
            if claimed.rowcount:
                mark_notification_run(db, identifier, previous_status=previous_status)
            db.commit()
            if not claimed.rowcount:
                return False
            process_run(db, run, settings)
            return run.status != 'QUEUED'


class RunDispatcher:
    def __init__(self, settings, execution_pool, action_guard=None):
        self.settings, self.execution_pool, self.action_guard = settings, execution_pool, action_guard
        self.inflight, self._workflows, self._deferred_until = {}, {}, {}
        self.wakeup = threading.Event()

    def dispatch(self):
        if self.action_guard and not self.action_guard():
            self.cancel_pending()
            return 0
        for identifier, future in list(self.inflight.items()):
            if not future.done():
                continue
            del self.inflight[identifier]
            self._workflows.pop(identifier, None)
            if future.cancelled():
                continue
            try:
                completed = future.result()
            except Exception:
                log.exception('运行协调任务异常；停止执行器并由重启恢复持久化队列')
                raise
            if not completed:
                self._deferred_until[identifier] = time.monotonic() + self.settings.worker_tick_seconds
        available = self.settings.worker_concurrency - len(self.inflight)
        if available <= 0:
            return 0
        with session_factory(self.settings)() as db:
            queued = [(run.id, run.workflow_id) for run in db.scalars(select(Run).where(
                Run.status.in_(['QUEUED', 'RUNNING']), Run.kind != 'PARSE_ROUND').order_by(Run.created_at, Run.id))
                if _run_ready(run)]
        busy_workflows = {identifier for identifier in self._workflows.values() if identifier}
        submitted = 0
        for identifier, workflow_id in queued:
            if (identifier in self.inflight or workflow_id and workflow_id in busy_workflows
                    or self._deferred_until.get(identifier, 0) > time.monotonic()):
                continue
            if self.action_guard and not self.action_guard():
                self.cancel_pending()
                break
            future = self.execution_pool.submit_run(execute_queued_run, self.settings, identifier,
                                                    self.execution_pool, self.action_guard)
            self.inflight[identifier], self._workflows[identifier] = future, workflow_id
            future.add_done_callback(lambda _: self.wakeup.set())
            if workflow_id:
                busy_workflows.add(workflow_id)
            submitted += 1
            if submitted == available:
                break
        return submitted

    def run(self, stopped):
        while not stopped.is_set():
            self.wakeup.clear()
            if self.action_guard and not self.action_guard():
                self.cancel_pending()
                return
            self.dispatch()
            self.wakeup.wait(self.settings.worker_tick_seconds)

    def cancel_pending(self):
        for future in self.inflight.values():
            future.cancel()


def tick(settings=None, action_guard=None, execution_pool=None):
    settings = settings or get_settings()
    with session_factory(settings)() as db:
        if action_guard:
            db.info['action_guard'] = action_guard
        from .parsing import poll_sessions
        poll_sessions(db, settings)
        schedule_due(db)
        observe_active_parse(db, settings)
        identifiers = list(db.scalars(select(Run.id).where(Run.kind == 'PARSE_ROUND', Run.status == 'QUEUED').order_by(Run.created_at)))
    for identifier in identifiers:
        execute_queued_run(settings, identifier, execution_pool, action_guard)


def main():
    settings = get_settings()
    init_db(settings)
    engine = engine_for(settings.database_url)
    if engine.dialect.name != 'postgresql':
        raise SystemExit('生产 Worker 必须使用 PostgreSQL；SQLite 仅用于测试')
    stopped, connection_guard = threading.Event(), threading.Lock()
    for event in (signal.SIGTERM, signal.SIGINT):
        signal.signal(event, lambda *_: stopped.set())
    with advisory_lock(engine, 'ragflow-center:worker') as (locked, lock_connection):
        if not locked:
            raise SystemExit('已有 Worker 持有执行器锁，退出')
        def guard():
            with connection_guard:
                if stopped.is_set() or lock_connection.closed or lock_connection.invalidated:
                    stopped.set()
                    return False
                try:
                    lock_connection.execute(text('SELECT 1'))
                    lock_connection.commit()
                    return True
                except Exception:
                    stopped.set()
                    return False
        with session_factory(settings)() as db:
            recover_interrupted(db)
        with ExecutionPool(settings) as pool:
            dispatcher = RunDispatcher(settings, pool, guard)
            def scheduler():
                while not stopped.is_set():
                    try:
                        if not guard():
                            return
                        tick(settings, guard, pool)
                    except Exception:
                        log.error('调度检查失败；保留持久化队列等待下次检查')
                    stopped.wait(settings.worker_tick_seconds)
            thread = threading.Thread(target=scheduler, name='schedule-and-parse', daemon=True)
            from .notifications import dispatch_notifications
            notification_thread = threading.Thread(target=dispatch_notifications, args=(settings, stopped, guard),
                                                   name='notifications', daemon=True)
            thread.start()
            notification_thread.start()
            try:
                dispatcher.run(stopped)
            finally:
                stopped.set()
                dispatcher.cancel_pending()
                thread.join()
                notification_thread.join()


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    main()
