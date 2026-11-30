import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.settings import Settings
from app.models import Connection, Document, File, Operation, Run, Workflow

PREFIX = '/ops/api/v1'


@pytest.fixture
def client(tmp_path, monkeypatch):
    from app.api import create_app
    settings = Settings(database_url=f'sqlite:///{tmp_path / "test.db"}', data_dir=tmp_path,
                        master_key=Fernet.generate_key().decode(), operator_username='operator',
                        operator_password='test-passphrase', allowed_origins=['http://localhost'])
    monkeypatch.setattr('app.routes.common.Ragflow.datasets', lambda self, **kw:
                        {'items': [{'id': 'kb_a', 'name': 'A'}], 'page': 1, 'page_size': 20,
                         'total': 1, 'has_more': False})
    monkeypatch.setattr('app.routes.common.Ragflow.folders', lambda self, **kw:
                        {'items': [{'id': 'folder_a', 'name': 'folder', 'parent_id': None}],
                         'page': 1, 'page_size': 20, 'total': 1, 'has_more': False, 'parent_id': None})
    def ensure_folder(self, folder_id):
        from app.core import AppError
        if folder_id != 'folder_a':
            raise AppError('TARGET_NOT_FOUND', '文件夹不存在', 404)
    monkeypatch.setattr('app.routes.common.Ragflow.ensure_folder', ensure_folder)
    with TestClient(create_app(settings), base_url='http://localhost') as result:
        result.headers['Origin'] = 'http://localhost'
        yield result


def login(client):
    response = client.post(PREFIX + '/auth/login', json={'username': 'operator', 'password': 'test-passphrase'})
    assert response.status_code == 200, response.text
    client.headers['X-CSRF-Token'] = response.json()['csrf_token']
    return response


def connection(client, name='RAGFlow'):
    response = client.post(PREFIX + '/connections', json={'name': name, 'type': 'ragflow',
                           'config': {'base_url': 'https://ragflow.example'}, 'secrets': {'api_key': 'sensitive-test-key'}})
    assert response.status_code == 201, response.text
    return response.json()['id']


def import_workflow(client):
    instance = connection(client)
    response = client.post(PREFIX + '/workflows', json={'name': 'directory', 'instance_id': instance,
                           'steps': ['upload', 'map'], 'source': {'type': 'local_files', 'file_ids': []},
                           'folder': {'mode': 'existing', 'folder_id': 'folder_a'}, 'dataset_ids': ['kb_a']})
    assert response.status_code == 201, response.text
    return response.json()['id']


def test_login_csrf_and_encrypted_credentials(client):
    assert client.get(PREFIX + '/connections').status_code == 401
    client.headers['Origin'] = 'https://untrusted.example'
    assert client.post(PREFIX + '/auth/login', json={'username': 'operator', 'password': 'test-passphrase'}).status_code == 403
    client.headers['Origin'] = 'http://localhost'
    response = login(client)
    assert 'HttpOnly' in response.headers['set-cookie'] and 'SameSite=lax' in response.headers['set-cookie']
    token = client.headers.pop('X-CSRF-Token')
    assert client.post(PREFIX + '/connections', json={}).status_code == 403
    client.headers['X-CSRF-Token'] = token
    instance = connection(client)
    body = client.get(PREFIX + '/connections/' + instance).json()
    assert body['secret_configured'] == {'api_key': True}
    assert 'sensitive-test-key' not in str(body)
    with client.app.state.session_factory() as db:
        saved = db.get(Connection, instance)
        assert 'sensitive-test-key' not in saved.secrets_encrypted
    assert client.patch(PREFIX + '/connections/' + instance, json={'secrets': {'api_key': None}}).status_code == 422
    assert client.post(PREFIX + '/auth/logout').status_code == 200
    assert client.get(PREFIX + '/auth/session').status_code == 401


