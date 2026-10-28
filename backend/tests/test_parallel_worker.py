import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text

from app.models import Run, Workflow
from app.settings import Settings
from test_worker import store


def test_execution_concurrency_defaults_environment_and_limits(tmp_path, monkeypatch):
    monkeypatch.delenv('OPS_WORKER_CONCURRENCY', raising=False)
    monkeypatch.delenv('OPS_FILE_CONCURRENCY', raising=False)
    settings = Settings(data_dir=tmp_path, master_key=Fernet.generate_key().decode(),
                        operator_password='valid-test-password')
    assert (settings.worker_concurrency, settings.file_concurrency) == (3, 4)
    monkeypatch.setenv('OPS_WORKER_CONCURRENCY', '4')
    monkeypatch.setenv('OPS_FILE_CONCURRENCY', '8')
    assert (Settings().worker_concurrency, Settings().file_concurrency) == (4, 8)
    for field, invalid, expected in [('worker_concurrency', 0, 'OPS_WORKER_CONCURRENCY'),
                                     ('worker_concurrency', 5, 'OPS_WORKER_CONCURRENCY'),
                                     ('file_concurrency', 0, 'OPS_FILE_CONCURRENCY'),
                                     ('file_concurrency', 9, 'OPS_FILE_CONCURRENCY')]:
        original = getattr(settings, field)
        setattr(settings, field, invalid)
        with pytest.raises(ValueError, match=expected):
            settings.validate()
        setattr(settings, field, original)


def test_file_pool_refills_completed_slot_immediately_and_preserves_input_order():
    from app.execution_pool import ExecutionPool
    settings = Settings(worker_concurrency=2, file_concurrency=2)
    entered = [threading.Event() for _ in range(5)]
    release_first, release_second = threading.Event(), threading.Event()
    consumed = []
    def identifiers():
        for identifier in range(5):
            consumed.append(identifier)
            yield identifier
    def work(identifier):
        entered[identifier].set()
        if identifier == 0:
            assert release_first.wait(5)
        if identifier == 1:
            assert release_second.wait(5)
        return identifier * 10
    with ExecutionPool(settings) as pool:
        result = pool.submit_run(pool.map_files, work, identifiers())
        try:
            assert entered[0].wait(3) and entered[1].wait(3)
            assert consumed == [0, 1]
            release_second.set()
            assert entered[2].wait(3), 'a completed slot must refill while the first file is still blocked'
        finally:
            release_first.set()
            release_second.set()
        assert result.result(timeout=5) == [0, 10, 20, 30, 40]


def test_file_pool_limit_is_global_and_each_coordinator_has_bounded_pending_jobs():
    from app.execution_pool import ExecutionPool
    settings = Settings(worker_concurrency=2, file_concurrency=2)
    release, full = threading.Event(), threading.Event()
    lock = threading.Lock()
    consumed = [[], []]
    submitted = [threading.Event(), threading.Event()]
    active = peak = 0
    def identifiers(owner):
        for identifier in range(6):
            consumed[owner].append(identifier)
            if len(consumed[owner]) == 2:
                submitted[owner].set()
            yield owner, identifier
    def work(value):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            if active == 2:
                full.set()
        try:
            assert release.wait(5)
            return value
        finally:
            with lock:
                active -= 1
    with ExecutionPool(settings) as pool:
        jobs = [pool.submit_run(pool.map_files, work, identifiers(owner)) for owner in range(2)]
        try:
            assert full.wait(3) and all(event.wait(3) for event in submitted)
            assert consumed == [[0, 1], [0, 1]]
            assert active == peak == 2
        finally:
            release.set()
        assert [job.result(timeout=5) for job in jobs] == [[(owner, number) for number in range(6)] for owner in range(2)]
        assert peak == 2


def test_file_failure_joins_running_jobs_before_returning_to_the_coordinator():
    from app.execution_pool import ExecutionPool
    settings = Settings(worker_concurrency=1, file_concurrency=2)
    running, release, finished = threading.Event(), threading.Event(), threading.Event()
    def work(identifier):
        if identifier == 0:
            assert running.wait(3)
            raise ValueError('failed file')
        running.set()
        assert release.wait(5)
    with ExecutionPool(settings) as pool:
        result = pool.submit_run(pool.map_files, work, [0, 1])
        result.add_done_callback(lambda _: finished.set())
        try:
            assert running.wait(3)
            assert not finished.wait(0.1), 'the coordinator must retain its locks while other file jobs finish'
        finally:
            release.set()
        with pytest.raises(ValueError, match='failed file'):
            result.result(timeout=3)


def queued_runs(factory, count):
    with factory() as db:
        db.add_all([Run(id=f'job-{number}', instance_id='rf', kind='WORKFLOW', status='QUEUED') for number in range(count)])
        db.commit()


