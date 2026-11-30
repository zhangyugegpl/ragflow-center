"""Outbox invariants use a fresh SQLite database and never send a webhook."""
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.models import Base, Connection, NotificationChannel, NotificationDelivery, NotificationTask, Operation, Run, now
from app.notifications import record_notifications, render_notification, snapshot_run


@pytest.fixture
def context():
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as db:
        db.add(Connection(id='rf', name='测试实例', type='ragflow'))
        channel = NotificationChannel(id='channel', name='测试群', type='wecom', enabled=True)
        task = NotificationTask(id='task', name='测试通知', enabled=True, channel_ids=['channel'],
            enabled_since=now() - timedelta(seconds=1), config={'instance_ids': ['rf'], 'kinds': ['WORKFLOW', 'PARSE_ROUND'],
                'statuses': ['SUCCEEDED', 'FAILED'], 'child_anomalies': True, 'parse_mode': 'final'})
        run = Run(id='run', kind='WORKFLOW', instance_id='rf', status='SUCCEEDED',
            config_snapshot={'name': '冻结工作流', 'sql': 'private sql', 'api_key': 'private-secret'},
            started_at=now() - timedelta(hours=2), finished_at=now())
        db.add_all([channel, task, run])
        db.commit()
        yield db, task, channel, run
    engine.dispose()


def deliveries(db):
    db.flush()
    return list(db.scalars(select(NotificationDelivery).order_by(NotificationDelivery.created_at)))


def test_channel_name_cannot_enable_everyone_reminder_in_fixed_test_message(context):
    from app.notifications import queue_test_notification
    db, _, channel, _ = context
    channel.name = '<@all> 测试群'
    row = queue_test_notification(db, channel)
    assert '<@all>' not in row.content
    assert '＜@all＞' in row.content


def test_event_is_transactional_frozen_and_deduplicated_per_cycle(context):
    db, task, channel, run = context
    db.add_all([Operation(run_id=run.id, step='upload', status='SUCCEEDED'),
        Operation(run_id=run.id, step='upload', status='FAILED', result={'superseded_by': 'new'}),
        Operation(run_id=run.id, step='_request', status='FAILED')])
    db.flush()
    record_notifications(db, {run.id: {'status_changed': True, 'operations_changed': True}}, None)
    first = deliveries(db)[0]
    assert first.snapshot['counts'] == {'SUCCEEDED': 1, 'FAILED': 0, 'RUNNING': 0, 'PENDING': 0, 'UNKNOWN': 0}
    assert 'private-secret' not in first.content and 'private sql' not in str(first.snapshot)
    record_notifications(db, {run.id: {'status_changed': True, 'operations_changed': True}}, None)
    assert len(deliveries(db)) == 1
    run.notification_cycle = 2
    record_notifications(db, {run.id: {'status_changed': True}}, None)
    assert len(deliveries(db)) == 2
    assert first.snapshot['cycle'] == 1
    db.rollback()
    assert deliveries(db) == []


def test_enable_does_not_backfill_but_long_running_completion_does(context):
    db, task, _, run = context
    record_notifications(db, {}, None)
    assert deliveries(db) == []
    record_notifications(db, {run.id: {'operations_changed': True}}, None)
    assert deliveries(db) == []
    record_notifications(db, {run.id: {'status_changed': True}}, None)
    assert len(deliveries(db)) == 1


def test_child_anomaly_is_once_and_combines_with_status(context):
    db, _, _, run = context
    db.add(Operation(run_id=run.id, step='upload', status='FAILED', error={'message': '坏数据'}))
    db.flush()
    record_notifications(db, {run.id: {'status_changed': True, 'operations_changed': True}}, None)
    assert len(deliveries(db)) == 1
    assert '子任务异常' in deliveries(db)[0].snapshot['event_name']
    db.add(Operation(run_id=run.id, step='download', status='UNKNOWN'))
    db.flush()
    record_notifications(db, {run.id: {'operations_changed': True}}, None)
    assert len(deliveries(db)) == 1