def test_login_session_is_committed_before_response_headers(client):
    import hashlib
    from http.cookies import SimpleCookie
    from starlette.middleware import Middleware
    from app.api import create_app
    from app.models import Operator
    observations = []

    class ObserveResponseStart:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            async def inspect(message):
                if scope.get('path') == PREFIX + '/auth/login' and message['type'] == 'http.response.start':
                    cookies = SimpleCookie()
                    for name, value in message['headers']:
                        if name == b'set-cookie':
                            cookies.load(value.decode())
                    expected = hashlib.sha256(cookies['ops_session'].value.encode()).hexdigest()
                    with client.app.state.session_factory() as independent:
                        observations.append((independent.get(Operator, 1).session_hash, expected))
                await send(message)
            await self.app(scope, receive, inspect)

    app = create_app(client.app.state.settings)
    # Observe the router's ASGI send before outer middleware can buffer the response.
    app.user_middleware.append(Middleware(ObserveResponseStart))
    with TestClient(app, base_url='http://localhost') as probe:
        response = probe.post(PREFIX + '/auth/login', headers={'Origin': 'http://localhost'},
                              json={'username': 'operator', 'password': 'test-passphrase'})
        assert response.status_code == 200
        assert len(observations) == 1
        assert observations[0][0] == observations[0][1]
        assert probe.get(PREFIX + '/connections').status_code == 200


def test_login_commit_failure_rolls_back_without_a_success_response(client, monkeypatch):
    from app.models import Operator
    factory = client.app.state.session_factory
    rollbacks = []
    rollback = factory.class_.rollback
    def fail_commit(db):
        raise RuntimeError('database commit unavailable')
    def record_rollback(db):
        rollbacks.append(True)
        rollback(db)
    monkeypatch.setattr(factory.class_, 'commit', fail_commit)
    monkeypatch.setattr(factory.class_, 'rollback', record_rollback)
    with TestClient(client.app, base_url='http://localhost', raise_server_exceptions=False) as probe:
        response = probe.post(PREFIX + '/auth/login', headers={'Origin': 'http://localhost'},
                              json={'username': 'operator', 'password': 'test-passphrase'})
    assert response.status_code == 500
    assert response.json()['error']['code'] == 'INTERNAL_ERROR'
    assert 'set-cookie' not in response.headers
    assert rollbacks
    with factory() as independent:
        operator = independent.get(Operator, 1)
        assert operator.session_hash is None and operator.csrf_token is None


def test_receipt_commit_failure_rolls_back_queue_without_a_success_response(client, monkeypatch):
    login(client)
    workflow_id = import_workflow(client)
    factory = client.app.state.session_factory
    def fail_commit(db):
        raise RuntimeError('database commit unavailable')
    monkeypatch.setattr(factory.class_, 'commit', fail_commit)
    with TestClient(client.app, base_url='http://localhost', raise_server_exceptions=False) as probe:
        probe.cookies.set('ops_session', client.cookies.get('ops_session'))
        response = probe.post(PREFIX + '/imports', headers={'Origin': 'http://localhost',
                              'X-CSRF-Token': client.headers['X-CSRF-Token'], 'Idempotency-Key': 'failed-queue'},
                              json={'workflow_id': workflow_id, 'entries': [
                                  {'relative_path': 'a.txt', 'size_bytes': 3, 'last_modified_ms': 1}]})
    assert response.status_code == 500
    assert response.json()['error']['code'] == 'INTERNAL_ERROR'
    with factory() as independent:
        assert independent.scalar(select(Run.id).where(Run.workflow_id == workflow_id)) is None
        assert independent.scalar(select(Operation.id)) is None
        assert independent.scalar(select(File.id)) is None


def test_reachable_connection_authentication_failure_is_a_test_result(client, monkeypatch):
    from app.core import AppError
    login(client)
    instance = connection(client)
    def rejected(self):
        raise AppError('RAGFLOW_HTTP_ERROR', 'RAGFlow 返回 HTTP 401', 502)
    monkeypatch.setattr('app.routes.common.Ragflow.test', rejected)
    response = client.post(PREFIX + f'/connections/{instance}/test')
    assert response.status_code == 200
    assert response.json()['ok'] is False
    assert response.json()['error']['code'] == 'RAGFLOW_HTTP_ERROR'
    assert response.json()['checked_at']
    def timeout(self):
        raise AppError('RAGFLOW_TIMEOUT', 'RAGFlow 请求超时', 504)
    monkeypatch.setattr('app.routes.common.Ragflow.test', timeout)
    assert client.post(PREFIX + f'/connections/{instance}/test').status_code == 504


