from datetime import timedelta
import threading

import pytest
from sqlalchemy import select

from app.db import engine_for, session_factory
from app.core import as_utc
from app.models import Base, NotificationChannel, NotificationDelivery, now
from app.notifications import dispatch_once, queue_test_notification, retry_deliveries
from app.settings import Settings


@pytest.fixture
def queue(tmp_path):
    settings = Settings(database_url='sqlite:///' + (tmp_path / 'notifications.sqlite').as_posix())
    Base.metadata.create_all(engine_for(settings.database_url))
    with session_factory(settings)() as db:
        channel = NotificationChannel(name='隔离测试群', enabled=True, type='wecom')
        db.add(channel)
        db.flush()
        delivery = queue_test_notification(db, channel)
        db.commit()
        yield settings, delivery.id, channel.id
    engine_for(settings.database_url).dispose()


def get_delivery(settings, identifier):
    with session_factory(settings)() as db:
        return db.get(NotificationDelivery, identifier)


def test_business_mention_all_freezes_and_retries_one_text_request_with_counts(queue, monkeypatch):
    import json
    import httpx
    from cryptography.fernet import Fernet
    from app.core import encrypt_secrets
    from app.integrations.notifications import webhook_identity
    from app.models import Connection, NotificationTask, Operation, Run
    from app.notifications import record_notifications

    settings, old_id, channel_id = queue
    settings.master_key = Fernet.generate_key().decode()
    webhook = 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=isolated-mention-test'
    with session_factory(settings)() as db:
        db.get(NotificationDelivery, old_id).status = 'CANCELLED'
        channel = db.get(NotificationChannel, channel_id)
        channel.secrets_encrypted = encrypt_secrets({'webhook_url': webhook}, settings)
        channel.endpoint_fingerprint = webhook_identity(webhook)
        channel.config = {'verify_tls': True, 'timeout_seconds': 10}
        db.add(Connection(id='rf', name='隔离实例', type='ragflow'))
        run = Run(id='run_e2e', instance_id='rf', kind='WORKFLOW', status='PARTIAL_FAILED',
                  config_snapshot={'name': '批量同步'}, started_at=now(), finished_at=now())
        task = NotificationTask(name='隔离全员提醒', enabled=True, channel_ids=[channel_id],
            enabled_since=now() - timedelta(seconds=1), config={'instance_ids': ['rf'], 'kinds': ['WORKFLOW'],
                'statuses': ['PARTIAL_FAILED'], 'template': {'title': '{{run_name}}',
                    'body': '详情' * 350 + '\n<@all>', 'fields': []}})
        db.add_all([run, task]); db.flush()
        db.add_all([Operation(run_id=run.id, step='upload', status='SUCCEEDED'),
                    Operation(run_id=run.id, step='upload', status='SUCCEEDED'),
                    Operation(run_id=run.id, step='upload', status='FAILED')])
        db.flush()
        record_notifications(db, {run.id: {'status_changed': True}}, settings)
        row = db.scalar(select(NotificationDelivery).where(NotificationDelivery.run_id == run.id))
        identifier, frozen = row.id, row.content
        assert frozen.startswith('<@all>\n') and len(frozen.encode('utf-8')) <= 2048
        task.config = {**task.config, 'template': {'body': '新模板不改变已排队的消息'}}
        db.commit()

    requests = []
    original = httpx.Client
    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={'errcode': 0, 'errmsg': 'ok'})
    monkeypatch.setattr(httpx, 'Client', lambda **kwargs: original(**kwargs, transport=httpx.MockTransport(handler)))
    assert dispatch_once(settings)
    assert len(requests) == 1
    message = requests[0]
    assert set(message) == {'msgtype', 'text'} and message['msgtype'] == 'text'
    assert message['text']['mentioned_list'] == ['@all']
    assert message['text']['content'] == frozen.replace('<@all>', '').strip()
    assert 'run_e2e' in message['text']['content'] and identifier in message['text']['content']
    assert '运行状态：部分失败' in message['text']['content'] and '已完成2｜失败1' in message['text']['content']
    assert '新模板' not in message['text']['content']
    with session_factory(settings)() as db:
        row = db.get(NotificationDelivery, identifier)
        assert row.status == 'SUCCEEDED' and row.attempt_count == 1 and row.content == frozen
        assert len(db.get(NotificationChannel, channel_id).rate_timestamps) == 1
        assert retry_deliveries(db, [row])['updated_count'] == 1
        db.commit()
    assert dispatch_once(settings)
    assert requests == [message, message]
    with session_factory(settings)() as db:
        row = db.get(NotificationDelivery, identifier)
        assert row.status == 'SUCCEEDED' and len(row.attempt_log) == 2 and row.retry_count == 1
        assert len(db.get(NotificationChannel, channel_id).rate_timestamps) == 2
        assert len(list(db.scalars(select(Run)))) == 1
        assert len(list(db.scalars(select(NotificationDelivery)))) == 2