def test_stage_retry_defers_transient_anomaly_until_final_recovery_summary(context):
    db, _, _, run = context
    run.status = 'RUNNING'
    run.config_snapshot = {**run.config_snapshot, 'stage_retry_limit': 2}
    run.result = {'stage_retry': {'stage': 'upload', 'round': 1, 'limit': 2,
                                'failed': 1, 'confirming': 0, 'manual_review': 0}}
    old = Operation(run_id=run.id, step='upload', status='FAILED', error={'message': 'temporary'})
    db.add(old); db.flush()
    record_notifications(db, {run.id: {'operations_changed': True}}, None)
    assert deliveries(db) == []
    replacement = Operation(run_id=run.id, step='upload', status='SUCCEEDED')
    db.add(replacement); db.flush()
    old.result = {'superseded_by': replacement.id}
    run.status = 'SUCCEEDED'
    run.result = {**run.result, 'retry_summary': {'recovered': 1, 'exhausted': 0, 'manual_review': 0}}
    db.flush()
    record_notifications(db, {run.id: {'status_changed': True, 'operations_changed': True}}, None)
    rows = deliveries(db)
    assert len(rows) == 1 and rows[0].notification_cycle == 1
    assert rows[0].snapshot['counts']['FAILED'] == 0
    assert rows[0].snapshot['retry_summary'] == {'recovered': 1, 'exhausted': 0, 'manual_review': 0}
    assert '自动恢复1' in rows[0].content and '重试耗尽0' in rows[0].content


@pytest.mark.parametrize('mode,expected', [('submission', 1), ('final', 1), ('both', 2)])
def test_parse_submission_and_final_use_accepted_operations(context, mode, expected):
    db, task, _, run = context
    task.config = {**task.config, 'parse_mode': mode, 'child_anomalies': False}
    run.kind = 'PARSE_ROUND'
    accepted = Operation(run_id=run.id, step='parse', status='RUNNING', accepted_at=now())
    db.add_all([accepted, Operation(run_id=run.id, step='parse', status='PENDING')])
    db.flush()
    record_notifications(db, {run.id: {'status_changed': True, 'operations_changed': True}}, None)
    assert len(deliveries(db)) == (mode in {'submission', 'both'})
    accepted.status = 'UNKNOWN'
    db.flush()
    record_notifications(db, {run.id: {'operations_changed': True}}, None)
    assert len(deliveries(db)) == (mode in {'submission', 'both'})
    accepted.status = 'SUCCEEDED'
    db.flush()
    record_notifications(db, {run.id: {'operations_changed': True}}, None)
    rows = deliveries(db)
    assert len(rows) == expected
    if mode in {'final', 'both'}:
        assert rows[-1].event_type == 'parse_final'
        assert rows[-1].snapshot['counts']['UNKNOWN'] == 0
        assert '待核对' in rows[-1].content


def test_workflow_filter_excludes_independent_runs(context):
    db, task, _, run = context
    task.config = {**task.config, 'workflow_ids': ['workflow']}
    record_notifications(db, {run.id: {'status_changed': True}}, None)
    assert deliveries(db) == []


def test_render_keeps_identity_counts_and_utf8_budget(context):
    db, _, _, run = context
    snap = snapshot_run(db, run, 'status:SUCCEEDED')
    snap['error'] = '错误' * 3000
    rendered = render_notification(snap, {'title': '{{instance_name}}', 'body': '长正文' * 400,
        'fields': ['error', 'time', 'link']})
    assert len(rendered['content'].encode()) <= 4096
    assert run.id in rendered['content'] and '第1轮' in rendered['content']
    assert '已完成0' in rendered['content'] and '待核对0' in rendered['content']
    assert rendered['warnings']


def test_business_delivery_keeps_notification_id_inside_frozen_content(context):
    db, _, _, run = context
    record_notifications(db, {run.id: {'status_changed': True}}, None)
    row = deliveries(db)[0]
    assert row.id in row.content
    assert len(row.content.encode()) <= 4096