def test_login_invalidates_previous_session(client):
    login(client)
    old_cookie = client.cookies.get('ops_session')
    login(client)
    client.cookies.set('ops_session', old_cookie, domain='localhost.local', path='/')
    assert client.get(PREFIX + '/auth/session').status_code == 401


def test_configured_operator_name_can_contain_chinese(client):
    from app.models import Operator
    with client.app.state.session_factory() as db:
        db.get(Operator, 1).username = '运营人员'
        db.commit()
    result = client.post(PREFIX + '/auth/login', json={'username': '运营人员', 'password': 'test-passphrase'})
    assert result.status_code == 200
    assert result.json()['username'] == '运营人员'


def test_import_manifest_resume_complete_and_scoped_file_id(client):
    login(client)
    workflow = import_workflow(client)
    entries = [{'relative_path': 'directory/a.txt', 'size_bytes': 3, 'last_modified_ms': 1},
               {'relative_path': 'directory/nested/a.txt', 'size_bytes': 0, 'last_modified_ms': 2}]
    body = {'workflow_id': workflow, 'entries': entries}
    headers = {'Idempotency-Key': 'manifest-key'}
    created = client.post(PREFIX + '/imports', json=body, headers=headers)
    assert created.status_code == 201, created.text
    run_id = created.json()['run_id']
    assert client.post(PREFIX + '/imports', json=body, headers=headers).json() == created.json()
    changed = dict(body, entries=entries[:1])
    assert client.post(PREFIX + '/imports', json=changed, headers=headers).status_code == 409
    files = client.get(PREFIX + f'/imports/{run_id}/files').json()['items']
    assert len({item['upload_name'] for item in files}) == 2
    assert client.post(PREFIX + f'/imports/{run_id}/complete', headers={'Idempotency-Key': 'complete'}).status_code == 409
    assert client.put(PREFIX + f'/imports/{run_id}/files/not-this-import/content', files={'file': ('a', b'abc')}).status_code == 404
    assert client.post(PREFIX + f'/imports/{run_id}/resume', json={'entries': list(reversed(entries))},
                       headers={'Idempotency-Key': 'resume'}).status_code == 200
    entries[0]['size_bytes'] = 4
    assert client.post(PREFIX + f'/imports/{run_id}/resume', json={'entries': entries},
                       headers={'Idempotency-Key': 'resume-changed'}).status_code == 409
    for item in files:
        data = b'abc' if item['size_bytes'] else b''
        response = client.put(PREFIX + f'/imports/{run_id}/files/{item["file_id"]}/content', files={'file': ('a.txt', data)})
        assert response.status_code == 200, response.text
        assert response.json()['receive_status'] == 'RECEIVED'
    assert client.get(PREFIX + f'/imports/{run_id}').json()['received_bytes'] == 3
    completed = client.post(PREFIX + f'/imports/{run_id}/complete', headers={'Idempotency-Key': 'complete'})
    assert completed.status_code == 202 and completed.json()['status'] == 'QUEUED'
    assert client.post(PREFIX + f'/runs/{run_id}/discard').status_code == 409


def test_manifest_rejects_traversal_empty_and_truncated_receive(client):
    login(client)
    workflow = import_workflow(client)
    for entries in ([], [{'relative_path': '../escape', 'size_bytes': 1, 'last_modified_ms': 1}]):
        assert client.post(PREFIX + '/imports', json={'workflow_id': workflow, 'entries': entries},
                           headers={'Idempotency-Key': str(entries)}).status_code == 422
    response = client.post(PREFIX + '/imports', json={'workflow_id': workflow, 'entries': [
        {'relative_path': 'a.txt', 'size_bytes': 5, 'last_modified_ms': 1}]}, headers={'Idempotency-Key': 'short'})
    run_id = response.json()['run_id']
    file_id = client.get(PREFIX + f'/imports/{run_id}/files').json()['items'][0]['file_id']
    assert client.put(PREFIX + f'/imports/{run_id}/files/{file_id}/content', files={'file': ('a.txt', b'abc')}).status_code == 422
    assert client.get(PREFIX + f'/imports/{run_id}').json()['received_count'] == 0


