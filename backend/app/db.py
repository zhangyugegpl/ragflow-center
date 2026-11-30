import hashlib
import threading
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from .models import Base, Operator
from .notification_session import NotificationSession, mark_notification_run
from .settings import get_settings


@lru_cache
def engine_for(url):
    options = {'pool_pre_ping': True, 'hide_parameters': True}
    if url.startswith('sqlite'):
        options['connect_args'] = {'check_same_thread': False}
        if url in {'sqlite://', 'sqlite:///:memory:'}:
            options['poolclass'] = StaticPool
    else:
        # Run coordinators, eight file jobs and their lock connections share this bounded pool.
        options.update(pool_size=32, max_overflow=0)
    engine = create_engine(url, **options)
    if url.startswith('sqlite'):
        @event.listens_for(engine, 'connect')
        def enforce_foreign_keys(connection, _):
            connection.execute('PRAGMA foreign_keys=ON')
    return engine


def session_factory(settings=None):
    settings = settings or get_settings()
    return sessionmaker(engine_for(settings.database_url), class_=NotificationSession, expire_on_commit=False,
                        info={'notification_settings': settings})


def init_db(settings=None):
    from .core import password_hash
    settings = settings or get_settings()
    settings.validate()
    engine = engine_for(settings.database_url)
    # A fresh MVP database is initialized once; upgrades require an explicit migration.
    Base.metadata.create_all(engine)
    _ensure_parse_retry_column(engine)
    with session_factory(settings)() as db:
        if db.get(Operator, 1) is None:
            db.add(Operator(id=1, username=settings.operator_username, password_hash=password_hash(settings.operator_password)))
            db.commit()


def _ensure_parse_retry_column(engine):
    """Apply the additive policy column while API and worker may start together."""
    inspector = inspect(engine)
    if 'parse_policies' not in inspector.get_table_names():
        return
    if 'parse_retry_limit' in {item['name'] for item in inspector.get_columns('parse_policies')}:
        return
    with engine.begin() as connection:
        if connection.dialect.name == 'postgresql':
            statement = ('ALTER TABLE parse_policies ADD COLUMN IF NOT EXISTS '
                         'parse_retry_limit INTEGER NOT NULL DEFAULT 0')
        else:
            statement = ('ALTER TABLE parse_policies ADD COLUMN '
                         'parse_retry_limit INTEGER NOT NULL DEFAULT 0')
        connection.execute(text(statement))


_locks = {}
_locks_guard = threading.Lock()


@contextmanager
def advisory_lock(engine, name):
    with advisory_locks(engine, [name]) as result:
        yield result


@contextmanager
def advisory_locks(engine, names, wait=False):
    """Hold ordered resource locks on one connection, including across Session commits."""
    names = sorted(set(names))
    keys = [int.from_bytes(hashlib.sha256(name.encode()).digest()[:8], 'big', signed=True) for name in names]
    if engine.dialect.name == 'postgresql':
        with engine.connect() as connection:
            acquired = []
            try:
                for key in keys:
                    if wait:
                        connection.execute(text('SELECT pg_advisory_lock(:key)'), {'key': key})
                    elif not connection.scalar(text('SELECT pg_try_advisory_lock(:key)'), {'key': key}):
                        break
                    acquired.append(key)
                connection.commit()
                yield len(acquired) == len(keys), connection
            finally:
                if not connection.closed and not connection.invalidated:
                    try:
                        connection.rollback()
                        for key in reversed(acquired):
                            connection.execute(text('SELECT pg_advisory_unlock(:key)'), {'key': key})
                        connection.commit()
                    except Exception:
                        connection.invalidate()
                        raise
    else:
        # SQLite is only the local test harness; deployment always uses PostgreSQL.
        with _locks_guard:
            locks = [_locks.setdefault((str(engine.url), name), threading.Lock()) for name in names]
        acquired = []
        try:
            for lock in locks:
                if not lock.acquire(blocking=wait):
                    break
                acquired.append(lock)
            yield len(acquired) == len(locks), None
        finally:
            for lock in reversed(acquired):
                lock.release()
