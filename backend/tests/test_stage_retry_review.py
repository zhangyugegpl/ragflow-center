import httpx
from sqlalchemy import select

from app.core import AppError
from app.models import Document, File, Operation, Run, now
from test_metadata import MetadataRemote, preview_run
from test_stage_retries import staged_run
from test_worker import Remote, bind_remote, store


def test_rejected_read_after_convert_does_not_authorize_another_convert(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    item = {'id': 'remote-body', 'name': 'body.txt', 'association_verified': True, 'associations': []}
    remote = Remote(files=[item])
    reads = []
    def find_file(*_args):
        reads.append(True)
        if len(reads) == 2:
            # The conversion was accepted; only its subsequent GET was rejected.
            raise AppError('RAGFLOW_HTTP_ERROR', 'GET file list returned 429', 502,
                           http_status=429, request_rejected=True, request_method='GET')
        return dict(item)
    remote.find_file = find_file
    bind_remote(monkeypatch, remote)
    with factory() as db:
        files, run = staged_run(db, settings, steps=['map'], count=1)
        files[0].remote_file_id, files[0].folder_id = 'remote-body', 'folder'
        db.commit()
        process_run(db, run, settings)
        assert len(remote.conversions) == 1, 'rejected readback cleared an already sent conversion intent'


def test_restart_uses_the_already_claimed_uncertain_attempt_before_spending_another_budget(store, monkeypatch):
    from app.executor import process_run
    from app.stage_retry import claim_retry
    from app.worker import recover_interrupted
    settings, factory = store
    reads = []
    remote = Remote()
    remote.iter_files = lambda folder: reads.append(folder) or iter(())
    bind_remote(monkeypatch, remote)
    with factory() as db:
        files, run = staged_run(db, settings, limit=1, steps=['upload'], count=1)
        files[0].receive_status, files[0].local_path, files[0].size_bytes = 'RECEIVED', 'body.txt', 4
        settings.data_dir.joinpath('body.txt').write_bytes(b'body')
        run.status = 'RUNNING'
        old = Operation(run_id=run.id, file_id=files[0].id, step='upload', status='UNKNOWN',
                        sent_at=now(), input_data={'folder_id': 'folder', 'filename_unique': True},
                        result={'write_uncertain': True}, error={'code': 'RAGFLOW_TIMEOUT'})
        db.add(old); db.commit()
        pending = claim_retry(db, run, old)
        pending_id, run_id = pending.id, run.id
        assert pending.result['stage_retry']['used'] == 1
    # Crash after claim commit, before the budgeted readback starts.
    with factory() as db:
        recover_interrupted(db)
        process_run(db, db.get(Run, run_id), settings)
        assert len(reads) == 1, 'the committed retry was discarded without performing its readback'
        active = [op for op in db.scalars(select(Operation)) if not op.result.get('superseded_by')]
        assert len(active) == 1 and active[0].id == pending_id


def test_real_download_transport_error_is_eligible_for_stage_retry(store, monkeypatch):
    from app.executor import process_run
    from app.integrations import downloads
    settings, factory = store
    settings.allowed_download_hosts = ('files.example.test',)
    requests = []
    def transport(request):
        requests.append(request)
        if len(requests) == 1:
            raise httpx.ConnectError('temporary connection failure', request=request)
        return httpx.Response(200, headers={'content-length': '4'}, stream=httpx.ByteStream(b'body'))
    monkeypatch.setattr(downloads.socket, 'getaddrinfo', lambda *_args, **_kwargs: [(2, 1, 6, '', ('93.184.216.34', 443))])
    original = httpx.Client
    monkeypatch.setattr(downloads.httpx, 'Client', lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(transport)))
    bind_remote(monkeypatch, Remote())
    with factory() as db:
        _, run = staged_run(db, settings, steps=['download'], count=1)
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED', run.error
        assert len(requests) == 2


def test_standalone_metadata_retry_includes_documents_linked_to_a_local_file(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote()
    reads = []
    original_read = remote.read_metadata
    def read(dataset, document):
        reads.append(document)
        if len(reads) == 2:
            raise AppError('RAGFLOW_TIMEOUT', 'temporary metadata read failure', 504)
        return original_read(dataset, document)
    remote.read_metadata = read
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file = File(id='existing-body', instance_id='rf', original_name='one.txt', upload_name='one.txt')
        db.add(file); db.flush()
        db.add(Document(instance_id='rf', file_id=file.id, dataset_id='a', document_id='one'))
        db.commit()
        run = preview_run(db, [{'id': 'one', 'value': 0}])
        run.config_snapshot = {**run.config_snapshot, 'execution_mode': 'automatic', 'stage_retry_limit': 1}
        db.commit(); process_run(db, run, settings)
        assert run.status == 'SUCCEEDED', run.error
        assert len(remote.writes) == 1


def test_recovered_folder_receipt_continues_the_original_files_instead_of_finishing_empty(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote, created = Remote(), []
    def create_folder(name):
        created.append(name)
        raise TimeoutError('folder response lost')
    remote.create_folder = create_folder
    remote.folders = lambda **_kwargs: {'items': [{'id': 'created', 'name': created[0]}], 'has_more': False}
    bind_remote(monkeypatch, remote)
    with factory() as db:
        files, run = staged_run(db, settings, steps=['upload'], count=1)
        settings.data_dir.joinpath('body.txt').write_bytes(b'body')
        files[0].local_path, files[0].size_bytes, files[0].receive_status = 'body.txt', 4, 'RECEIVED'
        run.config_snapshot = {**run.config_snapshot, 'folder': {'mode': 'create', 'name': 'new folder', 'filename_unique': True}}
        db.commit(); process_run(db, run, settings)
        assert len(remote.uploads) == 1, 'folder recovery finished the stage without uploading its original input'
        assert run.status == 'SUCCEEDED' and files[0].remote_file_id


def test_recovered_first_upload_batch_keeps_the_not_yet_started_original_batch(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote, calls = Remote(), []
    ordinary_upload = remote.upload
    def upload(folder, items):
        calls.append(len(items))
        if len(calls) == 1:
            remote.uploads.extend(items)
            remote.remote_files = [{'id': 'first-' + name, 'name': name, 'size_bytes': 4,
                                    'association_verified': True, 'associations': []} for name, _path in items]
            raise TimeoutError('first batch response lost')
        return ordinary_upload(folder, items)
    remote.upload = upload
    bind_remote(monkeypatch, remote)
    with factory() as db:
        files, run = staged_run(db, settings, steps=['upload'], count=11)
        settings.data_dir.joinpath('body.txt').write_bytes(b'body')
        for file in files:
            file.local_path, file.size_bytes, file.receive_status = 'body.txt', 4, 'RECEIVED'
        db.commit(); process_run(db, run, settings)
        assert calls == [10, 1], 'readback of the first batch dropped the unstarted second batch'
        assert run.status == 'SUCCEEDED' and all(file.remote_file_id for file in files)
