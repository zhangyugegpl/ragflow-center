"""Deletion changes local inventory without deleting workflow/remote history."""

import os

import pytest
from sqlalchemy import select

from app.models import Document, File, Operation, Run, Workflow
from test_api import PREFIX, client, connection, login
from test_downloads import batch


def delete(client, folder, instance, **selection):
    return client.request('DELETE', PREFIX + f"/downloads/folders/{folder['id']}",
                          json={'instance_id': instance, **selection})


def prepare(client, names=('one.txt', 'two.txt')):
    login(client)
    instance = connection(client)
    return instance, batch(client, instance, names=names)


def test_selected_deletion_spans_pages_and_preserves_remote_history(client, monkeypatch):
    instance, folder = prepare(client, tuple(f'{i}.txt' for i in range(51)))
    from app.integrations.ragflow import Ragflow
    def forbidden(*args, **kwargs):
        raise AssertionError('local deletion must not call RAGFlow')
    monkeypatch.setattr(Ragflow, '__init__', forbidden)
    with client.app.state.session_factory() as db:
        item = db.get(File, 'batch-0')
        item.remote_file_id, item.folder_id, item.received_bytes = 'remote', 'remote-folder', 6
        db.add(Document(id='document', instance_id=instance, dataset_id='kb', document_id='remote-doc', file_id=item.id))
        db.add(Operation(id='uploaded', run_id='batch', file_id=item.id, step='upload', status='SUCCEEDED', result={'file_id': 'remote'}))
        db.commit()
    response = delete(client, folder, instance, file_ids=['batch-0', 'batch-50'])
    assert response.status_code == 200, response.text
    assert response.json() == {'folder_id': folder['id'], 'deleted_file_ids': ['batch-0', 'batch-50'],
                               'deleted_count': 2, 'deleted_bytes': 13, 'folder_deleted': False}
    root = client.app.state.settings.data_dir / folder['path']
    assert not (root / 'body-0').exists() and not (root / 'body-50').exists()
    assert (root / 'body-1').read_bytes() == b'body-1'
    listing = client.get(PREFIX + f"/downloads/folders/{folder['id']}/files", params={'instance_id': instance}).json()
    assert listing['total'] == 49
    with client.app.state.session_factory() as db:
        item = db.get(File, 'batch-0')
        assert item.local_path is None and item.receive_status == 'DELETED' and item.received_bytes == 0
        assert item.remote_file_id == 'remote' and item.folder_id == 'remote-folder' and item.size_bytes == 6
        assert db.get(Document, 'document').file_id == item.id
        assert db.get(Operation, 'uploaded').status == 'SUCCEEDED'
        assert db.get(Run, 'batch').status == 'SUCCEEDED' and db.get(Workflow, 'batch')


@pytest.mark.parametrize('selection', [{'all': True}, {'file_ids': ['batch-0', 'batch-1']}])
def test_deleting_last_files_removes_empty_directory_and_inventory(client, selection):
    instance, folder = prepare(client)
    response = delete(client, folder, instance, **selection)
    assert response.status_code == 200, response.text
    assert response.json()['folder_deleted'] is True
    assert not (client.app.state.settings.data_dir / folder['path']).exists()
    assert client.get(PREFIX + '/downloads/folders', params={'instance_id': instance}).json()['total'] == 0
    assert client.get(PREFIX + '/local-folders', params={'instance_id': instance}).json()['total'] == 0
    with client.app.state.session_factory() as db:
        assert db.get(Run, 'batch').result['download_folder_deleted_at']
        assert len(list(db.scalars(select(File)))) == 2
        assert len(list(db.scalars(select(Operation).where(Operation.step == 'download')))) == 2


def test_whole_batch_deletes_regular_leftovers_and_allows_empty_batches(client):
    instance, folder = prepare(client, ())
    root = client.app.state.settings.data_dir / folder['path']
    (root / 'download-part.tmp').write_bytes(b'partial')
    response = delete(client, folder, instance, all=True)
    assert response.status_code == 200, response.text
    assert response.json()['deleted_count'] == 0 and response.json()['folder_deleted'] is True
    assert not root.exists()


@pytest.mark.parametrize('broken', ['missing', 'incomplete', 'folder-missing'])
def test_missing_or_incomplete_bodies_can_be_removed_from_inventory(client, broken):
    instance, folder = prepare(client)
    root = client.app.state.settings.data_dir / folder['path']
    if broken == 'incomplete':
        (root / 'body-1').write_bytes(b'x')
        with client.app.state.session_factory() as db:
            db.get(File, 'batch-1').receive_status = 'FAILED'
            db.commit()
    else:
        (root / 'body-1').unlink()
        if broken == 'folder-missing':
            (root / 'body-0').unlink()
            root.rmdir()
    response = delete(client, folder, instance, all=True)
    assert response.status_code == 200, response.text
    assert response.json()['deleted_count'] == 2
    assert client.get(PREFIX + '/downloads/folders', params={'instance_id': instance}).json()['total'] == 0


