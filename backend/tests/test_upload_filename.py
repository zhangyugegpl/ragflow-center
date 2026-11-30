from copy import deepcopy

import pytest
from sqlalchemy import select

from app.integrations.downloads import stable_upload_name
from app.models import Connection, File, Operation, Run, Workflow, now
from test_api import PREFIX, client, connection, login
from test_worker import Remote, bind_remote, store


def upload_run(db, settings, flag=None, original='report.txt', identifier='body'):
    local_name = stable_upload_name(original, identifier)
    settings.data_dir.joinpath(local_name).write_bytes(b'body')
    file = File(id=identifier, instance_id='rf', original_name=original, upload_name=local_name,
                local_path=local_name, receive_status='RECEIVED', size_bytes=4)
    folder = {'mode': 'existing', 'folder_id': 'folder'}
    if flag is not None:
        folder['filename_unique'] = flag
    run = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={'execution_mode': 'automatic',
        'steps': ['upload'], 'source': {'type': 'local_files'}, 'folder': folder},
        input_snapshot={'file_ids': [file.id]})
    db.add_all([file, run]); db.commit()
    return file, run


@pytest.mark.parametrize('flag', [None, False, True])
def test_upload_flag_changes_remote_name_and_preserves_stable_local_body(store, monkeypatch, flag):
    from app.executor import process_run
    settings, factory = store
    remote = Remote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file, run = upload_run(db, settings, flag)
        saved = file.local_path
        process_run(db, run, settings)
        expected = stable_upload_name('report.txt', file.id) if flag else 'report.txt'
        assert run.status == 'SUCCEEDED', run.error
        assert remote.uploads[0][0] == expected
        assert file.upload_name == expected
        assert file.local_path == saved and settings.data_dir.joinpath(saved).read_bytes() == b'body'
        receipt = db.scalar(select(Operation).where(Operation.file_id == file.id))
        assert receipt.input_data['upload_name'] == expected
        assert receipt.input_data['filename_unique'] is bool(flag)


def test_new_download_path_is_stable_even_when_remote_name_is_plain(store):
    from app.local_storage import download_relative
    settings, factory = store
    with factory() as db:
        file, run = upload_run(db, settings, False)
        file.upload_name = 'report.txt'
        path = download_relative(db, run, file, settings)
        assert path.endswith('/' + stable_upload_name('report.txt', file.id))
        assert path != 'report.txt'


