from io import BytesIO
from urllib.parse import unquote
from zipfile import ZipFile

import pytest

from app.local_storage import ensure_download_folder
from app.models import Document, File, Operation, Run, Workflow
from test_api import PREFIX, client, connection, login
from test_local_folders import saved_file


def batch(client, instance, identifier='batch', names=('报告.txt', '报告.txt')):
    settings = client.app.state.settings
    with client.app.state.session_factory() as db:
        workflow = Workflow(id=identifier, name='下载工作流', instance_id=instance)
        db.add(workflow)
        db.flush()
        run = Run(id=identifier, kind='WORKFLOW', status='SUCCEEDED', workflow_id=workflow.id,
                  instance_id=instance, config_snapshot={'name': '月度报告'})
        db.add(run)
        db.flush()
        folder = ensure_download_folder(db, run, settings)
        for index, name in enumerate(names):
            item = saved_file(db, settings, instance, f'{identifier}-{index}',
                              folder['path'] + f'/body-{index}', body=f'body-{index}'.encode(), workflow_id=workflow.id)
            item.original_name = name
            db.flush()
            db.add(Operation(run_id=run.id, file_id=item.id, step='download', status='SUCCEEDED'))
        db.commit()
        return folder


def test_download_inventory_is_scoped_searchable_and_preserves_batch_metadata(client):
    login(client)
    instance = connection(client)
    other = connection(client, 'Other')
    folder = batch(client, instance)
    batch(client, other, 'other')
    with client.app.state.session_factory() as db:
        saved_file(db, client.app.state.settings, instance, 'imported', 'imports/imported/body')
        db.add(Document(instance_id=instance, file_id='batch-0', dataset_id='kb', document_id='doc', ready_to_parse=True))
        db.commit()
    response = client.get(PREFIX + '/downloads/folders', params={'instance_id': instance, 'name': '月度'})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data['total'] == 1
    row = data['items'][0]
    assert row['id'] == folder['id'] and row['name'] == folder['name']
    assert row['path'] == folder['path'] and row['file_count'] == 2 and row['total_bytes'] == 12
    assert row['workflow_name'] == '月度报告' and row['run_id'] == 'batch' and row['instance_id'] == instance
    files = client.get(PREFIX + f"/downloads/folders/{folder['id']}/files",
                       params={'instance_id': instance, 'name': '报告'}).json()
    assert files['total'] == 2
    assert files['items'][0]['extension'] == '.txt'
    assert files['items'][0]['local_path'].startswith(folder['path'] + '/')
    assert files['items'][0]['created_at']
    assert any(item['documents'] for item in files['items'])
    assert all(item['step_results'][0]['status'] == 'SUCCEEDED' for item in files['items'])
    assert client.get(PREFIX + '/downloads/folders', params={'instance_id': instance, 'name': 'absent'}).json()['total'] == 0
    assert client.get(PREFIX + f"/downloads/folders/{folder['id']}/files", params={'instance_id': other}).status_code == 404


def test_download_content_and_zip_use_original_friendly_unique_names(client):
    login(client)
    instance = connection(client)
    folder = batch(client, instance)
    response = client.get(PREFIX + '/downloads/files/batch-0/content', params={'instance_id': instance})
    assert response.status_code == 200, response.text
    assert response.content == b'body-0'
    assert '报告.txt' in unquote(response.headers['content-disposition'])
    response = client.post(PREFIX + f"/downloads/folders/{folder['id']}/archive",
                           json={'instance_id': instance, 'all': True})
    assert response.status_code == 200, response.text
    assert response.headers['content-type'] == 'application/zip'
    assert folder['name'] + '.zip' in unquote(response.headers['content-disposition'])
    with ZipFile(BytesIO(response.content)) as archive:
        names = archive.namelist()
        assert len(names) == len(set(names)) == 2
        assert names[0] == '报告.txt'
        assert names[1].startswith('报告') and names[1].endswith('.txt')
        assert {archive.read(name) for name in names} == {b'body-0', b'body-1'}
    assert not list((client.app.state.settings.data_dir / 'exports').glob('*'))