@pytest.mark.parametrize('selection', [{}, {'all': False}, {'all': 'true'}, {'file_ids': []},
    {'file_ids': ['batch-0', 'batch-0']}, {'file_ids': ['missing']}, {'file_ids': ['other-0']},
    {'all': True, 'file_ids': ['batch-0']}])
def test_invalid_selection_is_rejected_before_any_deletion(client, selection):
    instance, folder = prepare(client)
    batch(client, instance, 'other')
    response = delete(client, folder, instance, **selection)
    assert response.status_code in {404, 422}, response.text
    assert (client.app.state.settings.data_dir / folder['path'] / 'body-0').read_bytes() == b'body-0'


def test_delete_requires_session_csrf_and_matching_instance(client):
    assert delete(client, {'id': 'unknown'}, 'unknown', all=True).status_code == 401
    instance, folder = prepare(client)
    other = connection(client, 'Other')
    assert delete(client, folder, other, all=True).status_code == 404
    client.headers.pop('X-CSRF-Token')
    assert delete(client, folder, instance, all=True).status_code == 403
    assert (client.app.state.settings.data_dir / folder['path'] / 'body-0').exists()


@pytest.mark.parametrize(('other_instance', 'selection'), [
    (False, {'file_ids': ['batch-0']}), (True, {'file_ids': ['batch-0']}), (True, {'all': True}),
])
def test_unselected_shared_path_is_blocked_even_across_instances(client, other_instance, selection):
    instance, folder = prepare(client)
    alias_instance = connection(client, 'Other') if other_instance else instance
    with client.app.state.session_factory() as db:
        original = db.get(File, 'batch-0')
        db.add(File(id='alias', instance_id=alias_instance, local_path=original.local_path,
                    original_name='alias.txt', upload_name='alias.txt', receive_status='RECEIVED', size_bytes=6))
        db.commit()
    response = delete(client, folder, instance, **selection)
    assert response.status_code == 409, response.text
    assert response.json()['error']['code'] == 'DOWNLOAD_FILE_SHARED'
    assert (client.app.state.settings.data_dir / folder['path'] / 'body-0').exists()


def test_selected_aliases_share_one_physical_deletion(client):
    instance, folder = prepare(client)
    with client.app.state.session_factory() as db:
        db.add(File(id='alias', instance_id=instance, local_path=db.get(File, 'batch-0').local_path,
                    original_name='alias.txt', upload_name='alias.txt', receive_status='RECEIVED', size_bytes=6))
        db.commit()
    response = delete(client, folder, instance, file_ids=['batch-0', 'alias'])
    assert response.status_code == 200, response.text
    assert response.json()['deleted_count'] == 2 and response.json()['deleted_bytes'] == 6


@pytest.mark.parametrize('reference', ['owner-workflow', 'operation', 'input', 'config', 'receiving', 'origin-run'])
def test_active_tasks_referencing_selected_body_block_deletion(client, reference):
    instance, folder = prepare(client)
    with client.app.state.session_factory() as db:
        if reference == 'receiving':
            db.get(File, 'batch-0').receive_status = 'RECEIVING'
        elif reference == 'origin-run':
            db.get(Run, 'batch').status = 'RUNNING'
        else:
            run = Run(id='active', kind='WORKFLOW', instance_id=instance, status='QUEUED',
                      workflow_id='batch' if reference == 'owner-workflow' else None,
                      input_snapshot={'file_ids': ['batch-0']} if reference == 'input' else {},
                      config_snapshot={'steps': ['upload'], 'source': {'type': 'local_files', 'file_ids': ['batch-0']}} if reference == 'config' else {})
            db.add(run)
            db.flush()
            if reference == 'operation':
                db.add(Operation(run_id=run.id, file_id='batch-0', step='upload', status='PENDING'))
        db.commit()
    response = delete(client, folder, instance, file_ids=['batch-0'])
    assert response.status_code == 409, response.text
    assert response.json()['error']['code'] == 'DOWNLOAD_FILE_BUSY'
    assert (client.app.state.settings.data_dir / folder['path'] / 'body-0').exists()


