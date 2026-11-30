import hashlib
from contextlib import contextmanager

import pytest
from sqlalchemy import select

from test_api import PREFIX, client, connection, login


BASE = PREFIX + '/notifications'
WEBHOOK = 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=private-notification-key'


def create_channel(client, suffix='', **changes):
    payload = {'name': '企业群' + suffix, 'type': 'wecom', 'enabled': True,
               'config': {'verify_tls': True, 'timeout_seconds': 10},
               'secrets': {'webhook_url': WEBHOOK + suffix}}
    payload.update(changes)
    response = client.post(BASE + '/channels', json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def task_payload(client, channel_id, **changes):
    payload = {'name': '失败通知', 'enabled': True, 'channel_ids': [channel_id],
               'instance_ids': [connection(client)], 'workflow_ids': [], 'kinds': ['WORKFLOW'],
               'statuses': ['FAILED'], 'child_anomalies': False, 'parse_mode': 'final',
               'template': {'title': '{{instance_name}}｜{{run_name}}', 'body': '通知原因：{{event_name}}',
                            'fields': ['step_counts', 'error', 'time', 'link']}, 'base_url': ''}
    payload.update(changes)
    return payload


def create_task(client, payload):
    response = client.post(BASE + '/tasks', json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def test_notification_routes_use_login_csrf_and_origin(client):
    assert client.get(BASE + '/channels').status_code == 401
    login(client)
    token = client.headers.pop('X-CSRF-Token')
    assert client.post(BASE + '/channels', json={}).status_code == 403
    client.headers['X-CSRF-Token'] = token
    client.headers['Origin'] = 'https://evil.test'
    assert client.post(BASE + '/channels', json={}).status_code == 403


def test_channel_credentials_are_encrypted_hidden_and_identity_unique(client):
    login(client)
    channel = create_channel(client)
    assert channel['secret_configured'] is True
    assert 'private-notification-key' not in str(channel)
    assert channel['config'] == {'verify_tls': True, 'timeout_seconds': 10}
    from app.models import NotificationChannel
    with client.app.state.session_factory() as db:
        stored = db.get(NotificationChannel, channel['id'])
        assert 'private-notification-key' not in stored.secrets_encrypted
        assert stored.endpoint_fingerprint == hashlib.sha256(b'private-notification-key').hexdigest()
    duplicate = client.post(BASE + '/channels', json={'name': '重复群', 'type': 'wecom', 'enabled': True,
        'config': {}, 'secrets': {'webhook_url': WEBHOOK}})
    assert duplicate.status_code == 409
    changed = client.patch(BASE + '/channels/' + channel['id'], json={'name': '新名称', 'secrets': {}})
    assert changed.status_code == 200 and changed.json()['secret_configured'] is True
    assert 'private-notification-key' not in client.get(BASE + '/channels').text


@pytest.mark.parametrize('changes', [
    {'type': 'email'}, {'enabled': 'true'}, {'name': ' '},
    {'config': {'webhook_url': WEBHOOK}}, {'config': {'timeout_seconds': 0}},
    {'config': {'verify_tls': 'false'}},
    {'config': {'verify_tls': False, 'ca_bundle_name': '../secret.pem'}},
    {'secrets': {'webhook_url': WEBHOOK + '&key=another'}}, {'secrets': {'webhook_url': WEBHOOK, 'password': 'x'}},
])
def test_channel_write_strictly_rejects_unsupported_or_unsafe_input(client, changes):
    login(client)
    payload = {'name': 'group', 'type': 'wecom', 'enabled': True, 'config': {}, 'secrets': {'webhook_url': WEBHOOK}}
    payload.update(changes)
    assert client.post(BASE + '/channels', json=payload).status_code == 422


def test_channel_accepts_an_internal_proxy_webhook(client):
    login(client)
    webhook = 'http://192.0.2.10:8080/custom/webhook?key=proxy-private-key'
    response = client.post(BASE + '/channels', json={
        'name': '代理群', 'type': 'wecom', 'enabled': True, 'config': {},
        'secrets': {'webhook_url': webhook}})
    assert response.status_code == 201, response.text
    assert webhook not in response.text
    assert response.json()['secret_configured'] is True


def test_preview_is_read_only_and_test_delivery_is_only_queued(client, monkeypatch):
    login(client)
    item = create_channel(client, enabled=False)
    payload = task_payload(client, item['id'])
    from app.models import NotificationDelivery, Run
    monkeypatch.setattr('app.integrations.notifications.send_notification', lambda *a, **kw: pytest.fail('must not send'))
    response = client.post(BASE + '/preview', json={'task': payload})
    assert response.status_code == 200, response.text
    assert response.json()['sample'] is True
    assert {'content', 'title', 'sample', 'warnings'} <= response.json().keys()
    with client.app.state.session_factory() as db:
        assert db.scalars(select(NotificationDelivery)).all() == []
        assert db.scalars(select(Run)).all() == []
    response = client.post(BASE + '/channels/' + item['id'] + '/test')
    assert response.status_code == 202, response.text
    assert response.json()['status'] == 'PENDING'
    with client.app.state.session_factory() as db:
        delivery = db.get(NotificationDelivery, response.json()['delivery_id'])
        assert delivery.task_id is None and delivery.event_type == 'test'
        assert delivery.status == 'PENDING' and delivery.attempt_count == 0
        assert 'private-notification-key' not in delivery.content
        assert db.scalars(select(Run)).all() == []


def test_task_references_scope_templates_and_required_fields_are_validated(client):
    login(client)
    item = create_channel(client)
    payload = task_payload(client, item['id'])
    for changes in [ {'channel_ids': ['missing']}, {'instance_ids': []}, {'instance_ids': ['missing']},
                     {'kinds': ['NOT_A_KIND']}, {'statuses': ['NOT_A_STATUS']},
                     {'template': {'title': '{{password}}', 'body': '', 'fields': []}},
                     {'base_url': 'https://user:password@service.test'}, {'base_url': 'javascript:alert(1)'}]:
        response = client.post(BASE + '/tasks', json={**payload, **changes})
        assert response.status_code in {404, 422}, (changes, response.text)
    other_instance = connection(client, 'another')
    from app.models import Workflow
    with client.app.state.session_factory() as db:
        workflow = Workflow(name='other', instance_id=other_instance, config={})
        db.add(workflow); db.commit(); workflow_id = workflow.id
    assert client.post(BASE + '/tasks', json={**payload, 'workflow_ids': [workflow_id]}).status_code == 422
    saved = create_task(client, payload)
    assert saved['instance_ids'] == payload['instance_ids'] and saved['enabled_since']
    assert 'config' not in saved


def test_soft_delete_and_disable_cancel_pending_and_preserve_history(client):
    login(client)
    item = create_channel(client)
    task = create_task(client, task_payload(client, item['id']))
    from app.models import NotificationChannel, NotificationDelivery, NotificationTask
    with client.app.state.session_factory() as db:
        snapshot = {'endpoint_fingerprint': db.get(NotificationChannel, item['id']).endpoint_fingerprint}
        queued = NotificationDelivery(task_id=task['id'], channel_id=item['id'], event_key='queued',
                                      event_type='STATUS', content='frozen', status='PENDING', snapshot=snapshot)
        sent = NotificationDelivery(task_id=task['id'], channel_id=item['id'], event_key='sent',
                                    event_type='STATUS', content='sent', status='SUCCEEDED', snapshot=snapshot)
        db.add_all([queued, sent]); db.commit(); queued_id, sent_id = queued.id, sent.id
    assert client.delete(BASE + '/channels/' + item['id']).status_code == 409
    assert client.patch(BASE + '/tasks/' + task['id'], json={'enabled': False}).status_code == 200
    with client.app.state.session_factory() as db:
        assert db.get(NotificationDelivery, queued_id).status == 'CANCELLED'
        assert db.get(NotificationDelivery, sent_id).status == 'SUCCEEDED'
    assert client.delete(BASE + '/tasks/' + task['id']).status_code == 200
    assert client.get(BASE + '/tasks').json()['items'] == []
    assert client.patch(BASE + '/tasks/' + task['id'], json={'enabled': True}).status_code == 404
    assert client.delete(BASE + '/channels/' + item['id']).status_code == 200
    with client.app.state.session_factory() as db:
        assert db.get(NotificationTask, task['id']).deleted_at
        assert db.get(NotificationChannel, item['id']).deleted_at
        assert db.get(NotificationChannel, item['id']).endpoint_fingerprint is None
    assert client.get(BASE + '/deliveries/' + sent_id).json()['content'] == 'sent'


@pytest.mark.parametrize('page_size', [20, 50, 100])
def test_notification_lists_use_allowed_pagination(client, page_size):
    login(client)
    for resource in ['channels', 'tasks', 'deliveries']:
        response = client.get(BASE + '/' + resource, params={'page': 1, 'page_size': page_size})
        assert response.status_code == 200, response.text
        assert response.json() == {'items': [], 'page': 1, 'page_size': page_size, 'total': 0, 'has_more': False}
        assert client.get(BASE + '/' + resource, params={'page_size': 30}).status_code == 422


def test_task_bulk_uses_server_filters_across_pages_and_rejects_ambiguous_selection(client):
    login(client)
    item = create_channel(client)
    first = create_task(client, task_payload(client, item['id'], name='match first'))
    second = create_task(client, task_payload(client, item['id'], name='skip second'))
    response = client.post(BASE + '/tasks/bulk', json={'action': 'disable', 'all_matching': True, 'filters': {'name': 'match'}})
    assert response.status_code == 200 and response.json() == {'updated_count': 1, 'skipped_count': 0}
    rows = client.get(BASE + '/tasks').json()['items']
    assert {row['id']: row['enabled'] for row in rows} == {first['id']: False, second['id']: True}
    for payload in [{'action': 'disable'}, {'action': 'disable', 'task_ids': [first['id']], 'all_matching': True},
                    {'action': 'disable', 'all_matching': True, 'filters': {'status': 'FAILED'}},
                    {'action': 'disable', 'task_ids': [first['id'], first['id']]}]:
        assert client.post(BASE + '/tasks/bulk', json=payload).status_code == 422


def test_delivery_retry_reuses_id_content_and_audit_and_skips_inflight(client):
    login(client)
    item = create_channel(client)
    task = create_task(client, task_payload(client, item['id']))
    from app.models import NotificationChannel, NotificationDelivery
    with client.app.state.session_factory() as db:
        snapshot = {'endpoint_fingerprint': db.get(NotificationChannel, item['id']).endpoint_fingerprint}
        deliveries = [NotificationDelivery(task_id=task['id'], channel_id=item['id'], event_key=status,
            event_type='STATUS', content='frozen-' + status, status=status, attempt_count=3,
            attempt_log=[{'status': status}], snapshot=snapshot) for status in ['FAILED', 'UNKNOWN', 'SENDING']]
        db.add_all(deliveries); db.commit(); ids = [d.id for d in deliveries]
    response = client.post(BASE + '/deliveries/retry', json={'all_matching': True, 'filters': {'task_id': task['id']}})
    assert response.status_code == 200, response.text
    assert response.json() == {'updated_count': 2, 'skipped_count': 1}
    detail = client.get(BASE + '/deliveries/' + ids[0]).json()
    assert detail['content'] == 'frozen-FAILED' and detail['status'] == 'PENDING'
    assert detail['attempt_count'] == 0 and detail['attempt_log'] == [{'status': 'FAILED'}]
    assert {'run_id', 'instance_id', 'snapshot', 'event_at', 'notification_cycle', 'event_type'} <= detail.keys()
    assert client.post(BASE + '/deliveries/retry', json={}).status_code == 422


def test_channel_disable_and_webhook_change_cancel_already_queued_messages(client):
    login(client)
    item = create_channel(client)
    from app.models import NotificationDelivery
    for changes in [{'enabled': False}, {'enabled': True, 'secrets': {'webhook_url': WEBHOOK + '-new'}}]:
        response = client.post(BASE + '/channels/' + item['id'] + '/test')
        assert response.status_code == 202
        delivery_id = response.json()['delivery_id']
        assert client.patch(BASE + '/channels/' + item['id'], json=changes).status_code == 200
        with client.app.state.session_factory() as db:
            assert db.get(NotificationDelivery, delivery_id).status == 'CANCELLED'


def test_all_matching_filters_include_every_page_and_keep_instance_scope(client):
    login(client)
    item = create_channel(client)
    payload = task_payload(client, item['id'])
    other_instance = connection(client, 'other instance')
    from app.models import NotificationTask
    with client.app.state.session_factory() as db:
        db.add_all([NotificationTask(name='范围' + str(index), enabled=True, channel_ids=[item['id']],
            config={key: value for key, value in payload.items() if key not in {'name', 'enabled', 'channel_ids'}})
            for index in range(25)])
        db.add(NotificationTask(name='范围外', enabled=True, channel_ids=[item['id']],
            config={**{key: value for key, value in payload.items() if key not in {'name', 'enabled', 'channel_ids'}},
                    'instance_ids': [other_instance]}))
        db.commit()
    filters = {'instance_id': payload['instance_ids'][0], 'enabled': True}
    first = client.get(BASE + '/tasks', params={**filters, 'page_size': 20}).json()
    assert first['total'] == 25 and len(first['items']) == 20 and first['has_more'] is True
    second = client.get(BASE + '/tasks', params={**filters, 'page': 2, 'page_size': 20}).json()
    assert len(second['items']) == 5 and second['has_more'] is False
    response = client.post(BASE + '/tasks/bulk', json={'action': 'disable', 'all_matching': True, 'filters': filters})
    assert response.json() == {'updated_count': 25, 'skipped_count': 0}
    remaining = client.get(BASE + '/tasks', params={'enabled': True}).json()['items']
    assert len(remaining) == 1 and remaining[0]['instance_ids'] == [other_instance]


def test_preview_with_run_id_refuses_run_outside_instance_scope(client):
    login(client)
    item = create_channel(client)
    payload = task_payload(client, item['id'])
    other_instance = connection(client, 'another instance')
    from app.models import Run
    with client.app.state.session_factory() as db:
        run = Run(kind='WORKFLOW', instance_id=other_instance, status='FAILED')
        db.add(run); db.commit(); run_id = run.id
    assert client.post(BASE + '/preview', json={'task': payload, 'run_id': run_id}).status_code == 422


def test_instance_delete_requires_removing_notification_reference_even_when_disabled(client):
    login(client)
    item = create_channel(client)
    payload = task_payload(client, item['id'], enabled=False)
    task = create_task(client, payload)
    instance_id = payload['instance_ids'][0]
    response = client.delete(PREFIX + '/connections/' + instance_id)
    assert response.status_code == 409
    assert response.json()['error']['code'] == 'CONNECTION_IN_USE'
    assert client.delete(BASE + '/tasks/' + task['id']).status_code == 200
    assert client.delete(PREFIX + '/connections/' + instance_id).status_code == 200


@pytest.mark.parametrize('action', ['task_disable', 'task_delete', 'task_bulk', 'channel_disable', 'channel_delete'])
def test_stop_actions_commit_while_the_sender_guard_is_held(client, monkeypatch, action):
    login(client)
    item = create_channel(client)
    task = create_task(client, task_payload(client, item['id'])) if action.startswith('task') else None
    from app.models import NotificationChannel, NotificationTask
    checked = []
    @contextmanager
    def guard(settings, task_ids=None, channel_ids=None):
        assert task_ids == [task['id']] if task else channel_ids == [item['id']]
        yield
        with client.app.state.session_factory() as db:
            record = db.get(NotificationTask, task['id']) if task else db.get(NotificationChannel, item['id'])
            assert record.enabled is False
            if action.endswith('delete'):
                assert record.deleted_at
        checked.append(True)
    monkeypatch.setattr('app.routes.notifications.notification_guard', guard)
    if action == 'task_bulk':
        response = client.post(BASE + '/tasks/bulk', json={'action': 'disable', 'task_ids': [task['id']]})
    elif action.endswith('delete'):
        response = client.delete(BASE + ('/tasks/' + task['id'] if task else '/channels/' + item['id']))
    else:
        response = client.patch(BASE + ('/tasks/' + task['id'] if task else '/channels/' + item['id']), json={'enabled': False})
    assert response.status_code == 200, response.text
    assert checked == [True]


def test_child_anomaly_trigger_can_be_selected_without_run_statuses(client):
    login(client)
    item = create_channel(client)
    payload = task_payload(client, item['id'], statuses=[], child_anomalies=True)
    assert create_task(client, payload)['statuses'] == []
    assert client.post(BASE + '/tasks', json={**payload, 'child_anomalies': False}).status_code == 422


def test_task_list_exposes_most_recent_successful_send(client):
    from datetime import timedelta
    from app.models import NotificationChannel, NotificationDelivery, now
    login(client)
    item = create_channel(client)
    task = create_task(client, task_payload(client, item['id']))
    current = now()
    with client.app.state.session_factory() as db:
        snapshot = {'endpoint_fingerprint': db.get(NotificationChannel, item['id']).endpoint_fingerprint}
        for index, (status, sent_at) in enumerate([('SUCCEEDED', current - timedelta(hours=1)),
                                                  ('SUCCEEDED', current), ('FAILED', current + timedelta(hours=1))]):
            db.add(NotificationDelivery(task_id=task['id'], channel_id=item['id'], event_key='recent' + str(index),
                                       event_type='status:FAILED', status=status, sent_at=sent_at, snapshot=snapshot))
        db.commit()
    saved = client.get(BASE + '/tasks').json()['items'][0]
    from datetime import datetime
    assert datetime.fromisoformat(saved['last_sent_at']) == current


def test_historical_delivery_cannot_retry_into_a_replacement_webhook(client):
    login(client)
    item = create_channel(client)
    response = client.post(BASE + '/channels/' + item['id'] + '/test')
    delivery_id = response.json()['delivery_id']
    from app.models import NotificationDelivery
    with client.app.state.session_factory() as db:
        delivery = db.get(NotificationDelivery, delivery_id)
        delivery.status = 'FAILED'
        db.commit()
    assert client.patch(BASE + '/channels/' + item['id'], json={'secrets': {'webhook_url': WEBHOOK + '-new'}}).status_code == 200
    response = client.post(BASE + '/deliveries/retry', json={'delivery_ids': [delivery_id]})
    assert response.status_code == 200
    assert response.json() == {'updated_count': 0, 'skipped_count': 1}


def test_task_can_always_be_disabled_after_its_workflow_was_deleted(client):
    login(client)
    item = create_channel(client)
    payload = task_payload(client, item['id'])
    from app.models import Workflow
    with client.app.state.session_factory() as db:
        workflow = Workflow(name='可删除工作流', instance_id=payload['instance_ids'][0], config={})
        db.add(workflow); db.commit(); workflow_id = workflow.id
    task = create_task(client, {**payload, 'workflow_ids': [workflow_id]})
    assert client.delete(PREFIX + '/workflows/' + workflow_id).status_code == 200
    response = client.patch(BASE + '/tasks/' + task['id'], json={'enabled': False})
    assert response.status_code == 200, response.text
    assert response.json()['enabled'] is False


@pytest.mark.parametrize('value', [
    'https://service.test/#', 'https://service.test/?', 'https://service.test/?#',
    'https://service.test/path?', 'https://service.test/path#',
    'https://service.test/path?query=value', 'https://service.test/path#fragment',
    ' https://service.test', 'https://service.test/a b', 'https://service.test/\tpath',
    'https://service.test/\npath', 'https://service.test/\x00path',
    'https://service.test/\x7fpath', 'https://service.test/\x80path',
])
def test_notification_base_url_rejects_query_fragment_and_raw_controls(value):
    from app.notification_schemas import TaskWrite
    with pytest.raises(ValueError):
        TaskWrite.valid_base_url(value)


@pytest.mark.parametrize('value', ['', 'http://service.test', 'https://service.test/',
    'https://service.test/ops/center/', 'http://service.test:8080/ops',
    'https://service.test/目录/%23literal/', 'https://service.test/path%3Fpart'])
def test_notification_base_url_keeps_normal_roots_and_subpaths(value):
    from app.notification_schemas import TaskWrite
    assert TaskWrite.valid_base_url(value) == value.rstrip('/')
