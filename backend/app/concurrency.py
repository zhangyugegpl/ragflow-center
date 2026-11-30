"""Bounded child work: IDs cross threads; sessions, clients and write callbacks do not."""

from copy import deepcopy
from contextlib import contextmanager

from sqlalchemy import text

from .db import advisory_locks, session_factory
from .models import Run


@contextmanager
def resource_locks(db, names):
    """Nested recovery in the same Session reuses its already-held resource locks."""
    held = db.info.setdefault('held_resource_locks', set())
    missing = set(names) - held
    if not missing:
        yield
        return
    with advisory_locks(db.get_bind(), missing, wait=True) as (locked, connection):
        if not locked:
            raise RuntimeError('Resource lock was not acquired')
        held.update(missing)
        previous = db.info.get('action_guard')
        def guarded():
            if previous and not previous():
                return False
            if connection is None:
                return True
            if connection.closed or connection.invalidated:
                return False
            try:
                connection.execute(text('SELECT 1'))
                connection.commit()
                return True
            except Exception:
                return False
        db.info['action_guard'] = guarded
        try:
            yield
        finally:
            if previous is None:
                db.info.pop('action_guard', None)
            else:
                db.info['action_guard'] = previous
            held.difference_update(missing)


def parallel_items(db, run, settings, identifiers, action, remote_required=True):
    pool = db.info.get('execution_pool')
    if pool is None:
        return None
    identifiers = list(identifiers)
    run_id = run.id
    scope = deepcopy(db.info.get('retry_scope'))
    guard = db.info.get('action_guard')
    db.commit()

    def execute(identifier):
        from .executor import check_guard, client_for
        with session_factory(settings)() as child:
            if guard:
                child.info['action_guard'] = guard
            if scope is not None:
                child.info['retry_scope'] = deepcopy(scope)
            child.info['parallel_child'] = True
            child.info['control_run_id'] = run_id
            owner = child.get(Run, run_id)
            check_guard(child)
            remote = None
            try:
                if remote_required:
                    remote = client_for(child, owner.instance_id, settings)
                return action(child, owner, identifier, remote)
            finally:
                if remote is not None and hasattr(remote, 'close'):
                    remote.close()

    try:
        return pool.map_files(execute, identifiers)
    finally:
        # The coordinator must observe every child's receipts before the next step/finalization.
        db.expire_all()
