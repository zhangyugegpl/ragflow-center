from datetime import datetime, timezone
import pytest

from app.core import AppError
from app.models import File, Operation, Run, Workflow
from test_api import PREFIX, client, connection, login


def saved_file(db, settings, instance, identifier, relative, body=b'abc', **values):
    path = settings.data_dir / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    item = File(id=identifier, instance_id=instance, original_name=identifier + '.txt',
                upload_name=identifier + '.txt', local_path=relative,
                size_bytes=len(body), receive_status='RECEIVED', **values)
    db.add(item)
    return item


def test_download_folder_freezes_snapshot_name_start_time_and_retry_identity(client):
    from app.local_storage import download_relative, ensure_download_folder
    login(client)
    instance = connection(client)
    settings = client.app.state.settings
    with client.app.state.session_factory() as db:
        run = Run(id='download-first', kind='WORKFLOW', instance_id=instance,
                  config_snapshot={'name': '财务月报'},
                  started_at=datetime(2026, 10, 23, 0, 2, 3, 123456, tzinfo=timezone.utc))
        db.add(run)
        db.flush()
        folder = ensure_download_folder(db, run, settings)
        assert folder['name'] == '财务月报_20261023_080203_123456'
        assert folder['path'] == 'downloads/' + folder['name']
        assert (settings.data_dir / folder['path']).is_dir()
        item = File(id='body', instance_id=instance, original_name='report.txt', upload_name='report__unique.txt')
        db.add(item)
        db.flush()
        from app.integrations.downloads import stable_upload_name
        assert download_relative(db, run, item, settings) == folder['path'] + '/' + stable_upload_name(item.original_name, item.id)
        db.commit()
        frozen = dict(folder)
        run.config_snapshot = {'name': 'renamed'}
        run.started_at = datetime(2027, 1, 1, tzinfo=timezone.utc)
        assert ensure_download_folder(db, run, settings) == frozen
        db.commit()
    with client.app.state.session_factory() as db:
        assert ensure_download_folder(db, db.get(Run, 'download-first'), settings) == frozen


@pytest.mark.parametrize('name', ['../A\\B:测试\u202e\x00 .', 'CON', 'NUL.txt', '报表' * 150, '...'])
def test_download_folder_sanitizes_windows_paths_and_is_distinct_per_run(client, name):
    from app.local_storage import ensure_download_folder
    settings = client.app.state.settings
    with client.app.state.session_factory() as db:
        folders = []
        for identifier in ['one', 'two']:
            run = Run(id=identifier, kind='WORKFLOW', config_snapshot={'name': name},
                      started_at=datetime(2026, 10, 23, tzinfo=timezone.utc))
            db.add(run)
            db.flush()
            folders.append(ensure_download_folder(db, run, settings))
        assert folders[0]['id'] != folders[1]['id']
        assert folders[0]['path'] != folders[1]['path']
        for folder in folders:
            component = folder['name']
            assert not any(char in component for char in '/\\:<>"|?*\u202e\x00')
            assert not component.startswith(('CON_', 'NUL.'))
            assert len(component.encode('utf-8')) <= 160
            assert (settings.data_dir / folder['path']).resolve().is_relative_to(settings.data_dir.resolve())


def test_download_folder_rejects_corrupt_saved_path(client):
    from app.local_storage import ensure_download_folder
    settings = client.app.state.settings
    with client.app.state.session_factory() as db:
        run = Run(kind='WORKFLOW', result={'download_folder': {'id': 'bad', 'name': 'bad', 'path': '../outside'}})
        db.add(run)
        db.flush()
        with pytest.raises(AppError, match='路径'):
            ensure_download_folder(db, run, settings)


def test_download_folder_preserves_existing_names_and_does_not_reuse_an_occupied_directory(client):
    import hashlib
    from app.local_storage import batch_folder_metadata, ensure_download_folder
    settings = client.app.state.settings
    with client.app.state.session_factory() as db:
        run = Run(id='occupied', kind='WORKFLOW', config_snapshot={'name': '批次'},
                  started_at=datetime(2026, 10, 23, tzinfo=timezone.utc))
        db.add(run)
        db.flush()
        candidate = batch_folder_metadata(run)
        existing = settings.data_dir / candidate['path']
        existing.mkdir(parents=True)
        (existing / 'keep.txt').write_bytes(b'keep')
        allocated = ensure_download_folder(db, run, settings)
        assert allocated['path'] != candidate['path']
        assert allocated['name'].startswith(candidate['name'] + '_')
        assert len(allocated['name']) == len(candidate['name']) + 9
        assert (existing / 'keep.txt').read_bytes() == b'keep'
        old_path = 'downloads/frozen_20261023_080000_000000_' + 'a' * 32
        frozen = {'id': hashlib.sha256(old_path.encode()).hexdigest()[:32],
                  'name': old_path.split('/')[-1], 'path': old_path}
        old_run = Run(id='frozen-run', kind='WORKFLOW', result={'download_folder': frozen})
        db.add(old_run)
        db.flush()
        assert batch_folder_metadata(old_run) == frozen
        assert ensure_download_folder(db, old_run, settings) == frozen