def test_dispatcher_overlaps_with_independent_sessions_and_refills_without_poll_delay(store, monkeypatch):
    from app.execution_pool import ExecutionPool
    from app.worker import RunDispatcher
    settings, factory = store
    settings.worker_concurrency = 2
    settings.file_concurrency = 2
    settings.worker_tick_seconds = 30
    queued_runs(factory, 4)
    entered = {f'job-{number}': threading.Event() for number in range(4)}
    releases = {identifier: threading.Event() for identifier in entered}
    stopped, lock = threading.Event(), threading.Lock()
    sessions, calls = [], []
    active = peak = 0
    def process(db, run, passed_settings):
        nonlocal active, peak
        assert passed_settings is settings and db.info['execution_pool'] is pool
        with lock:
            sessions.append(db)
            calls.append(run.id)
            active += 1
            peak = max(peak, active)
        entered[run.id].set()
        try:
            assert releases[run.id].wait(5)
            run.status = 'SUCCEEDED'
            db.commit()
        finally:
            with lock:
                active -= 1
    monkeypatch.setattr('app.worker.process_run', process)
    with ExecutionPool(settings) as pool:
        dispatcher = RunDispatcher(settings, pool)
        thread = threading.Thread(target=dispatcher.run, args=(stopped,))
        thread.start()
        try:
            assert entered['job-0'].wait(3) and entered['job-1'].wait(3)
            assert peak == 2 and len({id(session) for session in sessions}) == 2
            releases['job-0'].set()
            assert entered['job-2'].wait(3), 'the next run must start before the 30 second idle poll'
            assert not releases['job-1'].is_set()
            releases['job-1'].set()
            assert entered['job-3'].wait(3)
        finally:
            stopped.set()
            dispatcher.wakeup.set()
            for release in releases.values():
                release.set()
            thread.join(timeout=5)
        assert not thread.is_alive()
    assert peak == 2 and sorted(calls) == [f'job-{number}' for number in range(4)]
    assert len({id(session) for session in sessions}) == 4


def test_dispatcher_reserves_run_id_before_the_child_claims_it(store, monkeypatch):
    from app.execution_pool import ExecutionPool
    import app.worker as worker
    settings, factory = store
    settings.worker_concurrency = 3
    queued_runs(factory, 1)
    entered, release = threading.Event(), threading.Event()
    calls = []
    original = worker.execute_queued_run
    def delayed(*args, **kwargs):
        calls.append(args[1])
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)
    def process(db, run, _):
        run.status = 'SUCCEEDED'
        db.commit()
    monkeypatch.setattr(worker, 'execute_queued_run', delayed)
    monkeypatch.setattr(worker, 'process_run', process)
    with ExecutionPool(settings) as pool:
        dispatcher = worker.RunDispatcher(settings, pool)
        try:
            assert dispatcher.dispatch() == 1 and entered.wait(3)
            assert dispatcher.dispatch() == 0
            assert dispatcher.dispatch() == 0
            assert calls == ['job-0']
        finally:
            release.set()
        assert next(iter(dispatcher.inflight.values())).result(timeout=5) is True


def test_requeued_run_is_deferred_without_delaying_other_ready_work(store, monkeypatch):
    from app.execution_pool import ExecutionPool
    from app.worker import RunDispatcher
    settings, factory = store
    settings.worker_concurrency = 1
    queued_runs(factory, 2)
    calls = []
    def process(db, run, _):
        calls.append(run.id)
        run.status = 'QUEUED' if run.id == 'job-0' else 'SUCCEEDED'
        db.commit()
    monkeypatch.setattr('app.worker.process_run', process)
    with ExecutionPool(settings) as pool:
        dispatcher = RunDispatcher(settings, pool)
        assert dispatcher.dispatch() == 1
        next(iter(dispatcher.inflight.values())).result(timeout=3)
        assert dispatcher.dispatch() == 1
        next(iter(dispatcher.inflight.values())).result(timeout=3)
        assert calls == ['job-0', 'job-1']
        assert dispatcher.dispatch() == 0


def test_unhandled_coordinator_failure_exits_for_durable_restart_recovery(store, monkeypatch):
    from app.execution_pool import ExecutionPool
    from app.worker import RunDispatcher, recover_interrupted
    settings, factory = store
    queued_runs(factory, 1)
    def crash(*_):
        raise RuntimeError('unexpected executor failure')
    monkeypatch.setattr('app.worker.process_run', crash)
    with ExecutionPool(settings) as pool:
        dispatcher = RunDispatcher(settings, pool)
        assert dispatcher.dispatch() == 1
        with pytest.raises(RuntimeError, match='unexpected executor failure'):
            next(iter(dispatcher.inflight.values())).result(timeout=3)
        with pytest.raises(RuntimeError, match='unexpected executor failure'):
            dispatcher.dispatch()
    with factory() as db:
        assert db.get(Run, 'job-0').status == 'RUNNING'
        recover_interrupted(db)
        assert db.get(Run, 'job-0').status == 'QUEUED'


