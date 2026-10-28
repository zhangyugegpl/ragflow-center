from test_api import PREFIX, client, connection, login


def test_source_endpoint_is_locked_after_workflow_has_processing_records(client):
    login(client)
    instance = connection(client)
    source = client.post(PREFIX + '/connections', json={'name': 'source', 'type': 'postgresql',
        'config': {'host': 'first.example', 'port': 5432, 'database': 'source', 'username': 'reader'},
        'secrets': {'password': 'test-source-password'}}).json()['id']
    assert client.patch(PREFIX + '/connections/' + source, json={'config': {'host': 'second.example'}}).status_code == 200
    workflow = client.post(PREFIX + '/workflows', json={'name': 'download', 'instance_id': instance,
        'steps': ['download'], 'source': {'type': 'sql', 'connection_id': source,
        'sql': 'SELECT id, filename, url, updated_at FROM source_docs', 'parameters': {},
        'start_at': '2026-01-01T00:00:00+08:00',
        'mapping': {'business_key': 'id', 'file_name': 'filename', 'file_url': 'url', 'updated_at': 'updated_at'}}})
    assert workflow.status_code == 201, workflow.text
    response = client.post(PREFIX + '/workflows/' + workflow.json()['id'] + '/runs', json={},
                           headers={'Idempotency-Key': 'bind-source'})
    assert response.status_code == 202, response.text
    response = client.patch(PREFIX + '/connections/' + source, json={'config': {'host': 'another-source.example'}})
    assert response.status_code == 409
    assert response.json()['error']['code'] == 'CONNECTION_IDENTITY_LOCKED'
    assert client.patch(PREFIX + '/connections/' + source, json={'secrets': {'password': 'rotated-test-password'}}).status_code == 200
