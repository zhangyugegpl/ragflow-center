from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

from app.core import AppError
from test_integrations import ragflow


@pytest.mark.parametrize('status,rejected', [(401, True), (403, True), (429, True), (500, False), (503, False)])
def test_ragflow_http_failure_retains_safe_status_and_rejection_context(status, rejected):
    with ragflow(lambda _: httpx.Response(status, headers={'Retry-After': '123'}, text='private-token')) as remote:
        with pytest.raises(AppError) as failure:
            remote._request('POST', '/file/convert', json={})
    error = failure.value
    assert getattr(error, 'http_status', None) == status
    assert getattr(error, 'request_method', None) == 'POST'
    assert error.request_rejected is rejected
    assert error.retry_after == 123
    assert 'private-token' not in str(error)


@pytest.mark.parametrize('value', ['not-a-delay private-token', '-3', 'nan', 'inf', '1.5'])
def test_invalid_retry_after_is_not_exposed_or_used(value):
    with ragflow(lambda _: httpx.Response(429, headers={'Retry-After': value})) as remote:
        with pytest.raises(AppError) as failure:
            remote._request('GET', '/datasets')
    assert getattr(failure.value, 'http_status', None) == 429
    assert getattr(failure.value, 'request_method', None) == 'GET'
    assert failure.value.retry_after is None
    assert value not in str(failure.value)


def test_http_date_retry_after_preserves_the_server_delay():
    later = datetime.now(timezone.utc) + timedelta(minutes=2)
    with ragflow(lambda _: httpx.Response(429, headers={'Retry-After': format_datetime(later, usegmt=True)})) as remote:
        with pytest.raises(AppError) as failure:
            remote._request('GET', '/datasets')
    assert 118 <= getattr(failure.value, 'retry_after', -1) <= 120


def test_timeout_never_claims_that_the_remote_write_was_rejected():
    def timeout(request):
        raise httpx.ReadTimeout('private-token', request=request)
    with ragflow(timeout) as remote:
        with pytest.raises(AppError) as failure:
            remote._request('POST', '/file/convert', json={})
    assert getattr(failure.value, 'request_rejected', None) is False
    assert failure.value.http_status is None and failure.value.retry_after is None
    assert 'private-token' not in str(failure.value)


def test_ragflow_read_hook_counts_the_actual_get_without_counting_put():
    events = []
    def respond(request):
        events.append(request.method)
        return httpx.Response(200, json={'code': 0, 'data': {}})
    with ragflow(respond) as remote:
        remote.before_read = lambda: events.append('read')
        remote._request('GET', '/datasets')
        remote._request('PUT', '/datasets/a/documents/b', json={})
    assert events == ['read', 'GET', 'PUT']


def test_download_retains_429_delay_without_creating_output(tmp_path, monkeypatch):
    from app.integrations import downloads
    from app.settings import Settings
    settings = Settings(data_dir=tmp_path, min_free_bytes=0, allowed_download_hosts=('files.test',))
    monkeypatch.setattr(downloads.socket, 'getaddrinfo', lambda *_args, **_kwargs: [(2, 1, 6, '', ('93.184.216.34', 443))])
    original_client = httpx.Client
    monkeypatch.setattr(downloads.httpx, 'Client', lambda **kwargs: original_client(
        **kwargs, transport=httpx.MockTransport(lambda _: httpx.Response(429, headers={'Retry-After': '37'}))))
    target = tmp_path / 'download.txt'
    with pytest.raises(AppError) as failure:
        downloads.download_file('https://files.test/file', target, settings)
    assert getattr(failure.value, 'http_status', None) == 429
    assert failure.value.retry_after == 37 and failure.value.request_rejected is True
    assert getattr(failure.value, 'request_method', None) == 'GET'
    assert not target.exists() and not list(tmp_path.glob('*.part'))