def test_processing_locks_connection_and_workflow_identity(client):
    login(client)
    workflow = import_workflow(client)
    created = client.post(PREFIX + '/imports', json={'workflow_id': workflow, 'entries': [
        {'relative_path': 'a', 'size_bytes': 0, 'last_modified_ms': 1}]}, headers={'Idempotency-Key': 'lock'})
    assert created.status_code == 201
    instance = client.get(PREFIX + f'/workflows/{workflow}').json()['instance_id']
    assert client.patch(PREFIX + f'/connections/{instance}', json={'config': {'base_url': 'https://other.example'}}).status_code == 409
    other = connection(client, 'other')
    response = client.patch(PREFIX + f'/workflows/{workflow}', json={'instance_id': other})
    assert response.status_code == 409
    assert response.json()['error']['code'] == 'WORKFLOW_IDENTITY_LOCKED'


def test_preview_cannot_bypass_confirmation_and_unknown_cannot_resume(client):
    login(client)
    instance = connection(client)
    with client.app.state.session_factory() as db:
        run = Run(kind='METADATA', instance_id=instance, status='QUEUED', config_snapshot={},
                  input_snapshot={'phase': 'preview', 'source_type': 'csv'})
        db.add(run)
        db.flush()
        op = Operation(run_id=run.id, step='metadata', status='UNKNOWN', input_data={})
        db.add(op)
        db.commit()
        run_id, op_id = run.id, op.id
    assert client.post(PREFIX + f'/metadata/previews/{run_id}/execute', headers={'Idempotency-Key': 'execute'}, json={'mapping': {}}).status_code == 422
    assert client.post(PREFIX + f'/metadata/previews/{run_id}/execute', headers={'Idempotency-Key': 'execute'}).status_code == 409
    assert client.post(PREFIX + f'/runs/{run_id}/resume', json={'operation_ids': [op_id]}, headers={'Idempotency-Key': 'retry'}).status_code == 409
    with client.app.state.session_factory() as db:
        assert db.get(Operation, op_id).status == 'UNKNOWN'


def test_operation_selection_is_scoped_to_run_and_private_intents_are_hidden(client):
    login(client)
    with client.app.state.session_factory() as db:
        a, b = Run(kind='ANALYSIS', status='FAILED'), Run(kind='ANALYSIS', status='FAILED')
        db.add_all([a, b])
        db.flush()
        private = Operation(run_id=a.id, step='_request', status='SUCCEEDED', input_data={}, result={'password': 'hide'})
        other = Operation(run_id=b.id, step='analyze', status='FAILED', input_data={})
        db.add_all([private, other])
        db.commit()
        run_id, op_id = a.id, other.id
    assert client.get(PREFIX + f'/runs/{run_id}/operations').json()['items'] == []
    assert client.post(PREFIX + f'/runs/{run_id}/resume', json={'operation_ids': [op_id]}, headers={'Idempotency-Key': 'foreign'}).status_code == 404


def test_allowed_preflight_and_rejected_untrusted_origin(client):
    response = client.options(PREFIX + '/connections', headers={'Access-Control-Request-Method': 'POST',
                              'Access-Control-Request-Headers': 'content-type,x-csrf-token,idempotency-key'})
    assert response.status_code == 200
    assert response.headers['access-control-allow-credentials'] == 'true'
    assert response.headers['access-control-allow-origin'] == 'http://localhost'
    assert client.options(PREFIX + '/connections', headers={'Origin': 'https://evil.example',
                          'Access-Control-Request-Method': 'POST'}).status_code == 400


