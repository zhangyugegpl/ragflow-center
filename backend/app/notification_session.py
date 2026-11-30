"""Collect committed business changes without sending inside a transaction."""
from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

from .core import as_utc
from .models import Operation, Run


def mark_notification_run(session, run_id, previous_status):
    session.info.setdefault('_notification_core_updates', {}).setdefault(run_id, previous_status)


def _clear(session):
    for key in ('_notification_runs', '_notification_operations', '_notification_core_updates'):
        session.info.pop(key, None)


def _changes(session):
    changes = {}
    def add(identifier, **flags):
        row = changes.setdefault(identifier, {'status_changed': False, 'operations_changed': False})
        row.update({key: row[key] or value for key, value in flags.items()})
    for run, previous in session.info.pop('_notification_runs', {}).items():
        if inspect(run).persistent and run.status != previous:
            add(run.id, status_changed=True)
    for operation, previous in session.info.pop('_notification_operations', {}).items():
        state = inspect(operation)
        current = (operation.status, (operation.result or {}).get('superseded_by'),
                   as_utc(operation.sent_at) if operation.sent_at else None,
                   as_utc(operation.accepted_at) if operation.accepted_at else None)
        if operation.run_id and (state.deleted or state.persistent and current != previous):
            add(operation.run_id, operations_changed=True)
    for identifier, previous in session.info.pop('_notification_core_updates', {}).items():
        run = session.get(Run, identifier)
        if run and run.status != previous:
            add(identifier, status_changed=True)
    return changes


class NotificationSession(Session):
    def commit(self):
        identifier = self.info.get('control_run_id')
        run = self.get(Run, identifier) if identifier else None
        if run is not None and run.status in {'SUCCEEDED', 'FAILED', 'PARTIAL_FAILED', 'NEEDS_REVIEW', 'SKIPPED'}:
            from sqlalchemy import select
            from .run_control import check
            # Serialize accepted controls with final result/watermark publication.
            with self.no_autoflush:
                self.execute(select(Run.id).where(Run.id == identifier).with_for_update())
                check(self)
        self.flush()
        changes = _changes(self)
        if changes:
            from .notifications import record_notifications
            self.info['_recording_notifications'] = True
            try:
                record_notifications(self, changes, self.info.get('notification_settings'))
            finally:
                self.info.pop('_recording_notifications', None)
        return super().commit()

    def rollback(self):
        try:
            return super().rollback()
        finally:
            _clear(self)

    def close(self):
        try:
            return super().close()
        finally:
            _clear(self)


@event.listens_for(NotificationSession, 'before_flush')
def collect_notifications(session, flush_context, instances):
    if session.info.get('_recording_notifications'):
        return
    for item in session.new | session.dirty | session.deleted:
        state = inspect(item)
        if isinstance(item, Run):
            history = state.attrs.status.history
            if state.pending or history.has_changes():
                previous = history.deleted[0] if history.deleted else None
                session.info.setdefault('_notification_runs', {}).setdefault(item, previous)
        elif isinstance(item, Operation) and item.step not in {'_request', '_run_control'}:
            status = state.attrs.status.history
            result = state.attrs.result.history
            previous_status = status.deleted[0] if status.deleted else item.status
            previous_result = result.deleted[0] if result.deleted else item.result
            sent, accepted = state.attrs.sent_at.history, state.attrs.accepted_at.history
            old_sent = sent.deleted[0] if sent.deleted else None if sent.has_changes() else item.sent_at
            old_accepted = accepted.deleted[0] if accepted.deleted else None if accepted.has_changes() else item.accepted_at
            previous = (previous_status, (previous_result or {}).get('superseded_by'),
                        as_utc(old_sent) if old_sent else None, as_utc(old_accepted) if old_accepted else None)
            current = (item.status, (item.result or {}).get('superseded_by'),
                       as_utc(item.sent_at) if item.sent_at else None,
                       as_utc(item.accepted_at) if item.accepted_at else None)
            if state.pending or item in session.deleted or previous != current:
                session.info.setdefault('_notification_operations', {}).setdefault(item, None if state.pending else previous)