def test_existing_uploaded_body_is_not_renamed_when_flag_is_off(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file, run = upload_run(db, settings, False)
        original = file.upload_name
        file.remote_file_id, file.folder_id = 'already-uploaded', 'folder'
        db.commit()
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED'
        assert file.upload_name == original and file.remote_file_id == 'already-uploaded'
        assert remote.uploads == []


def test_existing_unsent_upload_receipt_retains_its_frozen_legacy_name(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file, run = upload_run(db, settings, False)
        legacy = file.upload_name
        db.add(Operation(run_id=run.id, file_id=file.id, step='upload',
                         input_data={'folder_id': 'folder', 'upload_name': legacy, 'size_bytes': 4}))
        db.commit()
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED'
        assert remote.uploads[0][0] == legacy and file.upload_name == legacy


def test_identical_original_names_use_individual_receipts_and_actual_server_names(store):
    from app.executor import upload_step
    settings, factory = store
    requests = []
    class RenamingRemote(Remote):
        def upload(self, folder, files):
            requests.append([name for name, _ in files])
            ordinal = len(requests)
            name = 'report.txt' if ordinal == 1 else 'report(1).txt'
            return [{'id': 'remote-' + str(ordinal), 'name': name, 'size': 4}]
    with factory() as db:
        first, run = upload_run(db, settings, False)
        other_path = stable_upload_name('report.txt', 'other')
        settings.data_dir.joinpath(other_path).write_bytes(b'else')
        second = File(id='other', instance_id='rf', original_name='report.txt', upload_name=other_path,
                      local_path=other_path, receive_status='RECEIVED', size_bytes=4)
        db.add(second); db.commit()
        result = upload_step(db, run, [first, second], RenamingRemote(), settings)
        assert {file.id for file in result} == {first.id, second.id}
        assert requests == [['report.txt'], ['report.txt']]
        assert (first.remote_file_id, first.upload_name) == ('remote-1', 'report.txt')
        assert (second.remote_file_id, second.upload_name) == ('remote-2', 'report(1).txt')


def test_plain_name_lost_response_never_claims_a_historical_same_name_and_size(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote(files=[{'id': 'historical', 'name': 'report.txt', 'size_bytes': 4}])
    remote.upload = lambda *_: (_ for _ in ()).throw(TimeoutError('response lost'))
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file, run = upload_run(db, settings, False)
        process_run(db, run, settings)
        receipt = db.scalar(select(Operation).where(Operation.file_id == file.id))
        assert run.status == 'FAILED'
        assert receipt.error['code'] == 'AUTOMATIC_RECOVERY_EXHAUSTED'
        assert receipt.result['write_uncertain'] is True
        assert file.remote_file_id is None


def test_old_uncertain_receipt_uses_frozen_name_even_if_file_name_has_changed(store):
    from app.executor import reconcile_operation
    settings, factory = store
    with factory() as db:
        file, run = upload_run(db, settings, False)
        legacy = file.upload_name
        op = Operation(run_id=run.id, file_id=file.id, step='upload', status='UNKNOWN', sent_at=now(),
                       input_data={'folder_id': 'folder', 'upload_name': legacy, 'size_bytes': 4})
        file.upload_name = 'changed.txt'
        db.add(op); db.commit()
        reconcile_operation(db, run, op, Remote(files=[{'id': 'legacy-id', 'name': legacy, 'size_bytes': 4}]))
        assert op.status == 'SUCCEEDED'
        assert file.remote_file_id == 'legacy-id' and file.upload_name == legacy


@pytest.mark.parametrize('flag', [False, True])
@pytest.mark.parametrize('mode', ['existing', 'create'])
def test_folder_filename_unique_can_be_saved_updated_and_frozen_in_run(client, mode, flag):
    login(client)
    instance = connection(client)
    folder = {'mode': mode, 'filename_unique': flag,
              **({'folder_id': 'folder_a'} if mode == 'existing' else {'name': 'new folder'})}
    config = {'name': 'filename flag', 'instance_id': instance, 'steps': ['upload'],
              'source': {'type': 'local_files', 'file_ids': []}, 'folder': folder, 'dataset_ids': []}
    response = client.post(PREFIX + '/workflows', json=config)
    assert response.status_code == 201, response.text
    identifier = response.json()['id']
    assert client.get(PREFIX + '/workflows/' + identifier).json()['folder'] == folder
    config['folder']['filename_unique'] = not flag
    response = client.patch(PREFIX + '/workflows/' + identifier, json=config)
    assert response.status_code == 200, response.text
    assert response.json()['folder']['filename_unique'] is not flag
    saved_file = File(id='selected', instance_id=instance, original_name='a.txt', upload_name='a__stable.txt',
                      receive_status='RECEIVED', local_path='a__stable.txt', size_bytes=1)
    client.app.state.settings.data_dir.joinpath(saved_file.local_path).write_bytes(b'a')
    with client.app.state.session_factory() as db:
        db.add(saved_file); db.commit()
    response = client.post(PREFIX + f'/workflows/{identifier}/runs', json={'file_ids': [saved_file.id]},
                           headers={'Idempotency-Key': 'frozen-filename'})
    assert response.status_code == 202, response.text
    with client.app.state.session_factory() as db:
        frozen = db.get(Run, response.json()['run_id'])
        assert frozen.config_snapshot['folder']['filename_unique'] is not flag
        updated = deepcopy(config)
        updated['folder']['filename_unique'] = flag
        db.get(Workflow, identifier).config = updated
        db.commit()
        assert frozen.config_snapshot['folder']['filename_unique'] is not flag


@pytest.mark.parametrize('invalid', ['false', 0, 1, None])
def test_filename_flag_rejects_non_boolean_values(client, invalid):
    login(client)
    instance = connection(client)
    response = client.post(PREFIX + '/workflows', json={'name': 'bad flag', 'instance_id': instance,
        'steps': ['upload'], 'source': {'type': 'local_files', 'file_ids': []},
        'folder': {'mode': 'existing', 'folder_id': 'folder_a', 'filename_unique': invalid}, 'dataset_ids': []})
    assert response.status_code == 422, response.text


def test_cross_instance_reuse_keeps_shared_local_path_when_remote_filename_is_plain(store):
    from app.core import workflow_file
    from app.executor import upload_step
    settings, factory = store
    with factory() as db:
        source, _ = upload_run(db, settings)
        source_path, source_name = source.local_path, source.upload_name
        db.add(Connection(id='other-instance', type='ragflow', name='other'))
        workflow = Workflow(id='clone-workflow', instance_id='other-instance', name='clone')
        db.add(workflow); db.flush()
        clone = workflow_file(db, source, workflow.id, workflow.instance_id)
        run = Run(kind='WORKFLOW', instance_id=workflow.instance_id, workflow_id=workflow.id,
                  config_snapshot={'folder': {'mode': 'existing', 'folder_id': 'folder', 'filename_unique': False}})
        db.add(run); db.commit()
        upload_step(db, run, [clone], Remote(), settings)
        assert clone.upload_name == 'report.txt' and clone.remote_file_id
        assert clone.local_path == source_path == source.local_path
        assert source.upload_name == source_name and source.remote_file_id is None
        assert settings.data_dir.joinpath(source_path).read_bytes() == b'body'


def test_plain_uploads_keep_parallel_file_execution(store, monkeypatch):
    import threading
    from app.executor import process_run
    from test_parallel_execution import TwoFiles
    settings, factory = store
    barrier, sent = threading.Barrier(2), []
    class ParallelRemote(Remote):
        def upload(self, folder, files):
            assert len(files) == 1
            barrier.wait(4)
            name, path = files[0]
            sent.append(name)
            return [{'id': 'remote-' + name, 'name': name, 'size_bytes': path.stat().st_size}]
    monkeypatch.setattr('app.executor.client_for', lambda *_: ParallelRemote())
    with factory() as db:
        first, run = upload_run(db, settings, False, original='first.txt')
        second_path = stable_upload_name('second.txt', 'second')
        settings.data_dir.joinpath(second_path).write_bytes(b'else')
        second = File(id='second', instance_id='rf', original_name='second.txt', upload_name=second_path,
                      local_path=second_path, receive_status='RECEIVED', size_bytes=4)
        db.add(second)
        run.input_snapshot = {'file_ids': [first.id, second.id]}
        db.commit()
        db.info['execution_pool'] = TwoFiles()
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED', run.error
        assert sorted(sent) == ['first.txt', 'second.txt']


@pytest.mark.parametrize('response', [
    [{'id': 'remote', 'name': 'report.txt', 'size_bytes': 4.0}],
    [{'id': '', 'name': 'report.txt', 'size_bytes': 4}],
    [{'id': 'remote', 'name': '../report.txt', 'size_bytes': 4}],
    [{'id': 'one', 'name': 'report.txt', 'size_bytes': 4}, {'id': 'two', 'name': 'report.txt', 'size_bytes': 4}],
    *[[{'id': invalid_id, 'name': 'report.txt', 'size_bytes': 4}] for invalid_id in
      ('bad/id', 'bad\\id', '.', '..', 'bad%id', 'bad?id', 'bad#id', 'bad\x00id')],
])
def test_plain_upload_requires_one_valid_complete_receipt(store, response):
    from app.executor import upload_step
    settings, factory = store
    remote = Remote()
    remote.upload = lambda *_: response
    with factory() as db:
        file, run = upload_run(db, settings, False)
        assert upload_step(db, run, [file], remote, settings) == []
        assert file.remote_file_id is None