def test_local_folder_pages_only_complete_tracked_files_and_scopes_instances(client, tmp_path):
    login(client)
    instance = connection(client)
    other = connection(client, 'Other')
    settings = client.app.state.settings
    with client.app.state.session_factory() as db:
        saved_file(db, settings, instance, 'a', 'downloads/monthly/a.txt')
        saved_file(db, settings, instance, 'b', 'downloads/monthly/b.txt')
        saved_file(db, settings, other, 'other', 'downloads/monthly/other.txt')
        saved_file(db, settings, instance, 'pending', 'downloads/monthly/pending.txt').receive_status = 'PENDING'
        saved_file(db, settings, instance, 'wrong-size', 'downloads/monthly/wrong-size.txt').size_bytes = 99
        missing = File(id='missing', instance_id=instance, original_name='missing', upload_name='missing',
                       local_path='downloads/monthly/missing.txt', receive_status='RECEIVED', size_bytes=3)
        db.add(missing)
        db.add(File(id='escape', instance_id=instance, original_name='escape', upload_name='escape',
                    local_path='../outside.txt', receive_status='RECEIVED', size_bytes=3))
        db.add(File(id='absolute', instance_id=instance, original_name='absolute', upload_name='absolute',
                    local_path=str((tmp_path / 'absolute.txt').resolve()), receive_status='RECEIVED', size_bytes=3))
        (settings.data_dir / 'downloads/monthly/untracked.txt').write_bytes(b'abc')
        db.commit()
    page = client.get(PREFIX + '/local-folders', params={'instance_id': instance, 'page_size': 1})
    assert page.status_code == 200, page.text
    folders = page.json()
    assert folders['total'] == 1 and not folders['has_more']
    folder = folders['items'][0]
    assert folder['name'] == 'monthly' and folder['file_count'] == 2
    assert set(folder) == {'id', 'name', 'file_count', 'created_at'}
    chosen = []
    for number in [1, 2]:
        response = client.get(PREFIX + f"/local-folders/{folder['id']}/files",
                              params={'instance_id': instance, 'page': number, 'page_size': 1})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body['total'] == 2 and body['has_more'] == (number == 1)
        assert 'local_path' not in body['items'][0]
        chosen.extend(row['id'] for row in body['items'])
    assert set(chosen) == {'a', 'b'}
    assert client.get(PREFIX + '/local-folders?instance_id=' + other).json()['items'][0]['file_count'] == 1
    assert client.get(PREFIX + '/local-folders/not-found/files').status_code == 404
    assert client.get(PREFIX + '/local-folders?page_size=101').status_code == 422


def test_local_folder_lists_legacy_imports_and_empty_download_runs_without_moving_files(client):
    from app.local_storage import ensure_download_folder, folder_file_ids
    login(client)
    instance = connection(client)
    settings = client.app.state.settings
    with client.app.state.session_factory() as db:
        old = saved_file(db, settings, instance, 'legacy', 'downloads/legacy-id/old.txt')
        saved_file(db, settings, instance, 'imported', 'imports/import-id/file-id')
        run = Run(kind='WORKFLOW', instance_id=instance, config_snapshot={'name': '新任务'})
        db.add(run)
        db.flush()
        empty = ensure_download_folder(db, run, settings)
        db.commit()
        assert old.local_path == 'downloads/legacy-id/old.txt'
        assert (settings.data_dir / old.local_path).read_bytes() == b'abc'
    folders = client.get(PREFIX + '/local-folders', params={'instance_id': instance, 'page_size': 1}).json()
    assert folders['total'] == 3 and folders['has_more']
    all_folders = client.get(PREFIX + '/local-folders', params={'instance_id': instance, 'page_size': 100}).json()['items']
    assert next(row for row in all_folders if row['id'] == empty['id'])['file_count'] == 0
    with client.app.state.session_factory() as db:
        selected = [folder_file_ids(db, settings, row['id'], instance) for row in all_folders]
        assert {identifier for group in selected for identifier in group} == {'legacy', 'imported'}