def test_sender_retries_at_most_three_and_keeps_audit(queue):
    settings, identifier, _ = queue
    calls = []
    def sender(channel, settings, content):
        calls.append(content)
        return {'status': 'UNKNOWN', 'retryable': True, 'error': 'timeout https://host?key=secret', 'provider_code': 'timeout'}
    current = now()
    for index in range(4):
        dispatch_once(settings, sender=sender, current=current + timedelta(seconds=index * 20))
    row = get_delivery(settings, identifier)
    assert row.status == 'UNKNOWN' and row.attempt_count == 3
    assert len(calls) == 3 and len(row.attempt_log) == 3
    assert len(set(calls)) == 1 and 'secret' not in row.error
    with session_factory(settings)() as db:
        row = db.get(NotificationDelivery, identifier)
        assert retry_deliveries(db, [row]) == {'updated_count': 1, 'skipped_count': 0}
        db.commit()
    dispatch_once(settings, sender=lambda *args: {'status': 'SUCCEEDED'}, current=current + timedelta(seconds=90))
    row = get_delivery(settings, identifier)
    assert row.status == 'SUCCEEDED' and row.attempt_count == 1
    assert len(row.attempt_log) == 4 and row.retry_count == 1


def test_shared_endpoint_reserves_twenty_requests_persistently(queue):
    settings, identifier, channel_id = queue
    with session_factory(settings)() as db:
        channel = db.get(NotificationChannel, channel_id)
        for _ in range(20):
            queue_test_notification(db, channel)
        db.commit()
    current, calls = now(), []
    def sender(*args):
        calls.append(1)
        return {'status': 'SUCCEEDED'}
    for _ in range(21):
        dispatch_once(settings, sender=sender, current=current)
    assert len(calls) == 20
    dispatch_once(settings, sender=sender, current=current + timedelta(seconds=61))
    assert len(calls) == 21


def test_expired_lease_recovers_without_resetting_attempt_count(queue):
    settings, identifier, _ = queue
    with session_factory(settings)() as db:
        row = db.get(NotificationDelivery, identifier)
        row.status, row.attempt_count, row.lease_token = 'SENDING', 2, 'abandoned'
        row.lease_expires_at = now() - timedelta(seconds=1)
        row.attempt_log = [{'status': 'UNKNOWN'}, {'status': 'SENDING'}]
        db.commit()
    dispatch_once(settings, sender=lambda *args: {'status': 'SUCCEEDED'})
    row = get_delivery(settings, identifier)
    assert row.status == 'SUCCEEDED' and row.attempt_count == 3
    assert row.attempt_log[1]['status'] == 'UNKNOWN'


def test_disabled_channel_is_cancelled_without_network(queue):
    settings, identifier, channel_id = queue
    with session_factory(settings)() as db:
        db.get(NotificationChannel, channel_id).enabled = False
        db.get(NotificationDelivery, identifier).event_type = 'status:SUCCEEDED'
        db.commit()
    def sender(*args):
        pytest.fail('Disabled channel must never be sent')
    dispatch_once(settings, sender=sender)
    assert get_delivery(settings, identifier).status == 'CANCELLED'


def test_explicit_test_can_validate_disabled_channel(queue):
    settings, identifier, channel_id = queue
    with session_factory(settings)() as db:
        db.get(NotificationChannel, channel_id).enabled = False
        db.commit()
    calls = []
    def sender(*args):
        calls.append(1)
        return {'status': 'SUCCEEDED'}
    dispatch_once(settings, sender=sender)
    assert len(calls) == 1
    assert get_delivery(settings, identifier).status == 'SUCCEEDED'


def test_sender_persists_claim_before_network_and_ignores_lost_lease_result(queue):
    settings, identifier, _ = queue
    def sender(*args):
        with session_factory(settings)() as db:
            row = db.get(NotificationDelivery, identifier)
            assert row.status == 'SENDING' and row.attempt_count == 1 and row.lease_token
            row.lease_token = 'new-owner'
            db.commit()
        return {'status': 'SUCCEEDED'}
    dispatch_once(settings, sender=sender)
    row = get_delivery(settings, identifier)
    assert row.status == 'SENDING' and row.lease_token == 'new-owner'