def test_bad_stored_template_does_not_abort_business_transaction(context):
    db, task, _, run = context
    task.config = {**task.config, 'template': {'body': '{{secrets}}'}}
    record_notifications(db, {run.id: {'status_changed': True}}, None)
    db.commit()
    row = deliveries(db)[0]
    assert row.status == 'FAILED' and '模板' in row.error
    assert db.get(Run, run.id).status == 'SUCCEEDED'


def test_parse_zero_accepted_still_reports_failed_round(context):
    db, task, _, run = context
    task.config = {**task.config, 'child_anomalies': False}
    run.kind, run.status = 'PARSE_ROUND', 'FAILED'
    db.add(Operation(run_id=run.id, step='parse', status='PENDING'))
    db.flush()
    record_notifications(db, {run.id: {'status_changed': True}}, None)
    row = deliveries(db)[0]
    assert row.event_type == 'parse_final'
    assert '受理0项' in row.content and '未提交1项' in row.content


def test_parse_unconfirmed_request_does_not_claim_final_event(context):
    db, task, _, run = context
    run.kind = 'PARSE_ROUND'
    db.add_all([Operation(run_id=run.id, step='parse', status='SUCCEEDED', accepted_at=now()),
                Operation(run_id=run.id, step='parse', status='UNKNOWN', sent_at=now())])
    db.flush()
    record_notifications(db, {run.id: {'status_changed': True, 'operations_changed': True}}, None)
    assert all(row.event_type != 'parse_final' for row in deliveries(db))
    assert deliveries(db)[0].event_type == 'child_anomaly'


def test_unsubscribed_progress_never_builds_large_run_snapshot(context, monkeypatch):
    db, task, _, run = context
    task.config = {**task.config, 'child_anomalies': False}
    run.status = 'RUNNING'
    db.flush()
    def snapshot(*args):
        pytest.fail('Unsubscribed progress should not count or load all operations')
    monkeypatch.setattr('app.notifications.snapshot_run', snapshot)
    record_notifications(db, {run.id: {'operations_changed': True}}, None)
    assert deliveries(db) == []


def test_anomaly_only_parse_subscription_still_gets_final_summary(context):
    db, task, _, run = context
    task.config = {**task.config, 'statuses': [], 'child_anomalies': True, 'parse_mode': 'final'}
    run.kind = 'PARSE_ROUND'
    waiting = Operation(run_id=run.id, step='parse', status='RUNNING', accepted_at=now())
    db.add_all([Operation(run_id=run.id, step='parse', status='FAILED', accepted_at=now()), waiting])
    db.flush()
    record_notifications(db, {run.id: {'operations_changed': True}}, None)
    assert [row.event_type for row in deliveries(db)] == ['child_anomaly']
    waiting.status = 'SUCCEEDED'
    db.flush()
    record_notifications(db, {run.id: {'operations_changed': True}}, None)
    rows = deliveries(db)
    assert [row.event_type for row in rows] == ['child_anomaly', 'parse_final']
    assert rows[-1].snapshot['status'] == 'SUCCEEDED'


def test_anomaly_parse_final_can_wait_for_terminal_run_transition(context):
    db, task, _, run = context
    task.config = {**task.config, 'statuses': [], 'child_anomalies': True, 'parse_mode': 'final'}
    run.kind, run.status = 'PARSE_ROUND', 'RUNNING'
    db.add(Operation(run_id=run.id, step='parse', status='UNKNOWN', accepted_at=now()))
    db.flush()
    record_notifications(db, {run.id: {'operations_changed': True}}, None)
    op = db.scalar(select(Operation).where(Operation.run_id == run.id))
    op.status = 'SUCCEEDED'
    db.flush()
    record_notifications(db, {run.id: {'operations_changed': True}}, None)
    assert len(deliveries(db)) == 1
    run.status = 'SUCCEEDED'
    db.flush()
    record_notifications(db, {run.id: {'status_changed': True}}, None)
    assert [row.event_type for row in deliveries(db)] == ['child_anomaly', 'parse_final']