@pytest.mark.parametrize('selection', [
    {}, {'all': False}, {'all': True, 'file_ids': ['batch-0']}, {'all': 'true'},
    {'file_ids': []}, {'file_ids': ['batch-0', 'batch-0']}, {'file_ids': ['missing']},
    {'file_ids': ['other-0']},
])
def test_download_archive_rejects_invalid_or_cross_folder_selection(client, selection):
    login(client)
    instance = connection(client)
    folder = batch(client, instance)
    batch(client, instance, 'other')
    response = client.post(PREFIX + f"/downloads/folders/{folder['id']}/archive",
                           json={'instance_id': instance, **selection})
    assert response.status_code in {404, 422}, response.text
    assert response.json()['error']['code']


@pytest.mark.parametrize('broken', ['missing', 'truncated', 'symlink', 'unsafe'])
@pytest.mark.parametrize('selection', [{'all': True}, {'file_ids': ['batch-0', 'batch-1']}])
def test_download_archive_validates_every_file_before_building_zip(client, tmp_path, monkeypatch, broken, selection):
    login(client)
    instance = connection(client)
    folder = batch(client, instance)
    settings = client.app.state.settings
    path = settings.data_dir / folder['path'] / 'body-1'
    if broken == 'missing':
        path.unlink()
    elif broken == 'truncated':
        path.write_bytes(b'x')
    elif broken == 'symlink':
        path.unlink()
        try:
            path.symlink_to(settings.data_dir / folder['path'] / 'body-0')
        except OSError:
            pytest.skip('symlinks unavailable')
    else:
        with client.app.state.session_factory() as db:
            db.get(File, 'batch-1').local_path = '../outside'
            db.commit()
    response = client.post(PREFIX + f"/downloads/folders/{folder['id']}/archive",
                           json={'instance_id': instance, **selection})
    assert response.status_code in {409, 422}, response.text
    assert response.headers['content-type'].startswith('application/json')
    assert response.json()['error']['code']
    assert not list((settings.data_dir / 'exports').glob('*'))


def test_downloads_enforce_login_csrf_instance_and_page_size(client):
    assert client.get(PREFIX + '/downloads/folders', params={'instance_id': 'x'}).status_code == 401
    login(client)
    instance = connection(client)
    other = connection(client, 'Other')
    folder = batch(client, instance)
    assert client.get(PREFIX + '/downloads/folders').status_code == 422
    assert client.get(PREFIX + '/downloads/folders', params={'instance_id': instance, 'page_size': 30}).status_code == 422
    assert client.get(PREFIX + '/downloads/files/batch-0/content', params={'instance_id': other}).status_code == 404
    token = client.headers.pop('X-CSRF-Token')
    assert client.post(PREFIX + f"/downloads/folders/{folder['id']}/archive", json={'instance_id': instance, 'all': True}).status_code == 403
    client.headers['X-CSRF-Token'] = token
    with client.app.state.session_factory() as db:
        saved_file(db, client.app.state.settings, instance, 'uploaded', 'imports/uploaded/body')
        db.commit()
    assert client.get(PREFIX + '/downloads/files/uploaded/content', params={'instance_id': instance}).status_code == 404


def test_zip_sanitizes_untrusted_original_names(client):
    login(client)
    instance = connection(client)
    folder = batch(client, instance, names=('../../secret.txt', 'C:\\folder\\secret.txt'))
    response = client.post(PREFIX + f"/downloads/folders/{folder['id']}/archive", json={'instance_id': instance, 'all': True})
    assert response.status_code == 200, response.text
    with ZipFile(BytesIO(response.content)) as archive:
        assert len(set(archive.namelist())) == 2
        assert all('/' not in name and '\\' not in name and '..' not in name for name in archive.namelist())


