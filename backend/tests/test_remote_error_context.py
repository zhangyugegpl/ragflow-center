import httpx
import pytest

from app.core import AppError
from test_integrations import ragflow


def test_read_error_preserves_useful_reason_without_secret_or_write_instruction():
    with ragflow(lambda request: httpx.Response(200, json={
        'code': 100, 'message': 'Folder not found; token=private-token private-key'})) as remote:
        with pytest.raises(AppError) as failure:
            remote._request('GET', '/file/parent_folder', params={'file_id': 'file'})
    message = str(failure.value)
    assert 'Folder not found' in message and '/file/parent_folder' in message and 'GET' in message
    assert 'private-key' not in message and 'private-token' not in message
    assert '写操作' not in message and '核对' not in message


def test_write_hook_runs_only_at_actual_write_after_successful_preflight_reads():
    events = []
    def respond(request):
        events.append(request.method)
        return httpx.Response(200, json={'code': 0, 'data': {}})
    with ragflow(respond) as remote:
        remote.before_write = lambda: events.append('intent')
        remote._request('GET', '/file/root_folder')
        remote._request('POST', '/file/convert', json={'file_ids': ['file'], 'kb_ids': ['kb']})
    assert events == ['GET', 'intent', 'POST']
