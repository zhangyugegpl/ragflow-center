from fastapi.testclient import TestClient

from test_api import PREFIX, client, login


def test_allowed_frontend_origin_receives_cors_headers_on_auth_errors(client):
    response = client.get(PREFIX + '/connections')
    assert response.status_code == 401
    assert response.headers.get('access-control-allow-origin') == 'http://localhost'
    assert response.headers.get('access-control-allow-credentials') == 'true'
    login(client)
    client.headers.pop('X-CSRF-Token')
    response = client.post(PREFIX + '/connections', json={})
    assert response.status_code == 403
    assert response.headers.get('access-control-allow-origin') == 'http://localhost'


def test_unexpected_errors_use_public_error_shape_without_exception_detail(client):
    def broken():
        raise RuntimeError('private upstream password and SQL details')

    client.app.add_api_route(PREFIX + '/_error_check', broken)
    with TestClient(client.app, base_url='http://localhost', raise_server_exceptions=False) as checked:
        checked.headers['Origin'] = 'http://localhost'
        login(checked)
        response = checked.get(PREFIX + '/_error_check')
        assert response.status_code == 500
        assert response.json() == {'error': {'code': 'INTERNAL_ERROR', 'message': '服务内部错误，请检查部署日志', 'fields': []}}
        assert 'password' not in response.text
        assert response.headers.get('access-control-allow-origin') == 'http://localhost'