def test_csv_preview_freezes_bytes_requires_confirmation_and_preserves_old_fields(client, monkeypatch):
    from app.executor import process_run
    login(client)
    instance = connection(client)
    stored = {'old_field': 'keep', 'title': 'old'}
    def get_document(self, dataset_id, document_id):
        assert (dataset_id, document_id) == ('kb_a', 'doc_a')
        return {'document_id': 'doc_a', 'name': 'a.txt', 'parse_status': 'UNSTART',
                'raw_parse_status': '0', 'progress': 0, 'progress_msg': '', '_raw': {'meta_fields': dict(stored)}}
    monkeypatch.setattr('app.routes.common.Ragflow.get_document', get_document)
    monkeypatch.setattr('app.routes.common.Ragflow.read_metadata', lambda self, kb, doc: (dict(stored), True))
    def update_metadata(self, kb, doc, values):
        stored.clear()
        stored.update(values)
        return {'meta_fields': dict(stored), 'verified': True, 'skipped': False}
    monkeypatch.setattr('app.routes.common.Ragflow.update_metadata', update_metadata)
    config = {'instance_id': instance, 'dataset_ids': ['kb_a'],
              'mapping': {'locator': {'document_id': 'id'}, 'metadata': {'title': 'title'}}}
    response = client.post(PREFIX + '/metadata/previews/csv', data={'config': __import__('json').dumps(config)},
                           files={'file': ('metadata.csv', b'id,title\ndoc_a,new\n', 'text/csv')},
                           headers={'Idempotency-Key': 'csv-preview'})
    assert response.status_code == 202, response.text
    run_id = response.json()['run_id']
    with client.app.state.session_factory() as db:
        process_run(db, db.get(Run, run_id), client.app.state.settings)
    run = client.get(PREFIX + f'/runs/{run_id}').json()
    assert run['status'] == 'AWAITING_CONFIRMATION', run
    assert run['preview_summary']['target_count'] == 1
    assert stored == {'old_field': 'keep', 'title': 'old'}
    operations = client.get(PREFIX + f'/runs/{run_id}/operations').json()['items']
    assert operations[0]['result']['changes'] == [{'field': 'title', 'old_value': 'old', 'new_value': 'new'}]
    assert '_raw' not in str(operations)
    with client.app.state.session_factory() as db:
        doc = db.scalar(select(Document).where(Document.document_id == 'doc_a'))
        doc.ready_to_parse = True
        db.commit()
    assert client.post(PREFIX + f'/metadata/previews/{run_id}/execute', headers={'Idempotency-Key': 'confirm'}).status_code == 202
    with client.app.state.session_factory() as db:
        assert not db.scalar(select(Document).where(Document.document_id == 'doc_a')).ready_to_parse
        process_run(db, db.get(Run, run_id), client.app.state.settings)
    assert stored == {'old_field': 'keep', 'title': 'new'}
    assert client.get(PREFIX + f'/runs/{run_id}').json()['status'] == 'SUCCEEDED'


def test_parse_policy_defaults_frozen_round_and_dataset_scope(client):
    login(client)
    instance = connection(client)
    response = client.get(PREFIX + f'/connections/{instance}/parse-policy')
    assert response.json()['configured'] is False and response.json()['round_limit'] == 60
    assert response.json()['parse_retry_limit'] == 2
    body = {'dataset_ids': ['kb_a'], 'enabled': False, 'interval_minutes': 30, 'running_threshold': 20,
            'round_limit': 60, 'parse_retry_limit': 2}
    assert client.put(PREFIX + f'/connections/{instance}/parse-policy', json=dict(body, dataset_ids=['other-instance-kb'])).status_code == 404
    assert client.put(PREFIX + f'/connections/{instance}/parse-policy', json=body).status_code == 200
    result = client.post(PREFIX + f'/connections/{instance}/parse-policy/run', headers={'Idempotency-Key': 'round'})
    assert result.status_code == 202
    with client.app.state.session_factory() as db:
        assert db.get(Run, result.json()['run_id']).config_snapshot['running_threshold'] == 20
        assert db.get(Run, result.json()['run_id']).config_snapshot['parse_retry_limit'] == 2


