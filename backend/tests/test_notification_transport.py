import json
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet

from app.core import encrypt_secrets
from app.settings import Settings


SECRET = 'notification-private-key'
WEBHOOK = 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=' + SECRET


def channel():
    settings = Settings(master_key=Fernet.generate_key().decode())
    return SimpleNamespace(type='wecom', config={'verify_tls': True, 'timeout_seconds': 10},
                           secrets_encrypted=encrypt_secrets({'webhook_url': WEBHOOK}, settings)), settings


def fake_client(monkeypatch, handler):
    original = httpx.Client
    options = []
    def create(**kwargs):
        options.append(kwargs)
        return original(**kwargs, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, 'Client', create)
    return options


@pytest.mark.parametrize('response,expected,retryable', [
    (httpx.Response(200, json={'errcode': 0, 'errmsg': 'ok'}), 'SUCCEEDED', False),
    (httpx.Response(200, json={'errcode': 93000, 'errmsg': 'invalid key ' + SECRET}), 'FAILED', False),
    (httpx.Response(200, json={'errcode': 45009, 'errmsg': 'rate limit'}), 'FAILED', True),
    (httpx.Response(429), 'FAILED', True),
    (httpx.Response(503), 'FAILED', True),
    (httpx.Response(302, headers={'Location': 'https://evil.test'}), 'FAILED', False),
    (httpx.Response(200, text='invalid response ' + SECRET), 'UNKNOWN', True),
])
@pytest.mark.parametrize('mention_all', [False, True])
def test_wecom_classifies_provider_response_without_exposing_secrets(monkeypatch, response, expected, retryable, caplog, mention_all):
    from app.integrations.notifications import send_notification
    item, settings = channel()
    caplog.set_level('INFO', logger='httpx')
    requests = []
    def handler(request):
        requests.append(request)
        return response
    options = fake_client(monkeypatch, handler)
    result = send_notification(item, settings, '<@all>\nhello' if mention_all else 'hello')
    assert result['status'] == expected
    assert result['retryable'] is retryable
    assert SECRET not in str(result) + caplog.text
    assert len(requests) == 1
    expected_payload = ({'msgtype': 'text', 'text': {'content': 'hello', 'mentioned_list': ['@all']}}
                        if mention_all else {'msgtype': 'markdown', 'markdown': {'content': 'hello'}})
    assert json.loads(requests[0].read()) == expected_payload
    assert options[0]['follow_redirects'] is False and options[0]['trust_env'] is False
    assert options[0]['timeout'] == 10


@pytest.mark.parametrize('mention_all', [False, True])
def test_wecom_timeout_is_unknown_and_safe_to_record(monkeypatch, caplog, mention_all):
    from app.integrations.notifications import send_notification
    item, settings = channel()
    def handler(request):
        raise httpx.ReadTimeout('timeout at ' + str(request.url), request=request)
    fake_client(monkeypatch, handler)
    result = send_notification(item, settings, '<@all>\nhello' if mention_all else 'hello')
    assert result['status'] == 'UNKNOWN' and result['retryable'] is True
    assert SECRET not in str(result) + caplog.text


@pytest.mark.parametrize('content,expected', [
    ('<@all>\n消息正文', '消息正文'),
    ('消息正文\n<@all>\n<@all>', '消息正文'),
    ('<@all>', '请关注本次通知。'),
    (' <@all> \n', '请关注本次通知。'),
], ids=['first-line', 'repeated-markers', 'marker-only', 'whitespace-only'])
def test_wecom_mention_all_sends_one_text_message_with_provider_mention_parameter(monkeypatch, content, expected):
    from app.integrations.notifications import send_notification
    item, settings = channel()
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={'errcode': 0})
    fake_client(monkeypatch, handler)
    result = send_notification(item, settings, content)
    assert result['status'] == 'SUCCEEDED'
    assert len(requests) == 1
    assert json.loads(requests[0].read()) == {
        'msgtype': 'text', 'text': {'content': expected, 'mentioned_list': ['@all']}}