def test_run_and_workflow_locks_defer_conflicts_without_failing_the_run(store, monkeypatch):
    from app.execution_pool import ExecutionPool
    from app.worker import execute_queued_run
    settings, factory = store
    settings.worker_concurrency = 3
    with factory() as db:
        db.execute(text('DROP INDEX one_active_run_per_workflow'))
        db.add(Workflow(id='shared', name='shared', instance_id='rf'))
        db.flush()
        db.add_all([Run(id=identifier, instance_id='rf', workflow_id='shared', kind='WORKFLOW', status='QUEUED')
                    for identifier in ['one', 'two']])
        db.commit()
    entered, release = threading.Event(), threading.Event()
    calls = []
    def process(db, run, _):
        calls.append(run.id)
        if run.id == 'one':
            entered.set()
            assert release.wait(5)
        run.status = 'SUCCEEDED'
        db.commit()
    monkeypatch.setattr('app.worker.process_run', process)
    with ExecutionPool(settings) as pool:
        first = pool.submit_run(execute_queued_run, settings, 'one', pool)
        try:
            assert entered.wait(3)
            assert pool.submit_run(execute_queued_run, settings, 'one', pool).result(timeout=3) is False
            assert pool.submit_run(execute_queued_run, settings, 'two', pool).result(timeout=3) is False
            with factory() as db:
                assert db.get(Run, 'two').status == 'QUEUED' and db.get(Run, 'two').error is None
        finally:
            release.set()
        assert first.result(timeout=5) is True
        assert pool.submit_run(execute_queued_run, settings, 'two', pool).result(timeout=3) is True
    assert calls == ['one', 'two']


def test_dispatcher_stops_dispatching_when_leadership_is_lost(store, monkeypatch):
    from app.execution_pool import ExecutionPool
    from app.worker import RunDispatcher
    settings, factory = store
    settings.worker_concurrency = 1
    queued_runs(factory, 2)
    leader, entered, release, stopped = (threading.Event() for _ in range(4))
    leader.set()
    calls = []
    def process(db, run, _):
        calls.append(run.id)
        entered.set()
        assert release.wait(5)
        assert db.info['action_guard']() is False
    monkeypatch.setattr('app.worker.process_run', process)
    with ExecutionPool(settings) as pool:
        dispatcher = RunDispatcher(settings, pool, leader.is_set)
        thread = threading.Thread(target=dispatcher.run, args=(stopped,))
        thread.start()
        try:
            assert entered.wait(3)
            leader.clear()
            release.set()
            dispatcher.wakeup.set()
            thread.join(timeout=3)
            assert not thread.is_alive()
            assert dispatcher.dispatch() == 0
        finally:
            stopped.set()
            release.set()
            dispatcher.wakeup.set()
            thread.join(timeout=5)
    assert calls == ['job-0']
    with factory() as db:
        assert db.get(Run, 'job-1').status == 'QUEUED'


def test_main_holds_leader_until_inflight_threads_have_finished(store, monkeypatch):
    import app.worker as worker
    from app.db import advisory_locks, engine_for
    settings, factory = store
    settings.worker_concurrency = 1
    settings.worker_tick_seconds = 30
    queued_runs(factory, 1)
    actual_engine = engine_for(settings.database_url)
    entered, release, finished, leader_released = (threading.Event() for _ in range(4))
    handlers, failures = {}, []
    connection = SimpleNamespace(closed=False, invalidated=False, execute=lambda *_: None, commit=lambda: None)
    @contextmanager
    def leader_lock(*_):
        try:
            yield True, connection
        finally:
            if not finished.is_set():
                failures.append('leader released before run completion')
            leader_released.set()
    def process(db, run, _):
        entered.set()
        assert release.wait(5)
        assert db.info['action_guard']() is False
        finished.set()
    monkeypatch.setattr(worker, 'get_settings', lambda: settings)
    monkeypatch.setattr(worker, 'init_db', lambda _: None)
    monkeypatch.setattr(worker, 'engine_for', lambda _: SimpleNamespace(dialect=SimpleNamespace(name='postgresql')))
    monkeypatch.setattr(worker, 'advisory_lock', leader_lock)
    monkeypatch.setattr(worker, 'advisory_locks', lambda _, names: advisory_locks(actual_engine, names))
    monkeypatch.setattr(worker.signal, 'signal', lambda kind, handler: handlers.setdefault(kind, handler))
    monkeypatch.setattr(worker, 'tick', lambda *_: None)
    monkeypatch.setattr(worker, 'process_run', process)
    thread = threading.Thread(target=worker.main)
    thread.start()
    try:
        assert entered.wait(3)
        handlers[worker.signal.SIGTERM]()
        assert not leader_released.is_set()
    finally:
        release.set()
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert leader_released.is_set() and not failures