def test_partial_mapping_does_not_hide_unknown_file_result(client):
    login(client)
    instance = connection(client)
    with client.app.state.session_factory() as db:
        run = Run(kind='WORKFLOW', instance_id=instance, status='NEEDS_REVIEW')
        file = File(instance_id=instance, original_name='a.txt', upload_name='a.txt', receive_status='RECEIVED')
        db.add_all([run, file])
        db.flush()
        document = Document(instance_id=instance, dataset_id='kb_a', document_id='doc_a', file_id=file.id)
        db.add(document)
        db.flush()
        db.add(Operation(run_id=run.id, file_id=file.id, step='map', status='UNKNOWN',
                         error={'code': 'MAPPING_INCOMPLETE', 'message': '第二个知识库关联不明'}))
        db.add(Operation(run_id=run.id, file_id=file.id, document_ref_id=document.id, dataset_id='kb_a',
                         document_id='doc_a', step='map', status='SUCCEEDED'))
        db.commit()
        file_id = file.id
    response = client.get(PREFIX + f'/files/{file_id}').json()
    assert response['step_results'][0]['status'] == 'UNKNOWN'
    assert response['documents'][0]['mapping_status'] == 'SUCCEEDED'


def test_readonly_reconcile_exposes_safe_resume_action_and_keeps_old_attempt(client):
    from app.executor import process_run
    login(client)
    instance = connection(client)
    with client.app.state.session_factory() as db:
        run = Run(kind='WORKFLOW', instance_id=instance, status='NEEDS_REVIEW')
        db.add(run)
        db.flush()
        op = Operation(run_id=run.id, step='upload', status='UNKNOWN', sent_at=None)
        db.add(op)
        db.commit()
        run_id, op_id = run.id, op.id
    before = client.get(PREFIX + f'/runs/{run_id}/operations').json()['items'][0]
    assert before['allowed_actions'] == ['reconcile']
    response = client.post(PREFIX + f'/runs/{run_id}/reconcile', json={'operation_ids': [op_id]},
                           headers={'Idempotency-Key': 'reconcile-unsent'})
    assert response.status_code == 202
    with client.app.state.session_factory() as db:
        process_run(db, db.get(Run, response.json()['run_id']), client.app.state.settings)
    after = client.get(PREFIX + f'/runs/{run_id}/operations').json()['items'][0]
    assert after['allowed_actions'] == ['resume']
    assert after['result']['safe_to_resume'] is True
    retried = client.post(PREFIX + f'/runs/{run_id}/resume', json={'operation_ids': [op_id]},
                          headers={'Idempotency-Key': 'resume-safe'})
    assert retried.status_code == 202
    with client.app.state.session_factory() as db:
        original = db.get(Operation, op_id)
        new = db.get(Operation, original.result['superseded_by'])
        assert original.status == 'FAILED'
        assert new.attempt == 2 and new.status == 'PENDING'
        db.get(Run, run_id).status = 'PARTIAL_FAILED'
        db.commit()
    attempts = client.get(PREFIX + f'/runs/{run_id}/operations', params={'include_history': True}).json()['items']
    assert next(item for item in attempts if item['id'] == op_id)['allowed_actions'] == []