def test_local_folder_ignores_symlinked_files_and_parents(client, tmp_path):
    login(client)
    instance = connection(client)
    settings = client.app.state.settings
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.txt').write_bytes(b'abc')
    directory = settings.data_dir / 'downloads' / 'linked'
    directory.parent.mkdir(parents=True, exist_ok=True)
    try:
        directory.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip('Creating symlinks requires Windows developer mode or administrator rights')
    with client.app.state.session_factory() as db:
        db.add(File(instance_id=instance, original_name='secret', upload_name='secret',
                    receive_status='RECEIVED', size_bytes=3, local_path='downloads/linked/secret.txt'))
        db.commit()
    response = client.get(PREFIX + '/local-folders')
    assert response.status_code == 200, response.text
    assert response.json()['total'] == 0


def test_local_folder_keeps_instance_specific_file_records_for_shared_bytes(client):
    login(client)
    instance = connection(client)
    other = connection(client, 'Other')
    settings = client.app.state.settings
    with client.app.state.session_factory() as db:
        saved_file(db, settings, instance, 'original', 'downloads/shared/body.txt')
        db.flush()
        saved_file(db, settings, other, 'reused', 'downloads/shared/body.txt')
        db.commit()
    folder = client.get(PREFIX + '/local-folders').json()['items'][0]
    rows = client.get(PREFIX + f"/local-folders/{folder['id']}/files").json()['items']
    assert {row['id'] for row in rows} == {'original', 'reused'}
    scoped = client.get(PREFIX + f"/local-folders/{folder['id']}/files", params={'instance_id': instance}).json()['items']
    assert [row['id'] for row in scoped] == ['original']


def test_legacy_download_batch_groups_all_596_files_by_successful_body_provenance(client):
    from app.local_storage import batch_folder_metadata, ensure_download_folder, folder_file_ids
    login(client)
    instance = connection(client)
    other = connection(client, 'Other')
    settings = client.app.state.settings
    started = datetime(2026, 10, 23, 10, 29, 19, 595113, tzinfo=timezone.utc)
    with client.app.state.session_factory() as db:
        workflow = Workflow(id='publication', name='工作刊物预发布', instance_id=instance)
        db.add(workflow)
        db.flush()
        origin = Run(id='actual-batch', kind='WORKFLOW', workflow_id=workflow.id, instance_id=instance,
                     status='NEEDS_REVIEW', config_snapshot={'name': '工作刊物预发布'}, started_at=started)
        earlier = Run(id='failed-scan', kind='WORKFLOW', workflow_id=workflow.id, instance_id=instance,
                      status='FAILED', config_snapshot={'name': '旧任务'}, started_at=started.replace(hour=9))
        reused = Run(id='reused-bodies', kind='WORKFLOW', instance_id=instance,
                     status='SUCCEEDED', config_snapshot={'name': '重用任务'}, started_at=started.replace(hour=11))
        db.add_all([origin, earlier, reused])
        db.flush()
        skipped_folder = ensure_download_folder(db, reused, settings)
        expected = batch_folder_metadata(origin)
        db.add(Operation(run_id=earlier.id, step='download', status='SUCCEEDED', input_data={'source_scan': True}))
        original_paths = {}
        for number in range(596):
            identifier = f'legacy-{number:03d}'
            relative = f'downloads/{identifier}/{identifier}.txt'
            original_paths[identifier] = relative
            item = saved_file(db, settings, instance, identifier, relative, workflow_id=workflow.id)
            db.add_all([
                Operation(run_id=earlier.id, file_id=item.id, step='download', status='FAILED'),
                Operation(run_id=origin.id, file_id=item.id, step='download', status='SUCCEEDED',
                          confirmed_at=started, result={'size_bytes': 3}),
                Operation(run_id=reused.id, file_id=item.id, step='download', status='SUCCEEDED',
                          result={'skipped': True, 'reason': 'BODY_ALREADY_SAVED'}),
            ])
        saved_file(db, settings, other, 'instance-copy', original_paths['legacy-000'])
        db.commit()
        assert folder_file_ids(db, settings, expected['id'], other) == ['instance-copy']
    response = client.get(PREFIX + '/local-folders', params={'instance_id': instance}).json()
    assert response['total'] == 1
    folder = response['items'][0]
    assert folder['id'] == expected['id'] and folder['name'] == '工作刊物预发布_20261023_182919_595113'
    assert folder['file_count'] == 596 and folder['id'] != skipped_folder['id']
    selected = []
    for page in range(1, 7):
        response = client.get(PREFIX + f"/local-folders/{folder['id']}/files",
                              params={'instance_id': instance, 'page': page, 'page_size': 100}).json()
        assert response['total'] == 596 and response['has_more'] == (page < 6)
        selected.extend(row['id'] for row in response['items'])
    assert len(selected) == len(set(selected)) == 596
    assert set(selected) == set(original_paths)
    assert client.get(PREFIX + '/local-folders', params={'instance_id': instance}).json()['items'][0]['id'] == folder['id']
    with client.app.state.session_factory() as db:
        assert set(folder_file_ids(db, settings, folder['id'], instance)) == set(original_paths)
        assert db.get(Run, origin.id).result == {}
        for identifier, relative in original_paths.items():
            assert db.get(File, identifier).local_path == relative
            assert (settings.data_dir / relative).read_bytes() == b'abc'
        assert not (settings.data_dir / expected['path']).exists()