@pytest.mark.parametrize('hazard', ['escape', 'symlink', 'junction', 'subdirectory'])
def test_whole_batch_rejects_unsafe_contents_before_deleting_anything(client, hazard):
    instance, folder = prepare(client)
    root = client.app.state.settings.data_dir / folder['path']
    outside = client.app.state.settings.data_dir / 'private'
    outside.mkdir()
    (outside / 'secret').write_bytes(b'secret')
    if hazard == 'escape':
        with client.app.state.session_factory() as db:
            db.get(File, 'batch-1').local_path = '../private/secret'
            db.commit()
    elif hazard == 'subdirectory':
        (root / 'unexpected').mkdir()
    else:
        if hazard == 'junction':
            if os.name != 'nt':
                pytest.skip('Windows junction test')
            import subprocess
            result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(root / 'junction'), str(outside)], capture_output=True)
            if result.returncode:
                pytest.skip('junction unavailable')
        else:
            try:
                (root / 'body-1').unlink()
                (root / 'body-1').symlink_to(outside / 'secret')
            except OSError:
                pytest.skip('symlinks unavailable')
    response = delete(client, folder, instance, all=True)
    assert response.status_code in {409, 422}, response.text
    assert (root / 'body-0').read_bytes() == b'body-0'
    assert (outside / 'secret').read_bytes() == b'secret'


@pytest.mark.parametrize('failure', ['move', 'commit'])
def test_move_or_commit_failure_restores_bodies_and_inventory(client, monkeypatch, failure):
    from app.routes import downloads
    instance, folder = prepare(client)
    root = client.app.state.settings.data_dir / folder['path']
    if failure == 'move':
        rename = downloads.os.rename
        calls = 0
        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError('disk unavailable')
            return rename(*args, **kwargs)
        monkeypatch.setattr(downloads.os, 'rename', fail_second)
    else:
        commit = client.app.state.session_factory.class_.commit
        def fail_commit(db):
            if any(isinstance(item, File) and item.receive_status == 'DELETED' for item in db.dirty):
                raise RuntimeError('database unavailable')
            return commit(db)
        monkeypatch.setattr(client.app.state.session_factory.class_, 'commit', fail_commit)
    response = delete(client, folder, instance, all=True)
    assert response.status_code >= 400, response.text
    assert (root / 'body-0').read_bytes() == b'body-0' and (root / 'body-1').read_bytes() == b'body-1'
    with client.app.state.session_factory() as db:
        assert db.get(File, 'batch-0').local_path == folder['path'] + '/body-0'
        assert not db.get(Run, 'batch').result.get('download_folder_deleted_at')


def test_legacy_batch_deletes_real_paths_and_keeps_other_batch(client):
    from app.local_storage import batch_folder_metadata
    from test_local_folders import saved_file
    login(client)
    instance = connection(client)
    unrelated = batch(client, instance, 'other')
    settings = client.app.state.settings
    with client.app.state.session_factory() as db:
        run = Run(id='legacy', kind='WORKFLOW', status='SUCCEEDED', instance_id=instance)
        db.add(run)
        db.flush()
        folder = batch_folder_metadata(run)
        for index in range(2):
            item = saved_file(db, settings, instance, f'legacy-{index}', f'downloads/legacy-{index}/body')
            db.flush()
            db.add(Operation(run_id=run.id, file_id=item.id, step='download', status='SUCCEEDED'))
        db.commit()
    assert not (settings.data_dir / folder['path']).exists()
    response = delete(client, folder, instance, all=True)
    assert response.status_code == 200, response.text
    assert response.json()['folder_deleted'] is True
    assert not (settings.data_dir / 'downloads/legacy-0').exists()
    assert not (settings.data_dir / 'downloads/legacy-1').exists()
    assert (settings.data_dir / unrelated['path'] / 'body-0').read_bytes() == b'body-0'


def test_frozen_batch_rejects_valid_path_from_a_different_physical_folder(client):
    instance, folder = prepare(client)
    root = client.app.state.settings.data_dir
    (root / 'downloads/private').mkdir()
    (root / 'downloads/private/secret').write_bytes(b'secret')
    with client.app.state.session_factory() as db:
        db.get(File, 'batch-1').local_path = 'downloads/private/secret'
        db.commit()
    response = delete(client, folder, instance, all=True)
    assert response.status_code == 422, response.text
    assert (root / folder['path'] / 'body-0').read_bytes() == b'body-0'
    assert (root / 'downloads/private/secret').read_bytes() == b'secret'


