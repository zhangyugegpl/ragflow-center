from test_api import PREFIX, client, import_workflow, login


def test_receiving_survives_application_restart_and_discard_releases_workflow(client):
    from app.api import create_app
    from fastapi.testclient import TestClient
    login(client)
    workflow = import_workflow(client)
    body = {'workflow_id': workflow, 'entries': [{'relative_path': 'x.txt', 'size_bytes': 3, 'last_modified_ms': 1}]}
    response = client.post(PREFIX + '/imports', json=body, headers={'Idempotency-Key': 'restart'})
    run_id = response.json()['run_id']
    file_id = client.get(PREFIX + f'/imports/{run_id}/files').json()['items'][0]['file_id']
    assert client.put(PREFIX + f'/imports/{run_id}/files/{file_id}/content', files={'file': ('x.txt', b'abc')}).status_code == 200
    with TestClient(create_app(client.app.state.settings), base_url='http://localhost') as restarted:
        restarted.headers['Origin'] = 'http://localhost'
        login(restarted)
        assert restarted.get(PREFIX + f'/imports/{run_id}').json()['received_count'] == 1
        assert restarted.post(PREFIX + f'/runs/{run_id}/discard').json()['status'] == 'SKIPPED'
        assert restarted.post(PREFIX + f'/runs/{run_id}/discard').json()['status'] == 'SKIPPED'
        assert restarted.post(PREFIX + '/imports', json=body, headers={'Idempotency-Key': 'after-discard'}).status_code == 201


def test_deployed_manifest_and_file_limits_are_enforced(client):
    login(client)
    workflow = import_workflow(client)
    client.app.state.settings.max_file_bytes = 3
    body = {'workflow_id': workflow, 'entries': [{'relative_path': 'x.txt', 'size_bytes': 4, 'last_modified_ms': 1}]}
    response = client.post(PREFIX + '/imports', json=body, headers={'Idempotency-Key': 'large'})
    assert response.status_code == 413
    client.app.state.settings.max_manifest_entries = 1
    body['entries'] = [{'relative_path': name, 'size_bytes': 0, 'last_modified_ms': 1} for name in ['a', 'b']]
    assert client.post(PREFIX + '/imports', json=body, headers={'Idempotency-Key': 'many'}).status_code == 413


def test_chunked_multipart_request_has_the_same_limit_as_content_length(client):
    from app.api import create_app
    from fastapi.testclient import TestClient
    client.app.state.settings.max_request_bytes = 512
    with TestClient(create_app(client.app.state.settings), base_url='http://localhost') as small:
        small.headers['Origin'] = 'http://localhost'
        login(small)
        boundary = 'bounded-test'
        payload = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="x.csv"\r\n\r\n'.encode()
                   + b'x' * 600 + f'\r\n--{boundary}--\r\n'.encode())
        response = small.post(PREFIX + '/metadata/previews/csv', content=iter([payload]),
                              headers={'Content-Type': f'multipart/form-data; boundary={boundary}', 'Idempotency-Key': 'chunked'})
        assert response.status_code == 413, response.text
        assert response.json()['error']['code'] == 'INPUT_TOO_LARGE'


