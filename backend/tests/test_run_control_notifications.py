from app.models import Operation
from app.notifications import record_notifications
from app.run_control import put
from test_notifications_core import context, deliveries


def test_pause_does_not_publish_a_fake_queued_or_finished_notification(context):
    db, task, _, run = context
    task.config = {**task.config, 'statuses': ['QUEUED', 'SUCCEEDED', 'STOPPED']}
    run.status = 'QUEUED'
    put(db, run, state='PAUSED')
    record_notifications(db, {run.id: {'status_changed': True, 'operations_changed': True}}, None)
    assert deliveries(db) == []
    assert run.notification_cycle == 1


def test_stop_notification_counts_only_business_operations_and_deduplicates(context):
    db, task, _, run = context
    task.config = {**task.config, 'statuses': ['STOPPED']}
    run.status = 'STOPPED'
    put(db, run, state='STOPPED')
    db.add(Operation(run_id=run.id, step='upload', status='SUCCEEDED'))
    db.flush()
    for _ in range(2):
        record_notifications(db, {run.id: {'status_changed': True, 'operations_changed': True}}, None)
    rows = deliveries(db)
    assert len(rows) == 1
    assert rows[0].snapshot['counts']['SUCCEEDED'] == 1
    assert '已停止' in rows[0].content