def test_cross_instance_upload_reuses_bytes_in_an_idempotent_independent_record(client, monkeypatch):
    import hashlib
    from datetime import timedelta
    from app.executor import process_run
    from app.models import now
    from app.worker import schedule_due
    login(client)
    original_instance = connection(client, 'original')
    target_instance = connection(client, 'target')
    settings = client.app.state.settings
    path = settings.data_dir / 'saved' / 'original.txt'
    path.parent.mkdir()
    path.write_bytes(b'abc')
    checksum = hashlib.sha256(b'abc').hexdigest()
    with client.app.state.session_factory() as db:
        original = File(instance_id=original_instance, original_name='original.txt', upload_name='original-upload.txt',
                        size_bytes=3, checksum=checksum, local_path='saved/original.txt', receive_status='RECEIVED',
                        received_bytes=3, remote_file_id='original-remote-file', folder_id='original-folder',
                        mapping_targets=['kb_a'], metadata_values={'title': 'saved'}, source_values={'title': 'saved'})
        db.add(original)
        db.flush()
        document = Document(instance_id=original_instance, file_id=original.id, dataset_id='kb_a',
                            document_id='original-document', ready_to_parse=True, parse_status='DONE')
        db.add(document)
        db.commit()
        original_id = original.id
    workflow = client.post(PREFIX + '/workflows', json={'name': 'reuse uploaded bytes', 'instance_id': target_instance,
                           'steps': ['upload'], 'source': {'type': 'local_files', 'file_ids': [original_id]},
                           'folder': {'mode': 'existing', 'folder_id': 'folder_a'},
                           'schedule': {'enabled': True, 'cron': '0 2 * * *', 'timezone': 'Asia/Shanghai'}})
    assert workflow.status_code == 201, workflow.text
    workflow_id = workflow.json()['id']
    response = client.post(PREFIX + f'/workflows/{workflow_id}/runs', json={},
                           headers={'Idempotency-Key': 'clone-queue'})
    assert response.status_code == 202, response.text
    repeated = client.post(PREFIX + f'/workflows/{workflow_id}/runs', json={},
                           headers={'Idempotency-Key': 'clone-queue'})
    assert repeated.json() == response.json()
    with client.app.state.session_factory() as db:
        clones = list(db.scalars(select(File).where(File.instance_id == target_instance)))
        assert len(clones) == 1
        clone = clones[0]
        assert clone.id != original_id and clone.workflow_id == workflow_id
        assert clone.local_path == 'saved/original.txt' and clone.checksum == checksum and clone.size_bytes == 3
        assert clone.remote_file_id is None and clone.folder_id is None and clone.mapping_targets is None
        assert clone.upload_name != 'original-upload.txt'
        assert not db.scalar(select(Document.id).where(Document.file_id == clone.id))
        original = db.get(File, original_id)
        assert original.instance_id == original_instance and original.remote_file_id == 'original-remote-file'
        assert original.folder_id == 'original-folder' and original.mapping_targets == ['kb_a']
        assert db.scalar(select(Document).where(Document.file_id == original_id)).document_id == 'original-document'
        run = db.get(Run, response.json()['run_id'])
        assert run.input_snapshot['file_ids'] == [clone.id]
        assert db.get(Workflow, workflow_id).config['source']['file_ids'] == [original_id]
        clone_id = clone.id
    uploads = []
    def upload(self, folder_id, files):
        assert folder_id == 'folder_a'
        assert len(files) == 1 and files[0][1].read_bytes() == b'abc'
        uploads.append(files[0][0])
        return [{'id': 'target-remote-file', 'name': files[0][0], 'size_bytes': 3}]
    monkeypatch.setattr('app.routes.common.Ragflow.upload', upload)
    with client.app.state.session_factory() as db:
        process_run(db, db.get(Run, response.json()['run_id']), settings)
        assert db.get(Run, response.json()['run_id']).status == 'SUCCEEDED'
    second = client.post(PREFIX + f'/workflows/{workflow_id}/runs', json={},
                         headers={'Idempotency-Key': 'clone-queue-second'})
    assert second.status_code == 202
    with client.app.state.session_factory() as db:
        process_run(db, db.get(Run, second.json()['run_id']), settings)
        assert db.get(Run, second.json()['run_id']).status == 'SUCCEEDED'
        assert db.get(Run, second.json()['run_id']).input_snapshot['file_ids'] == [clone_id]
        db.get(Workflow, workflow_id).next_due_at = now() - timedelta(minutes=1)
        db.commit()
        schedule_due(db)
        scheduled = db.scalar(select(Run).where(Run.workflow_id == workflow_id, Run.trigger == 'CRON'))
        process_run(db, scheduled, settings)
        assert scheduled.status == 'SUCCEEDED'
        assert len(db.scalars(select(File).where(File.instance_id == target_instance)).all()) == 1
        assert db.get(File, clone_id).remote_file_id == 'target-remote-file'
        assert db.get(File, original_id).remote_file_id == 'original-remote-file'
    assert len(uploads) == 1