def test_download_batch_ownership_uses_confirmation_and_ignores_superseded_or_reused_attempts(client):
    from app.local_storage import batch_folder_metadata, ensure_download_folder, local_folders
    login(client)
    instance = connection(client)
    settings = client.app.state.settings
    with client.app.state.session_factory() as db:
        workflow = Workflow(id='same-workflow', name='同一工作流', instance_id=instance)
        db.add(workflow)
        db.flush()
        runs = [Run(id=identifier, kind='WORKFLOW', workflow_id=workflow.id, instance_id=instance,
                    status='SUCCEEDED', config_snapshot={}, started_at=datetime(2026, 10, 23, hour, tzinfo=timezone.utc))
                for hour, identifier in enumerate(['first-batch', 'second-batch', 'late-success', 'superseded', 'reuse'], 1)]
        db.add_all(runs)
        db.flush()
        first, second, late, superseded, reuse = runs
        a = saved_file(db, settings, instance, 'old-first', 'downloads/old-first/a.txt', workflow_id=workflow.id)
        b = saved_file(db, settings, instance, 'old-second', 'downloads/old-second/b.txt', workflow_id=workflow.id)
        second_folder = ensure_download_folder(db, second, settings)
        saved_file(db, settings, instance, 'new-second', second_folder['path'] + '/new.txt', workflow_id=workflow.id)
        db.add_all([
            Operation(run_id=late.id, file_id=a.id, step='download', status='SUCCEEDED',
                      created_at=first.started_at, confirmed_at=late.started_at),
            Operation(run_id=superseded.id, file_id=a.id, step='download', status='SUCCEEDED',
                      confirmed_at=first.started_at, result={'superseded_by': 'replacement'}),
            Operation(run_id=reuse.id, file_id=a.id, step='download', status='SUCCEEDED',
                      confirmed_at=first.started_at, result={'reason': 'BODY_ALREADY_SAVED'}),
            Operation(run_id=first.id, file_id=a.id, step='download', status='SUCCEEDED',
                      confirmed_at=second.started_at),
            Operation(run_id=second.id, file_id=b.id, step='download', status='SUCCEEDED',
                      confirmed_at=second.started_at),
        ])
        db.commit()
        folders = local_folders(db, settings, instance)
        assert len(folders) == 2
        expected_first = batch_folder_metadata(first, workflow.name)
        assert {folder['id']: {item.id for item in folder['files']} for folder in folders} == {
            expected_first['id']: {'old-first'}, second_folder['id']: {'old-second', 'new-second'}}


def test_legacy_imports_group_by_import_run_and_keep_shared_instance_records(client):
    from app.local_storage import local_folders
    login(client)
    instance = connection(client)
    other = connection(client, 'Other')
    settings = client.app.state.settings
    with client.app.state.session_factory() as db:
        imports = [Run(id=identifier, kind='IMPORT', instance_id=instance, status='SUCCEEDED',
                       config_snapshot={'name': '导入资料'}, started_at=datetime(2026, 10, 23, hour, tzinfo=timezone.utc))
                   for hour, identifier in enumerate(['import-one', 'import-two'], 1)]
        db.add_all(imports)
        db.flush()
        saved_file(db, settings, instance, 'import-a', 'imports/import-a/body', import_run_id=imports[0].id)
        saved_file(db, settings, instance, 'import-b', 'imports/import-b/body', import_run_id=imports[0].id)
        saved_file(db, settings, instance, 'import-c', 'imports/import-c/body', import_run_id=imports[1].id)
        saved_file(db, settings, other, 'import-copy', 'imports/import-a/body')
        db.commit()
        folders = local_folders(db, settings, instance)
        assert len(folders) == 2
        assert sorted(sorted(item.id for item in folder['files']) for folder in folders) == [['import-a', 'import-b'], ['import-c']]
        other_folder = local_folders(db, settings, other)[0]
        assert other_folder['id'] == next(folder['id'] for folder in folders if len(folder['files']) == 2)
        assert [item.id for item in other_folder['files']] == ['import-copy']