def test_disable_gate_cancels_claim_before_network(queue, monkeypatch):
    from app import notifications
    settings, identifier, channel_id = queue
    claimed = threading.Event()
    original = notifications._claim
    def claim(*args):
        result = original(*args)
        claimed.set()
        return result
    monkeypatch.setattr(notifications, '_claim', claim)
    calls, errors = [], []
    def dispatch():
        try:
            dispatch_once(settings, sender=lambda *args: calls.append(1) or {'status': 'SUCCEEDED'})
        except Exception as error:
            errors.append(error)
    with notifications.notification_guard(settings, channel_ids=[channel_id]):
        thread = threading.Thread(target=dispatch)
        thread.start()
        assert claimed.wait(5)
        with session_factory(settings)() as db:
            db.get(NotificationChannel, channel_id).enabled = False
            notifications.cancel_pending_deliveries(db, channel_ids=[channel_id])
            db.commit()
    thread.join(5)
    assert not thread.is_alive() and errors == [] and calls == []
    assert get_delivery(settings, identifier).status == 'CANCELLED'


def test_rotated_webhook_cannot_receive_old_frozen_delivery(queue):
    settings, identifier, channel_id = queue
    with session_factory(settings)() as db:
        row = db.get(NotificationDelivery, identifier)
        row.status = 'FAILED'
        db.get(NotificationChannel, channel_id).endpoint_fingerprint = 'rotated-target'
        db.commit()
    with session_factory(settings)() as db:
        row = db.get(NotificationDelivery, identifier)
        assert retry_deliveries(db, [row]) == {'updated_count': 0, 'skipped_count': 1}
        row.status = 'PENDING'
        db.commit()
    def sender(*args):
        pytest.fail('An old event must not be sent to the changed destination')
    dispatch_once(settings, sender=sender)
    assert get_delivery(settings, identifier).status == 'CANCELLED'


def test_sent_at_records_response_time_instead_of_claim_time(queue, monkeypatch):
    settings, identifier, _ = queue
    claimed = now()
    completed = claimed + timedelta(seconds=9)
    timestamps = iter([claimed, claimed, completed])
    monkeypatch.setattr('app.notifications.now', lambda: next(timestamps))
    dispatch_once(settings, sender=lambda *args: {'status': 'SUCCEEDED'})
    assert as_utc(get_delivery(settings, identifier).sent_at) == completed


@pytest.mark.parametrize('reason', ['guard', 'lease'])
def test_waiting_for_management_gate_never_sends_without_guard_and_lease(queue, monkeypatch, reason):
    from app import notifications
    settings, identifier, channel_id = queue
    claimed = threading.Event()
    permitted = threading.Event()
    permitted.set()
    original = notifications._claim
    def claim(*args):
        result = original(*args)
        claimed.set()
        return result
    monkeypatch.setattr(notifications, '_claim', claim)
    calls, errors = [], []
    def dispatch():
        try:
            dispatch_once(settings, guard=permitted.is_set,
                sender=lambda *args: calls.append(1) or {'status': 'SUCCEEDED'})
        except Exception as error:
            errors.append(error)
    with notifications.notification_guard(settings, channel_ids=[channel_id]):
        thread = threading.Thread(target=dispatch)
        thread.start()
        assert claimed.wait(5)
        if reason == 'guard':
            permitted.clear()
        else:
            with session_factory(settings)() as db:
                row = db.get(NotificationDelivery, identifier)
                row.lease_expires_at = now() - timedelta(seconds=1)
                db.commit()
    thread.join(5)
    assert not thread.is_alive() and errors == [] and calls == []
    row = get_delivery(settings, identifier)
    assert row.status == 'PENDING' and row.attempt_count == 0
    assert row.lease_token is None and row.lease_expires_at is None
    assert row.attempt_log[-1]['outcome'] == 'NOT_SENT'
    assert '未发送' in row.attempt_log[-1]['error']


def test_rate_limit_uses_real_send_time_after_waiting_for_gate(queue, monkeypatch):
    from app import notifications
    settings, _, channel_id = queue
    with session_factory(settings)() as db:
        channel = db.get(NotificationChannel, channel_id)
        channel.config = {'timeout_seconds': 120}
        for _ in range(20):
            queue_test_notification(db, channel)
        db.commit()
    clock = [now() + timedelta(seconds=1)]
    monkeypatch.setattr(notifications, 'now', lambda: clock[0])
    claimed = threading.Event()
    original = notifications._claim
    def claim(*args):
        result = original(*args)
        claimed.set()
        return result
    monkeypatch.setattr(notifications, '_claim', claim)
    calls, errors = [], []
    def sender(*args):
        calls.append(clock[0])
        return {'status': 'SUCCEEDED'}
    def dispatch():
        try:
            dispatch_once(settings, sender=sender)
        except Exception as error:
            errors.append(error)
    with notifications.notification_guard(settings, channel_ids=[channel_id]):
        thread = threading.Thread(target=dispatch)
        thread.start()
        assert claimed.wait(5)
        clock[0] += timedelta(seconds=61)
    thread.join(5)
    assert not thread.is_alive() and not errors
    for _ in range(20):
        dispatch_once(settings, sender=sender)
    assert len(calls) == 20
    assert set(calls) == {clock[0]}