@pytest.mark.parametrize('content,expected_type,expected_size', [
    ('<@all>\n' + 'a' * 2048, 'text', 2048),
    ('<@all>\n' + '中' * 682 + 'ab', 'text', 2048),
    ('a' * 4096, 'markdown', 4096),
    ('中' * 1365 + 'a', 'markdown', 4096),
], ids=['text-ascii', 'text-multibyte', 'markdown-ascii', 'markdown-multibyte'])
def test_wecom_respects_message_type_utf8_byte_boundaries(monkeypatch, content, expected_type, expected_size):
    from app.integrations.notifications import send_notification
    item, settings = channel()
    payloads = []
    def handler(request):
        payloads.append(json.loads(request.read()))
        return httpx.Response(200, json={'errcode': 0})
    fake_client(monkeypatch, handler)
    result = send_notification(item, settings, content)
    assert result['status'] == 'SUCCEEDED'
    assert len(payloads) == 1
    assert payloads[0]['msgtype'] == expected_type
    assert len(payloads[0][expected_type]['content'].encode('utf-8')) == expected_size


@pytest.mark.parametrize('content,limit', [
    ('<@all>\n' + 'a' * 2049, 2048),
    ('<@all>\n' + '中' * 683, 2048),
    ('a' * 4097, 4096),
    ('中' * 1366, 4096),
], ids=['text-ascii', 'text-multibyte', 'markdown-ascii', 'markdown-multibyte'])
def test_wecom_oversized_frozen_content_fails_without_sending_or_silent_truncation(monkeypatch, content, limit):
    from app.integrations.notifications import send_notification
    item, settings = channel()
    monkeypatch.setattr(httpx, 'Client', lambda **kwargs: pytest.fail('oversized content must not send'))
    result = send_notification(item, settings, content)
    assert result['status'] == 'FAILED' and result['retryable'] is False
    assert str(limit) in result['error']


def test_wecom_plain_at_text_does_not_request_an_everyone_reminder(monkeypatch):
    from app.integrations.notifications import send_notification
    item, settings = channel()
    content = '@all @所有人 ＜@all＞ <@ALL>'
    payloads = []
    def handler(request):
        payloads.append(json.loads(request.read()))
        return httpx.Response(200, json={'errcode': 0})
    fake_client(monkeypatch, handler)
    assert send_notification(item, settings, content)['status'] == 'SUCCEEDED'
    assert payloads == [{'msgtype': 'markdown', 'markdown': {'content': content}}]


@pytest.mark.parametrize('webhook', [
    'http://192.0.2.10:8080/cgi-bin/webhook/send?key=' + SECRET,
    'https://wecom-proxy.internal/custom/path?key=' + SECRET,
])
def test_wecom_accepts_configured_proxy_endpoint(monkeypatch, webhook):
    from app.integrations.notifications import send_notification
    item, settings = channel()
    item.secrets_encrypted = encrypt_secrets({'webhook_url': webhook}, settings)
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={'errcode': 0})
    fake_client(monkeypatch, handler)
    assert send_notification(item, settings, 'hello')['status'] == 'SUCCEEDED'
    assert str(requests[0].url) == webhook


def test_httpx_log_filter_redacts_keys_for_proxy_endpoints(caplog):
    import logging
    webhook = 'http://192.0.2.10:8080/cgi-bin/webhook/send?key=' + SECRET
    caplog.set_level('INFO', logger='httpx')
    logging.getLogger('httpx').info('HTTP Request: POST %s "HTTP/1.1 200 OK"', webhook)
    assert SECRET not in caplog.text
    assert 'key=[REDACTED]' in caplog.text


@pytest.mark.parametrize('url', [
    'https://user@qyapi.weixin.qq.com/cgi-bin/webhook/send?key=a',
    'ftp://proxy.test/cgi-bin/webhook/send?key=a',
    'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=a&key=b',
    'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=a&other=b',
    'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=',
    'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=a#fragment',
])
def test_invalid_webhook_never_opens_a_client(monkeypatch, url):
    from app.integrations.notifications import send_notification
    item, settings = channel()
    item.secrets_encrypted = encrypt_secrets({'webhook_url': url}, settings)
    monkeypatch.setattr(httpx, 'Client', lambda **kwargs: pytest.fail('network transport must not open'))
    result = send_notification(item, settings, 'hello')
    assert result['status'] == 'FAILED' and result['retryable'] is False
    assert url not in str(result)