def test_commit_acknowledgement_failure_keeps_committed_inventory_and_quarantined_bytes(client, monkeypatch):
    instance, folder = prepare(client)
    factory = client.app.state.session_factory
    commit = factory.class_.commit
    def fail_after_commit(db):
        deleting = any(isinstance(item, File) and item.receive_status == 'DELETED' for item in db.dirty)
        commit(db)
        if deleting:
            raise RuntimeError('commit acknowledgement lost')
    monkeypatch.setattr(factory.class_, 'commit', fail_after_commit)
    response = delete(client, folder, instance, all=True)
    assert response.status_code == 500, response.text
    with factory() as db:
        assert db.get(File, 'batch-0').local_path is None
        assert db.get(File, 'batch-0').receive_status == 'DELETED'
    root = client.app.state.settings.data_dir
    quarantined = list(root.glob('.download-delete-*/*'))
    assert sorted(path.read_bytes() for path in quarantined) == [b'body-0', b'body-1']
    assert not (root / folder['path']).exists()


def test_cleanup_failure_never_restores_a_database_path_to_already_purged_bytes(client, monkeypatch):
    from pathlib import Path
    instance, folder = prepare(client)
    unlink = Path.unlink
    calls = 0
    def fail_second(path, *args, **kwargs):
        nonlocal calls
        if path.parent.name.startswith('.download-delete-'):
            calls += 1
            if calls == 2:
                raise OSError('disk unavailable')
        return unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'unlink', fail_second)
    response = delete(client, folder, instance, all=True)
    if os.name != 'nt':
        pytest.skip('Path.unlink fault injection exercises the Windows fallback')
    assert response.status_code == 500, response.text
    assert response.json()['error']['code'] == 'DOWNLOAD_DELETE_CLEANUP_FAILED'
    with client.app.state.session_factory() as db:
        assert all(db.get(File, name).local_path is None for name in ['batch-0', 'batch-1'])
    assert not (client.app.state.settings.data_dir / folder['path']).exists()
    quarantined = list(client.app.state.settings.data_dir.glob('.download-delete-*/*'))
    assert len(quarantined) == 1 and quarantined[0].read_bytes() == b'body-1'


def test_zero_byte_body_is_removed_without_losing_history(client):
    instance, folder = prepare(client, ('empty.txt',))
    (client.app.state.settings.data_dir / folder['path'] / 'body-0').write_bytes(b'')
    with client.app.state.session_factory() as db:
        db.get(File, 'batch-0').size_bytes = 0
        db.commit()
    response = delete(client, folder, instance, all=True)
    assert response.status_code == 200, response.text
    assert response.json()['deleted_bytes'] == 0 and response.json()['deleted_count'] == 1


def test_workflow_lock_contention_returns_busy_without_waiting_or_moving_files(client, monkeypatch):
    from sqlalchemy.exc import OperationalError
    instance, folder = prepare(client)
    factory = client.app.state.session_factory
    scalars = factory.class_.scalars
    class LockUnavailable(Exception):
        sqlstate = '55P03'
    def locked(db, statement, *args, **kwargs):
        columns = getattr(statement, 'column_descriptions', [])
        lock = getattr(statement, '_for_update_arg', None)
        if columns and columns[0].get('entity') is Workflow and lock is not None:
            assert lock.nowait, 'deletion must not wait for a workflow lock while holding file rows'
            raise OperationalError('workflow row lock unavailable', {}, LockUnavailable())
        return scalars(db, statement, *args, **kwargs)
    monkeypatch.setattr(factory.class_, 'scalars', locked)
    response = delete(client, folder, instance, all=True)
    assert response.status_code == 409, response.text
    assert response.json()['error']['code'] == 'DOWNLOAD_FILE_BUSY'
    root = client.app.state.settings.data_dir / folder['path']
    assert (root / 'body-0').read_bytes() == b'body-0'
    assert (root / 'body-1').read_bytes() == b'body-1'


def test_parent_replacement_during_validation_never_deletes_external_content(client, monkeypatch):
    from app.routes.downloads import DeletionStorage
    instance, folder = prepare(client)
    root = client.app.state.settings.data_dir
    parent = root / folder['path']
    private = root / 'private'
    private.mkdir()
    (private / 'body-0').write_bytes(b'SECRET')
    probe = root / 'symlink-probe'
    try:
        probe.symlink_to(private, target_is_directory=True)
        probe.unlink()
    except OSError:
        pytest.skip('symlinks unavailable')
    original = DeletionStorage.details
    changed = False
    def validate_then_swap(storage, relative, name):
        nonlocal changed
        result = original(storage, relative, name)
        if relative == folder['path'] and not changed:
            changed = True
            parent.rename(parent.with_name(parent.name + '-original'))
            parent.symlink_to(private, target_is_directory=True)
        return result
    monkeypatch.setattr(DeletionStorage, 'details', validate_then_swap)
    response = delete(client, folder, instance, file_ids=['batch-0'])
    assert response.status_code in {409, 422, 507}, response.text
    assert (private / 'body-0').read_bytes() == b'SECRET'
    with client.app.state.session_factory() as db:
        assert db.get(File, 'batch-0').local_path is not None