def test_receive_parallel_limit_applies_before_another_multipart_is_parsed(client, monkeypatch):
    import asyncio
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from starlette.datastructures import UploadFile
    login(client)
    workflow = import_workflow(client)
    client.app.state.settings.max_parallel_receives = 1
    body = {'workflow_id': workflow, 'entries': [{'relative_path': name, 'size_bytes': 3, 'last_modified_ms': 1}
                                                for name in ['a.txt', 'b.txt']]}
    response = client.post(PREFIX + '/imports', json=body, headers={'Idempotency-Key': 'parallel'})
    run_id = response.json()['run_id']
    items = client.get(PREFIX + f'/imports/{run_id}/files').json()['items']
    started, release = threading.Event(), threading.Event()
    original = UploadFile.read
    async def slow_read(self, size=-1):
        if self.filename == 'hold.txt' and not started.is_set():
            started.set()
            await asyncio.to_thread(release.wait, 10)
        return await original(self, size)
    monkeypatch.setattr(UploadFile, 'read', slow_read)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(client.put, PREFIX + f'/imports/{run_id}/files/{items[0]["file_id"]}/content',
                            files={'file': ('hold.txt', b'abc')})
        try:
            assert started.wait(5)
            assert client.post(PREFIX + f'/runs/{run_id}/discard').status_code == 409
            assert client.get(PREFIX + f'/imports/{run_id}').json()['status'] == 'RECEIVING'
            second = client.put(PREFIX + f'/imports/{run_id}/files/{items[1]["file_id"]}/content',
                                files={'file': ('b.txt', b'abc')})
            assert second.status_code == 429
            assert second.json()['error']['code'] == 'RECEIVE_LIMIT_REACHED'
        finally:
            release.set()
        assert first.result(timeout=10).status_code == 200


def test_discard_releases_interrupted_receive_slots_for_a_new_import(client):
    from app.models import File
    from sqlalchemy import select
    login(client)
    workflow = import_workflow(client)
    body = {'workflow_id': workflow, 'entries': [{'relative_path': name, 'size_bytes': 3, 'last_modified_ms': 1}
                                                for name in ['a.txt', 'b.txt']]}
    old = client.post(PREFIX + '/imports', json=body, headers={'Idempotency-Key': 'interrupted'}).json()['run_id']
    with client.app.state.session_factory() as db:
        for file in db.scalars(select(File).where(File.import_run_id == old)):
            file.receive_status, file.received_bytes = 'RECEIVING', 1
        db.commit()
    assert client.post(PREFIX + f'/runs/{old}/discard').status_code == 200
    new = client.post(PREFIX + '/imports', json=body, headers={'Idempotency-Key': 'new-import'}).json()['run_id']
    file_id = client.get(PREFIX + f'/imports/{new}/files').json()['items'][0]['file_id']
    response = client.put(PREFIX + f'/imports/{new}/files/{file_id}/content', files={'file': ('a.txt', b'abc')})
    assert response.status_code == 200, response.text
    with client.app.state.session_factory() as db:
        assert all(file.receive_status == 'PENDING' and file.received_bytes == 0
                   for file in db.scalars(select(File).where(File.import_run_id == old)))


def test_startup_recovers_stale_receives_and_preserves_a_locked_active_file(client):
    from app.api import create_app
    from app.db import advisory_lock, engine_for
    from app.models import File
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    login(client)
    workflow = import_workflow(client)
    body = {'workflow_id': workflow, 'entries': [{'relative_path': name, 'size_bytes': 3, 'last_modified_ms': 1}
                                                for name in ['a.txt', 'b.txt']]}
    run_id = client.post(PREFIX + '/imports', json=body, headers={'Idempotency-Key': 'startup-interrupted'}).json()['run_id']
    with client.app.state.session_factory() as db:
        files = list(db.scalars(select(File).where(File.import_run_id == run_id).order_by(File.relative_path)))
        for file in files:
            file.receive_status, file.received_bytes = 'RECEIVING', 1
        db.commit()
        active_id, stale_id = files[0].id, files[1].id
    settings = client.app.state.settings
    with advisory_lock(engine_for(settings.database_url), 'receive:' + active_id) as (locked, _):
        assert locked
        with TestClient(create_app(settings), base_url='http://localhost') as restarted:
            restarted.headers['Origin'] = 'http://localhost'
            login(restarted)
            with restarted.app.state.session_factory() as db:
                assert db.get(File, active_id).receive_status == 'RECEIVING'
                stale = db.get(File, stale_id)
                assert stale.receive_status == 'PENDING' and stale.received_bytes == 0
            assert restarted.put(PREFIX + f'/imports/{run_id}/files/{stale_id}/content', files={'file': ('b.txt', b'abc')}).status_code == 200
