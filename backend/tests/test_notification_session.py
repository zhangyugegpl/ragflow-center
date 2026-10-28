from sqlalchemy import event, select, update
from datetime import datetime, timezone

from app import db as database
from app.models import Operation, Run
from test_worker import store


def recorder(monkeypatch):
    calls = []
    def capture(session, changes, settings):
        assert session.in_transaction()
        calls.append({identifier: dict(value) for identifier, value in changes.items()})
    monkeypatch.setattr('app.notifications.record_notifications', capture)
    return calls


def test_committed_new_run_records_one_event_after_multiple_flushes(store, monkeypatch):
    _, factory = store
    calls = recorder(monkeypatch)
    with factory() as db:
        run = Run(kind='WORKFLOW', instance_id='rf', status='QUEUED')
        db.add(run); db.flush(); db.flush(); db.commit()
        assert calls == [{run.id: {'status_changed': True, 'operations_changed': False}}]
        calls.clear()
        db.commit()
        assert calls == []


def test_status_and_operation_changes_are_coalesced_inside_one_commit(store, monkeypatch):
    _, factory = store
    with factory() as db:
        run = Run(kind='WORKFLOW', instance_id='rf', status='RUNNING')
        db.add(run); db.flush()
        op = Operation(run_id=run.id, step='upload', status='RUNNING')
        db.add(op); db.commit()
        calls = recorder(monkeypatch)
        run.status = 'SUCCEEDED'; op.status = 'SUCCEEDED'; db.flush(); db.commit()
        assert calls == [{run.id: {'status_changed': True, 'operations_changed': True}}]


def test_private_receipts_and_unrelated_run_fields_do_not_generate_notifications(store, monkeypatch):
    _, factory = store
    with factory() as db:
        run = Run(kind='WORKFLOW', instance_id='rf', status='SUCCEEDED')
        db.add(run); db.commit()
        calls = recorder(monkeypatch)
        db.add(Operation(run_id=run.id, step='_request', status='SUCCEEDED'))
        run.result = {'unrelated': True}
        db.commit()
        assert calls == []


def test_rolled_back_new_runs_and_nested_status_changes_are_not_replayed(store, monkeypatch):
    _, factory = store
    calls = recorder(monkeypatch)
    with factory() as db:
        run = Run(kind='WORKFLOW', instance_id='rf', status='QUEUED')
        db.add(run); db.flush(); db.rollback(); db.commit()
        assert calls == []
        run = Run(kind='WORKFLOW', instance_id='rf', status='RUNNING')
        db.add(run); db.commit(); calls.clear()
        nested = db.begin_nested()
        run.status = 'FAILED'; db.flush(); nested.rollback()
        db.commit()
        assert calls == []


def test_superseded_operation_changes_refresh_counts_without_inventing_run_status(store, monkeypatch):
    _, factory = store
    with factory() as db:
        run = Run(kind='WORKFLOW', instance_id='rf', status='FAILED')
        db.add(run); db.flush()
        op = Operation(run_id=run.id, step='metadata', status='FAILED', result={})
        db.add(op); db.commit()
        calls = recorder(monkeypatch)
        op.result = {'superseded_by': 'replacement'}
        db.commit()
        assert calls == [{run.id: {'status_changed': False, 'operations_changed': True}}]


def test_core_running_claim_has_an_explicit_event_marker(store, monkeypatch):
    _, factory = store
    with factory() as db:
        run = Run(kind='WORKFLOW', instance_id='rf', status='QUEUED')
        db.add(run); db.commit()
        calls = recorder(monkeypatch)
        db.execute(update(Run).where(Run.id == run.id).values(status='RUNNING'))
        assert hasattr(database, 'mark_notification_run'), 'Core SQL claims need an explicit event marker'
        database.mark_notification_run(db, run.id, previous_status='QUEUED')
        db.commit()
        assert calls == [{run.id: {'status_changed': True, 'operations_changed': False}}]


def test_outbox_and_business_changes_rollback_together(store, monkeypatch):
    _, factory = store
    def capture(session, changes, settings):
        for identifier in changes:
            session.add(Operation(id='test_notification_outbox', run_id=identifier, step='_request', status='SUCCEEDED'))
    monkeypatch.setattr('app.notifications.record_notifications', capture)
    with factory() as db:
        run = Run(id='atomic_run', kind='WORKFLOW', instance_id='rf', status='SUCCEEDED')
        db.add(run)
        def abort(session):
            raise RuntimeError('abort outer transaction')
        event.listen(db, 'before_commit', abort, once=True)
        try:
            db.commit()
        except RuntimeError:
            db.rollback()
    with factory() as db:
        assert db.get(Run, 'atomic_run') is None
        assert db.get(Operation, 'test_notification_outbox') is None


def test_parse_acceptance_time_changes_are_events_even_when_status_is_unchanged(store, monkeypatch):
    _, factory = store
    with factory() as db:
        run = Run(kind='PARSE_ROUND', instance_id='rf', status='SUCCEEDED')
        db.add(run); db.flush()
        op = Operation(run_id=run.id, step='parse', status='RUNNING', result={})
        db.add(op); db.commit()
        calls = recorder(monkeypatch)
        op.sent_at = datetime(2026, 10, 27, tzinfo=timezone.utc)
        op.accepted_at = op.sent_at
        db.commit()
        assert calls == [{run.id: {'status_changed': False, 'operations_changed': True}}]