def test_download_response_closes_temporary_file_when_client_disconnects(tmp_path):
    import asyncio
    import tempfile
    from app.routes.downloads import DownloadResponse
    stream = tempfile.TemporaryFile(dir=tmp_path)
    stream.write(b'body')
    stream.seek(0)
    response = DownloadResponse(stream, 'archive.zip', 'application/zip')
    async def send(message):
        raise OSError('client disconnected')
    async def receive():
        return {'type': 'http.request', 'body': b'', 'more_body': False}
    with pytest.raises(Exception):
        asyncio.run(response({'type': 'http', 'method': 'GET', 'asgi': {'spec_version': '2.4'}}, receive, send))
    assert stream.closed
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('failure', ['disk-full', 'copy-failed'])
def test_archive_io_failures_return_json_and_release_temporary_files(client, monkeypatch, failure):
    import tempfile
    from types import SimpleNamespace
    from app.routes import downloads
    login(client)
    instance = connection(client)
    folder = batch(client, instance)
    opened = []
    original = tempfile.TemporaryFile
    def create(*args, **kwargs):
        stream = original(*args, **kwargs)
        opened.append(stream)
        return stream
    monkeypatch.setattr(downloads.tempfile, 'TemporaryFile', create)
    if failure == 'disk-full':
        monkeypatch.setattr(downloads.shutil, 'disk_usage', lambda directory: SimpleNamespace(free=0))
    else:
        def failed_copy(source, destination, length):
            destination.write(source.read(2))
            raise OSError('disk became full')
        monkeypatch.setattr(downloads.shutil, 'copyfileobj', failed_copy)
    response = client.post(PREFIX + f"/downloads/folders/{folder['id']}/archive", json={'instance_id': instance, 'all': True})
    assert response.status_code == 507, response.text
    assert response.json()['error']['code'] == 'DOWNLOAD_STORAGE_FAILED'
    assert all(stream.closed for stream in opened)
    assert not list((client.app.state.settings.data_dir / 'exports').glob('*'))


def test_download_file_pagination_search_and_selected_export(client):
    login(client)
    instance = connection(client)
    folder = batch(client, instance, names=tuple(f'report-{index:02d}.txt' for index in range(51)))
    first = client.get(PREFIX + f"/downloads/folders/{folder['id']}/files", params={'instance_id': instance, 'page_size': 50}).json()
    second = client.get(PREFIX + f"/downloads/folders/{folder['id']}/files", params={'instance_id': instance, 'page_size': 50, 'page': 2}).json()
    assert first['total'] == second['total'] == 51
    assert first['has_more'] is True and second['has_more'] is False
    assert len(first['items']) == 50 and len(second['items']) == 1
    assert len({row['id'] for row in first['items'] + second['items']}) == 51
    found = client.get(PREFIX + f"/downloads/folders/{folder['id']}/files", params={'instance_id': instance, 'name': 'report-50'}).json()
    assert found['total'] == 1 and found['items'][0]['id'] == 'batch-50'
    response = client.post(PREFIX + f"/downloads/folders/{folder['id']}/archive", json={'instance_id': instance, 'file_ids': ['batch-50']})
    with ZipFile(BytesIO(response.content)) as archive:
        assert archive.namelist() == ['report-50.txt']
        assert archive.read('report-50.txt') == b'body-50'


def test_download_does_not_follow_parent_link_swapped_during_validation(client, monkeypatch):
    from app.routes import downloads
    login(client)
    instance = connection(client)
    folder = batch(client, instance)
    settings = client.app.state.settings
    parent = settings.data_dir / folder['path']
    private = settings.data_dir / 'private'
    private.mkdir()
    (private / 'body-0').write_bytes(b'SECRET')
    probe = settings.data_dir / 'link-capability-probe'
    try:
        probe.symlink_to(private, target_is_directory=True)
        probe.unlink()
    except OSError:
        pytest.skip('directory symlinks unavailable')
    original = downloads.complete_local_file
    swapped = False
    def validate_then_swap(settings, item):
        nonlocal swapped
        result = original(settings, item)
        if not swapped:
            parent.rename(parent.with_name(parent.name + '-saved'))
            parent.symlink_to(private, target_is_directory=True)
            swapped = True
        return result
    monkeypatch.setattr(downloads, 'complete_local_file', validate_then_swap)
    response = client.get(PREFIX + '/downloads/files/batch-0/content', params={'instance_id': instance})
    assert response.status_code in {409, 422}, response.text
    assert response.json()['error']['code']
