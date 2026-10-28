"""Real database serialization for simultaneous parsing requests."""
from concurrent.futures import ThreadPoolExecutor
import threading
from uuid import uuid4

from sqlalchemy import select

from app.db import session_factory
from app.models import Connection, ParsePolicy, Run
from test_postgresql import pg_settings


def seed(pg_settings):
    factory = session_factory(pg_settings)
    instance = uuid4().hex
    with factory() as db:
        db.add(Connection(id=instance, type='ragflow', name='isolated lifecycle', config={}))
        db.flush()
        db.add(ParsePolicy(instance_id=instance, dataset_ids=['a'], enabled=True,
                           interval_minutes=10, running_threshold=20, round_limit=60))
        db.commit()
    return factory, instance


def test_postgres_simultaneous_same_library_starts_share_one_open_session(pg_settings):
    from app.models import ParseSession
    from app.parsing import start_sessions
    factory, instance = seed(pg_settings)
    barrier = threading.Barrier(2)

    def start():
        with factory() as db:
            policy = db.get(ParsePolicy, instance)
            barrier.wait(timeout=5)
            run, sessions = start_sessions(db, policy, ['a'])
            db.commit()
            return run.id, sessions[0].id

    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(start) for _ in range(2)]
        results = [future.result(timeout=15) for future in futures]
    assert len({result[1] for result in results}) == 1
    with factory() as db:
        sessions = list(db.scalars(select(ParseSession).where(ParseSession.instance_id == instance)))
        assert len(sessions) == 1
        assert sessions[0].generation == 2
        assert sessions[0].status == 'ACTIVE'
        assert db.get(ParsePolicy, instance).dataset_ids == ['a']


def test_postgres_new_library_start_returns_a_round_for_its_own_scope(pg_settings):
    from app.parsing import start_sessions
    factory, instance = seed(pg_settings)
    with factory() as db:
        policy = db.get(ParsePolicy, instance)
        first, _ = start_sessions(db, policy, ['a'])
        db.commit()
        second, sessions = start_sessions(db, policy, ['b'])
        db.commit()
        assert second.config_snapshot['dataset_ids'] == ['b'], 'new requests must not open an unrelated library round'
        assert sessions[0].last_run_id == second.id
        assert second.id != first.id
    with factory() as db:
        assert db.get(Run, first.id).config_snapshot['dataset_ids'] == ['a']
        assert db.get(ParsePolicy, instance).dataset_ids == ['a']
