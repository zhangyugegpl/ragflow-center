from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models import Run, now
from test_worker import store


@pytest.mark.parametrize('status', ['QUEUED', 'RUNNING'])
def test_future_stage_retry_cannot_be_claimed_even_after_worker_restart(store, monkeypatch, status):
    from app.worker import execute_queued_run, recover_interrupted
    settings, factory = store
    due = (now() + timedelta(hours=1)).isoformat()
    with factory() as db:
        run = Run(id='waiting', kind='WORKFLOW', instance_id='rf', status=status,
                  result={'stage_retry': {'next_attempt_at': due}}, notification_cycle=7)
        db.add(run); db.commit()
        if status == 'RUNNING':
            recover_interrupted(db)
    monkeypatch.setattr('app.worker.process_run', lambda *_: pytest.fail('retry ran before its persisted due time'))
    assert execute_queued_run(settings, 'waiting') is False
    with factory() as db:
        run = db.get(Run, 'waiting')
        assert run.status == 'QUEUED' and run.notification_cycle == 7
        assert run.result['stage_retry']['next_attempt_at'] == due


def test_due_running_retry_is_dispatched_once_without_creating_another_run(store, monkeypatch):
    from app.execution_pool import ExecutionPool
    from app.worker import RunDispatcher
    settings, factory = store
    with factory() as db:
        db.add_all([
            Run(id='due', kind='WORKFLOW', instance_id='rf', status='RUNNING', notification_cycle=4,
                result={'stage_retry': {'next_attempt_at': (now() - timedelta(seconds=1)).isoformat()}}),
            Run(id='later', kind='WORKFLOW', instance_id='rf', status='RUNNING',
                result={'stage_retry': {'next_attempt_at': (now() + timedelta(hours=1)).isoformat()}}),
            Run(id='ordinary-running', kind='WORKFLOW', instance_id='rf', status='RUNNING'),
        ]); db.commit()
    def complete(db, run, _settings):
        assert run.id == 'due'
        run.status = 'SUCCEEDED'
        db.commit()
    monkeypatch.setattr('app.worker.process_run', complete)
    with ExecutionPool(settings) as pool:
        dispatcher = RunDispatcher(settings, pool)
        assert dispatcher.dispatch() == 1
        assert next(iter(dispatcher.inflight.values())).result(timeout=3) is True
        assert dispatcher.dispatch() == 0
    with factory() as db:
        assert db.get(Run, 'due').status == 'SUCCEEDED'
        assert db.get(Run, 'due').notification_cycle == 4
        assert len(db.scalars(select(Run)).all()) == 3


def test_due_time_is_rechecked_inside_the_run_lock(store, monkeypatch):
    from contextlib import contextmanager
    from app.worker import execute_queued_run
    settings, factory = store
    with factory() as db:
        db.add(Run(id='racing', kind='WORKFLOW', instance_id='rf', status='QUEUED'))
        db.commit()
    @contextmanager
    def moved_due(*_args, **_kwargs):
        with factory() as db:
            run = db.get(Run, 'racing')
            run.result = {'stage_retry': {'next_attempt_at': (now() + timedelta(hours=1)).isoformat()}}
            db.commit()
        yield True, None
    monkeypatch.setattr('app.worker.advisory_locks', moved_due)
    monkeypatch.setattr('app.worker.process_run', lambda *_: pytest.fail('lock-time retry gate was bypassed'))
    assert execute_queued_run(settings, 'racing') is False


@pytest.mark.parametrize('due', ['invalid', '2026-01-01T12:00:00'])
def test_invalid_persisted_retry_schedule_does_not_send_work(store, monkeypatch, due):
    from app.worker import execute_queued_run
    settings, factory = store
    with factory() as db:
        db.add(Run(id='invalid', kind='WORKFLOW', instance_id='rf', status='QUEUED',
                   result={'stage_retry': {'next_attempt_at': due}}))
        db.commit()
    monkeypatch.setattr('app.worker.process_run', lambda *_: pytest.fail('invalid due time enabled work'))
    assert execute_queued_run(settings, 'invalid') is False


@pytest.mark.parametrize('summary', [{'next_attempt_at': None, 'round': 2}, {'round': 2}])
def test_queued_manual_resume_with_a_retry_summary_and_no_due_can_execute(store, monkeypatch, summary):
    from app.worker import execute_queued_run
    settings, factory = store
    with factory() as db:
        db.add(Run(id='resumed', kind='WORKFLOW', instance_id='rf', status='QUEUED',
                   result={'stage_retry': summary}, notification_cycle=3))
        db.commit()
    def complete(db, run, _settings):
        run.status = 'SUCCEEDED'
        db.commit()
    monkeypatch.setattr('app.worker.process_run', complete)
    assert execute_queued_run(settings, 'resumed') is True
    with factory() as db:
        run = db.get(Run, 'resumed')
        assert run.status == 'SUCCEEDED' and run.notification_cycle == 3
@pytest.mark.parametrize('limit', [0, 2])
def test_managed_legacy_run_restarts_technical_write_inside_original_queue(store, limit):
    from app.worker import recover_interrupted
    from app.models import Operation
    _, factory = store
    with factory() as db:
        run = Run(kind='WORKFLOW', instance_id='rf', status='RUNNING', config_snapshot={'stage_retry_limit': limit})
        db.add(run); db.flush()
        op = Operation(run_id=run.id, step='upload', status='RUNNING', sent_at=now())
        db.add(op); db.commit()
        stamp = op.sent_at
        recover_interrupted(db)
        assert run.status == 'QUEUED'
        assert op.status == 'UNKNOWN' and op.sent_at == stamp
