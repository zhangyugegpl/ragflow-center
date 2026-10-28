from app.notification_rendering import render_notification


def sample():
    return {'run_id': 'run_id', 'instance_id': 'instance_id', 'run_name': '同步任务', 'instance_name': '生产实例',
            'cycle': 1, 'status': 'PARTIAL_FAILED', 'status_name': '部分失败', 'event_time': '2026-10-27 12:00:00',
            'event_name': '运行状态变更', 'counts': {'SUCCEEDED': 118, 'FAILED': 2, 'RUNNING': 0, 'PENDING': 0, 'UNKNOWN': 0},
            'step_counts': {'upload': {'SUCCEEDED': 118, 'FAILED': 2}}, 'error': ''}


def test_dynamic_fields_cannot_inject_mentions_or_markdown_but_authored_template_keeps_formatting():
    value = sample()
    value.update(run_name='<@all> **标题** [伪链接](custom:target)', error='<@someone> <font color="warning">error</font>')
    rendered = render_notification(value, {'title': '{{run_name}}', 'body': '**自定义提醒**\n{{error}}', 'fields': ['error']})
    assert '<@' not in rendered['content'] and '<font' not in rendered['content']
    assert r'\*\*标题\*\*' in rendered['content']
    assert r'\[伪链接\]' in rendered['content']
    assert '**自定义提醒**' in rendered['content']
    assert '已完成118｜失败2' in rendered['content']


def test_detail_links_encode_markdown_parentheses_in_the_configured_url_path():
    rendered = render_notification(sample(), base_url='https://ops.example/中心(生产)')
    assert '%28' in rendered['content'] and '%29' in rendered['content']
    assert '/#runs?run_id=run_id&instance_id=instance_id' in rendered['content']
    assert '[查看运行详情](https://ops.example/' in rendered['content']


def test_step_statistics_use_the_same_chinese_names_as_run_details():
    rendered = render_notification(sample())
    assert '上传：已完成118｜失败2' in rendered['content']
    assert 'upload：' not in rendered['content']


def test_execution_context_variables_and_duration_are_display_values():
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.models import Base, Connection, Run
    from app.notification_rendering import snapshot_run

    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    event = datetime(2026, 10, 27, 4, tzinfo=timezone.utc)
    with Session(engine) as db:
        db.add(Connection(id='rf', name='测试', type='ragflow'))
        run = Run(kind='WORKFLOW', instance_id='rf', status='RUNNING', trigger='CRON', current_step='metadata',
                  started_at=event - timedelta(hours=1, minutes=7, seconds=18))
        db.add(run); db.flush()
        snapshot = snapshot_run(db, run, 'status:RUNNING', event)
        rendered = render_notification(snapshot, {'body': '{{trigger}} · {{current_step}} · {{duration}}', 'fields': ['time']})
        assert '定时触发 · 元数据 · 1小时7分18秒' in rendered['content']
        assert '耗时：1小时7分18秒' in rendered['content']
        run.finished_at = run.started_at + timedelta(seconds=5)
        assert snapshot_run(db, run, 'status:SUCCEEDED', event)['duration'] == '5秒'
        run.started_at = None
        assert snapshot_run(db, run, 'status:QUEUED', event)['duration'] == '—'
    engine.dispose()
