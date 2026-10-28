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
def test_wecom_classifies_provider_response_without_exposing_secrets(monkeypatch, response, expected, retryable, caplog):
    from app.integrations.notifications import send_notification
    item, settings = channel()
    caplog.set_level('INFO', logger='httpx')
    requests = []
    def handler(request):
        requests.append(request)
        return response
    options = fake_client(monkeypatch, handler)
    result = send_notification(item, settings, 'hello')
    assert result['status'] == expected
    assert result['retryable'] is retryable
    assert SECRET not in str(result) + caplog.text
    assert len(requests) == 1
    assert requests[0].read() == b'{"msgtype":"markdown","markdown":{"content":"hello"}}'
    assert options[0]['follow_redirects'] is False and options[0]['trust_env'] is False
    assert options[0]['timeout'] == 10


def test_wecom_timeout_is_unknown_and_safe_to_record(monkeypatch, caplog):
    from app.integrations.notifications import send_notification
    item, settings = channel()
    def handler(request):
        raise httpx.ReadTimeout('timeout at ' + str(request.url), request=request)
    fake_client(monkeypatch, handler)
    result = send_notification(item, settings, 'hello')
    assert result['status'] == 'UNKNOWN' and result['retryable'] is True
    assert SECRET not in str(result) + caplog.text


@pytest.mark.parametrize('url', [
    'http://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=a',
    'https://evil.test/cgi-bin/webhook/send?key=a',
    'https://qyapi.weixin.qq.com.evil.test/cgi-bin/webhook/send?key=a',
    'https://user@qyapi.weixin.qq.com/cgi-bin/webhook/send?key=a',
    'https://qyapi.weixin.qq.com:443/cgi-bin/webhook/send?key=a',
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
