from datetime import timedelta
from pathlib import Path
import threading

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from app.core import encrypt_secrets
from app.db import engine_for, session_factory
from app.models import Base, Connection, Document, File, Operation, ParsePolicy, Run, Workflow, now
from app.settings import Settings


@pytest.fixture
def store(tmp_path):
    settings = Settings(database_url=f'sqlite:///{tmp_path / "worker.db"}', data_dir=tmp_path,
                        master_key=Fernet.generate_key().decode(), min_free_bytes=0)
    Base.metadata.create_all(engine_for(settings.database_url))
    factory = session_factory(settings)
    with factory() as db:
        db.add(Connection(id='rf', type='ragflow', name='RAGFlow', config={},
                          secrets_encrypted=encrypt_secrets({'api_key': 'test'}, settings)))
        db.commit()
    yield settings, factory


class Remote:
    def __init__(self, datasets=None, docs=None, files=None):
        self.datasets = datasets or [{'id': 'a'}, {'id': 'b'}]
        self.docs = docs or {}
        self.remote_files = files or []
        self.submissions = []
        self.uploads = []
        self.conversions = []

    def iter_datasets(self):
        yield from self.datasets

    def iter_documents(self, dataset):
        yield from self.docs.get(dataset, [])

    def get_document(self, dataset, document):
        return next((d for d in self.docs.get(dataset, []) if d['document_id'] == document), None)

    def iter_files(self, folder):
        yield from self.remote_files

    def find_file(self, folder, identifier, name=None):
        from app.core import AppError
        matches = [item for item in self.iter_files(folder) if item['id'] == identifier]
        if len(matches) != 1 or not matches[0].get('association_verified'):
            raise AppError('ASSOCIATION_UNVERIFIED', 'File association is not verified')
        return matches[0]

    def submit_parse(self, dataset, ids):
        self.submissions.append((dataset, list(ids)))
        return {'accepted_ids': list(ids)}

    def upload(self, folder, files):
        self.uploads.extend(files)
        return [{'id': 'remote-' + name, 'name': name, 'size_bytes': path.stat().st_size,
                 'associations': [], 'association_verified': True} for name, path in files]

    def convert(self, file_id, dataset_ids, folder_id, file_name=None):
        self.conversions.append((file_id, list(dataset_ids)))
        return {}


def doc(identifier, dataset='a', status='UNSTART'):
    return {'document_id': identifier, 'dataset_id': dataset, 'name': identifier + '.txt',
            'parse_status': status, 'raw_parse_status': status, 'size_bytes': 5, 'progress_msg': ''}


def bind_remote(monkeypatch, remote):
    monkeypatch.setattr('app.executor.Ragflow', lambda *args, **kwargs: remote)


def test_parse_load_selected_libraries_and_round_budget(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote(docs={'a': [doc(str(i)) for i in range(70)] +
                              [doc('running-' + str(i), status='RUNNING') for i in range(19)],
                          'b': [doc('unrelated', 'b', 'UNKNOWN')]})
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={
            'dataset_ids': ['a'], 'running_threshold': 20, 'round_limit': 60})
        db.add(run)
        db.commit()
        process_run(db, run, settings)
        assert run.result['round_summary']['load_count'] == 19
        assert run.result['round_summary']['submitted_count'] == 60
        assert len(remote.submissions) == 6
        assert all(len(ids) <= 10 for _, ids in remote.submissions)
        ops = db.scalars(select(Operation).where(Operation.step == 'parse')).all()
        assert len(ops) == 60 and all(op.status == 'RUNNING' and op.accepted_at for op in ops)


def test_parse_threshold_and_unready_flag_do_not_block_unstarted_document(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote(docs={'a': [doc('candidate'), doc('mine')] +
                              [doc(str(i), status='RUNNING') for i in range(20)]})
    bind_remote(monkeypatch, remote)
    with factory() as db:
        db.add(Document(instance_id='rf', dataset_id='a', document_id='mine', ready_to_parse=False))
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={'dataset_ids': ['a']})
        db.add(run)
        db.commit()
        process_run(db, run, settings)
        assert run.result['round_summary']['blocked_reason'] == 'THRESHOLD_REACHED'
        remote.docs['a'] = [item for item in remote.docs['a'] if item['parse_status'] != 'RUNNING']
        run2 = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={'dataset_ids': ['a']})
        db.add(run2)
        db.commit()
        process_run(db, run2, settings)
        assert remote.submissions == [('a', ['candidate', 'mine'])]


def test_parse_unknown_document_is_ignored_while_unstarted_document_is_submitted(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote(docs={'a': [doc('ok'), doc('unknown', status='UNKNOWN')]})
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={'dataset_ids': ['a']})
        db.add(run)
        db.commit()
        process_run(db, run, settings)
        assert run.result['round_summary']['blocked_reason'] is None
        assert remote.submissions == [('a', ['ok'])]


def test_upload_intent_survives_timeout_and_does_not_replay(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    saved = settings.data_dir / 'file.txt'
    saved.write_text('body')
    remote = Remote()
    def timeout(folder, files):
        with factory() as check:
            intent = check.scalars(select(Operation).where(Operation.step == 'upload')).one()
            assert intent.sent_at is not None and intent.status == 'RUNNING'
        raise TimeoutError('response lost')
    remote.upload = timeout
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file = File(id='local', instance_id='rf', original_name='file.txt', upload_name='stable.txt',
                    local_path='file.txt', receive_status='RECEIVED', size_bytes=4)
        run = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={
            'steps': ['upload'], 'source': {'type': 'local_files'},
            'folder': {'mode': 'existing', 'folder_id': 'folder'}}, input_snapshot={'file_ids': ['local']})
        db.add_all([file, run]); db.commit()
        process_run(db, run, settings)
        assert run.status == 'NEEDS_REVIEW'
        op = db.scalars(select(Operation).where(Operation.step == 'upload')).one()
        assert op.status == 'UNKNOWN' and op.sent_at
        remote.upload = lambda *_: pytest.fail('unknown write must never replay')
        run.status = 'QUEUED'; db.commit()
        process_run(db, run, settings)
        assert db.get(File, 'local').remote_file_id is None


def test_existing_uploaded_body_is_not_uploaded_again(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote()
    remote.upload = lambda *_: pytest.fail('body already uploaded')
    bind_remote(monkeypatch, remote)
    with factory() as db:
        db.add(File(id='existing', instance_id='rf', original_name='a.txt', upload_name='a-stable.txt',
                    remote_file_id='remote', folder_id='folder', local_path='gone.txt', receive_status='RECEIVED'))
        run = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={'steps': ['upload'],
            'source': {'type': 'local_files'}, 'folder': {'mode': 'existing', 'folder_id': 'folder'}},
            input_snapshot={'file_ids': ['existing']})
        db.add(run); db.commit()
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED', run.error


def test_mapping_partial_never_replays_conversion(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote(docs={'a': [doc('d')]}, files=[{'id': 'f', 'name': 'a.txt', 'size_bytes': 1,
        'associations': [], 'association_verified': True}])
    def convert(file_id, datasets, folder_id, file_name=None):
        remote.conversions.append((file_id, datasets))
        remote.remote_files[0]['associations'] = [{'dataset_id': 'a', 'document_id': 'd'}]
        return {}
    remote.convert = convert
    bind_remote(monkeypatch, remote)
    with factory() as db:
        db.add(File(id='file', instance_id='rf', original_name='a.txt', upload_name='a.txt',
                    remote_file_id='f', folder_id='folder'))
        run = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={'steps': ['map'],
            'source': {'type': 'local_files'}, 'dataset_ids': ['a', 'b']}, input_snapshot={'file_ids': ['file']})
        db.add(run); db.commit()
        process_run(db, run, settings)
        assert run.status == 'NEEDS_REVIEW'
        assert remote.conversions == [('f', ['a', 'b'])]
        assert len(db.scalars(select(Document)).all()) == 1
        run.status = 'QUEUED'; db.commit()
        process_run(db, run, settings)
        assert len(remote.conversions) == 1


def test_restart_turns_sent_write_unknown_but_unsent_work_pending(store):
    from app.worker import recover_interrupted
    settings, factory = store
    with factory() as db:
        run = Run(kind='WORKFLOW', instance_id='rf', status='RUNNING')
        db.add(run); db.flush()
        sent = Operation(run_id=run.id, step='upload', status='RUNNING', sent_at=now())
        unsent = Operation(run_id=run.id, step='download', status='RUNNING')
        receipt = Operation(run_id=run.id, step='_request', status='SUCCEEDED')
        db.add_all([sent, unsent, receipt]); db.commit()
        recover_interrupted(db)
        assert sent.status == 'UNKNOWN' and unsent.status == 'PENDING'
        assert receipt.status == 'SUCCEEDED' and run.status == 'NEEDS_REVIEW'


def test_cron_skips_overlap_and_advances_from_now(store):
    from app.worker import schedule_due
    settings, factory = store
    current = now()
    with factory() as db:
        workflow = Workflow(id='workflow', name='cron', instance_id='rf', next_due_at=current-timedelta(days=5),
            config={'steps': ['parse_ready'], 'source': {'type': 'datasets'}, 'dataset_ids': ['a'],
                    'schedule': {'enabled': True, 'cron': '0 2 * * *', 'timezone': 'Asia/Shanghai'}})
        db.add(workflow); db.flush()
        db.add(Run(kind='WORKFLOW', instance_id='rf', workflow_id='workflow', status='QUEUED'))
        db.commit()
        schedule_due(db, current)
        runs = db.scalars(select(Run)).all()
        assert len(runs) == 2 and sum(r.status == 'SKIPPED' for r in runs) == 1
        assert workflow.next_due_at.replace(tzinfo=current.tzinfo) > current


def test_action_guard_blocks_remote_write_after_lock_loss(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        settings.data_dir.joinpath('a.txt').write_text('a')
        db.add(File(id='guarded', instance_id='rf', original_name='a.txt', upload_name='a.txt',
                    local_path='a.txt', receive_status='RECEIVED', size_bytes=1))
        run = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={'steps': ['upload'],
            'source': {'type': 'local_files'}, 'folder': {'mode': 'existing', 'folder_id': 'folder'}},
            input_snapshot={'file_ids': ['guarded']})
        db.add(run); db.commit()
        db.info['action_guard'] = lambda: False
        process_run(db, run, settings)
        assert not remote.uploads


def test_source_page_failure_keeps_prior_cursor_items_and_never_partially_commits_page(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    stamp = now()
    page1 = [{'id': 1, 'filename': 'a.txt', 'url': 'https://files.example/a', 'updated': stamp, 'title': 'one'}]
    page2 = [{'id': 2, 'filename': 'b.txt', 'url': 'https://files.example/b', 'updated': stamp, 'title': 'two'},
             {'id': 3, 'filename': 'c.txt', 'url': 'https://files.example/c', 'updated': stamp, 'title': {'nested': 'unsafe'}}]
    cursor1 = {'updated_at': {'type': 'datetime', 'value': stamp.isoformat()}, 'business_key': 1}
    cursor2 = {**cursor1, 'business_key': 3}
    monkeypatch.setattr('app.integrations.sources.iter_source_rows', lambda *_args, **_kwargs: iter([
        (page1, cursor1, cursor2), (page2, cursor2, cursor2)]))
    with factory() as db:
        db.add(Connection(id='source', type='postgresql', name='source', config={}, secrets_encrypted=''))
        workflow = Workflow(id='sql-workflow', name='SQL', instance_id='rf', config={})
        db.add(workflow); db.flush()
        run = Run(kind='WORKFLOW', workflow_id=workflow.id, instance_id='rf', config_snapshot={
            'steps': ['download'], 'source': {'type': 'sql', 'connection_id': 'source', 'sql': 'SELECT * FROM source',
                'mapping': {'business_key': 'id', 'file_name': 'filename', 'file_url': 'url', 'updated_at': 'updated', 'metadata': {'title': 'title'}}}})
        db.add(run); db.commit()
        process_run(db, run, settings)
        assert run.status == 'FAILED'
        db.refresh(workflow)
        assert workflow.cursor == cursor1
        assert [file.business_key for file in db.scalars(select(File))] == ['1']
        assert len(db.scalars(select(Operation).where(Operation.step == 'download')).all()) == 1


def test_locally_accepted_unstart_is_counted_and_terminal_state_finishes_operation(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote(docs={'a': [doc('occupied'), doc('candidate')]})
    bind_remote(monkeypatch, remote)
    with factory() as db:
        old_run = Run(kind='PARSE_ROUND', instance_id='rf', status='SUCCEEDED')
        local = Document(instance_id='rf', dataset_id='a', document_id='occupied', ready_to_parse=True)
        db.add_all([old_run, local]); db.flush()
        old_op = Operation(run_id=old_run.id, document_ref_id=local.id, dataset_id='a', document_id='occupied',
                           step='parse', status='RUNNING', sent_at=now(), accepted_at=now())
        db.add(old_op)
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={'dataset_ids': ['a'], 'running_threshold': 1})
        db.add(run); db.commit()
        process_run(db, run, settings)
        assert run.result['round_summary']['load_count'] == 1 and not remote.submissions
        remote.docs['a'][0]['parse_status'] = 'DONE'
        another = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={'dataset_ids': ['a']})
        db.add(another); db.commit()
        process_run(db, another, settings)
        assert old_op.status == 'SUCCEEDED' and old_op.confirmed_at
        assert remote.submissions == [('a', ['candidate'])]


def test_read_only_upload_reconcile_records_remote_success_without_any_write(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote(files=[{'id': 'recovered', 'name': 'stable.txt', 'size_bytes': 4,
                            'associations': [], 'association_verified': True}])
    remote.upload = lambda *_: pytest.fail('reconcile must not write')
    bind_remote(monkeypatch, remote)
    with factory() as db:
        old = Run(kind='WORKFLOW', instance_id='rf', status='NEEDS_REVIEW')
        file = File(id='recover-file', instance_id='rf', original_name='original.txt', upload_name='stable.txt', size_bytes=4)
        db.add_all([old, file]); db.flush()
        intent = Operation(run_id=old.id, file_id=file.id, step='upload', status='UNKNOWN', sent_at=now(),
                           input_data={'folder_id': 'folder', 'upload_name': 'stable.txt', 'size_bytes': 4})
        db.add(intent); db.flush()
        run = Run(kind='RECONCILE', instance_id='rf', input_snapshot={'operation_ids': [intent.id], 'source_run_id': old.id})
        db.add(run); db.commit()
        process_run(db, run, settings)
        assert file.remote_file_id == 'recovered' and intent.status == 'SUCCEEDED'
        assert run.status == 'SUCCEEDED'


def test_unknown_parse_submission_keeps_later_batch_progress_out_of_review(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote(docs={'a': [doc(str(i)) for i in range(25)]})
    def timeout(dataset, ids):
        remote.submissions.append((dataset, ids))
        raise TimeoutError('response lost')
    remote.submit_parse = timeout
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={'dataset_ids': ['a']})
        db.add(run); db.commit()
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED' and len(remote.submissions) == 3
        assert len(db.scalars(select(Operation).where(Operation.status == 'UNKNOWN')).all()) == 25


def test_safe_failed_download_resume_reuses_saved_source_page_and_completed_upload(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote()
    bind_remote(monkeypatch, remote)
    stamp = now()
    cursor = {'updated_at': {'type': 'datetime', 'value': stamp.isoformat()}, 'business_key': 2}
    rows = [{'id': 1, 'filename': 'bad.txt', 'url': 'https://files.example/bad', 'updated': stamp},
            {'id': 2, 'filename': 'good.txt', 'url': 'https://files.example/good', 'updated': stamp}]
    def source(*args, **kwargs):
        yield rows, cursor, cursor
    monkeypatch.setattr('app.integrations.sources.iter_source_rows', source)
    def download(url, path, settings):
        if url.endswith('bad'):
            raise RuntimeError('download failed before remote upload')
        path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(b'x')
        return {'size_bytes': 1, 'checksum': 'test'}
    monkeypatch.setattr('app.executor.download_file', download)
    with factory() as db:
        db.add(Connection(id='source', type='postgresql', name='source', config={}, secrets_encrypted=''))
        workflow = Workflow(id='retry-workflow', name='SQL', instance_id='rf', config={})
        db.add(workflow); db.flush()
        run = Run(kind='WORKFLOW', workflow_id=workflow.id, instance_id='rf', config_snapshot={
            'steps': ['download', 'upload'], 'source': {'type': 'sql', 'connection_id': 'source', 'sql': 'SELECT * FROM source',
                'mapping': {'business_key': 'id', 'file_name': 'filename', 'file_url': 'url', 'updated_at': 'updated'}},
            'folder': {'mode': 'existing', 'folder_id': 'folder'}})
        db.add(run); db.commit()
        process_run(db, run, settings)
        assert run.status == 'PARTIAL_FAILED' and len(remote.uploads) == 1
        old = db.scalars(select(Operation).where(Operation.run_id == run.id, Operation.step == 'download', Operation.status == 'FAILED')).one()
        retry = Operation(run_id=run.id, file_id=old.file_id, step='download', attempt=2, input_data=old.input_data)
        db.add(retry); db.flush()
        old.result = {**old.result, 'superseded_by': retry.id}
        run.status = 'QUEUED'; db.commit()
        monkeypatch.setattr('app.integrations.sources.iter_source_rows', lambda *_args, **_kwargs: pytest.fail('confirmed source page is frozen'))
        def succeeds(url, path, settings):
            path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(b'y')
            return {'size_bytes': 1, 'checksum': 'test'}
        monkeypatch.setattr('app.executor.download_file', succeeds)
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED' and len(remote.uploads) == 2
        assert old.status == 'FAILED' and retry.status == 'SUCCEEDED'


def test_schedule_tick_remains_available_during_long_file_download(store, monkeypatch):
    from app.executor import process_run
    from app.worker import tick
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    entered, release = threading.Event(), threading.Event()
    def slow_download(url, path, settings):
        entered.set()
        assert release.wait(15)
        path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(b'x')
        return {'size_bytes': 1, 'checksum': 'test'}
    monkeypatch.setattr('app.executor.download_file', slow_download)
    with factory() as db:
        workflow = Workflow(id='due-while-download', name='cron', instance_id='rf', next_due_at=now()-timedelta(minutes=1),
            config={'steps': ['parse_ready'], 'source': {'type': 'datasets'}, 'dataset_ids': ['a'],
                    'schedule': {'enabled': True, 'cron': '0 2 * * *', 'timezone': 'Asia/Shanghai'}})
        file = File(id='slow-file', instance_id='rf', original_name='slow.txt', upload_name='slow.txt', source_url='https://files.example/slow')
        run = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={'steps': ['download'], 'source': {'type': 'local_files'}},
                  input_snapshot={'file_ids': ['slow-file']})
        db.add_all([workflow, file, run]); db.commit()
        run_id = run.id
    def execute():
        with factory() as db:
            process_run(db, db.get(Run, run_id), settings)
    thread = threading.Thread(target=execute)
    thread.start()
    try:
        assert entered.wait(10)
        tick(settings)
        with factory() as db:
            assert db.scalar(select(Run).where(Run.workflow_id == 'due-while-download', Run.trigger == 'CRON')) is not None
    finally:
        release.set(); thread.join(timeout=15)
    assert not thread.is_alive()


def test_reconciled_upload_exposes_pending_map_and_resume_finishes_without_reupload(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote(docs={'a': [doc('d')]}, files=[{'id': 'uploaded', 'name': 'stable.txt', 'size_bytes': 4,
        'associations': [], 'association_verified': True}])
    remote.upload = lambda *_: pytest.fail('already reconciled upload must not resend')
    def convert(file_id, datasets, folder_id, file_name=None):
        remote.conversions.append((file_id, datasets))
        remote.remote_files[0]['associations'] = [{'dataset_id': 'a', 'document_id': 'd'}]
        return {}
    remote.convert = convert
    bind_remote(monkeypatch, remote)
    with factory() as db:
        old = Run(kind='WORKFLOW', instance_id='rf', status='NEEDS_REVIEW', config_snapshot={
            'steps': ['upload', 'map', 'parse_ready'], 'source': {'type': 'local_files'},
            'folder': {'mode': 'existing', 'folder_id': 'folder'}, 'dataset_ids': ['a']},
            input_snapshot={'file_ids': ['recovered-input']})
        file = File(id='recovered-input', instance_id='rf', original_name='original.txt', upload_name='stable.txt', size_bytes=4)
        db.add_all([old, file]); db.flush()
        intent = Operation(run_id=old.id, file_id=file.id, step='upload', status='UNKNOWN', sent_at=now(), input_data={'folder_id': 'folder'})
        db.add(intent); db.flush()
        reconcile = Run(kind='RECONCILE', instance_id='rf', input_snapshot={'operation_ids': [intent.id], 'source_run_id': old.id})
        db.add(reconcile); db.commit()
        process_run(db, reconcile, settings)
        pending = db.scalars(select(Operation).where(Operation.run_id == old.id, Operation.step == 'map', Operation.status == 'PENDING')).one()
        assert old.status == 'PARTIAL_FAILED' and file.remote_file_id == 'uploaded'
        retry = Operation(run_id=old.id, file_id=file.id, step='map', attempt=2, input_data=pending.input_data)
        db.add(retry); db.flush()
        pending.result = {**pending.result, 'superseded_by': retry.id}; old.status = 'QUEUED'; db.commit()
        process_run(db, old, settings)
        assert old.status == 'SUCCEEDED' and intent.status == 'SUCCEEDED'
        assert remote.conversions == [('uploaded', ['a'])]
        assert db.scalars(select(Document)).one().ready_to_parse


def test_reconciled_mapping_continues_metadata_without_replaying_convert(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote(docs={'a': [doc('d')]}, files=[{'id': 'uploaded', 'name': 'stable.txt', 'size_bytes': 4,
        'associations': [{'dataset_id': 'a', 'document_id': 'd'}], 'association_verified': True}])
    remote.convert = lambda *_: pytest.fail('mapping response loss never permits replay')
    values = {'kept': 'old'}
    remote.read_metadata = lambda *_: (dict(values), True)
    def update(dataset, document, new_values):
        values.clear(); values.update(new_values)
    remote.update_metadata = update
    bind_remote(monkeypatch, remote)
    with factory() as db:
        old = Run(kind='WORKFLOW', instance_id='rf', status='NEEDS_REVIEW', config_snapshot={
            'steps': ['map', 'metadata', 'parse_ready'], 'source': {'type': 'local_files'}, 'dataset_ids': ['a']},
            input_snapshot={'file_ids': ['mapped-input']})
        file = File(id='mapped-input', instance_id='rf', original_name='original.txt', upload_name='stable.txt', size_bytes=4,
            remote_file_id='uploaded', folder_id='folder', mapping_targets=['a'], metadata_values={'title': 'saved'},
            source_values={'title': 'saved'}, source_version=now().isoformat())
        db.add_all([old, file]); db.flush()
        intent = Operation(run_id=old.id, file_id=file.id, step='map', status='UNKNOWN', sent_at=now(), input_data={'dataset_ids': ['a']})
        db.add(intent); db.flush()
        reconcile = Run(kind='RECONCILE', instance_id='rf', input_snapshot={'operation_ids': [intent.id], 'source_run_id': old.id})
        db.add(reconcile); db.commit()
        process_run(db, reconcile, settings)
        pending = db.scalars(select(Operation).where(Operation.run_id == old.id, Operation.step == 'metadata', Operation.status == 'PENDING')).one()
        assert pending.input_data['values'] == {'title': 'saved'} and old.status == 'PARTIAL_FAILED'
        retry = Operation(run_id=old.id, file_id=file.id, document_ref_id=pending.document_ref_id, dataset_id='a',
            document_id='d', step='metadata', attempt=2, input_data=pending.input_data)
        db.add(retry); db.flush()
        pending.result = {**pending.result, 'superseded_by': retry.id}; old.status = 'QUEUED'; db.commit()
        process_run(db, old, settings)
        assert old.status == 'SUCCEEDED' and values == {'kept': 'old', 'title': 'saved'}
        assert intent.status == 'SUCCEEDED' and db.scalars(select(Document)).one().ready_to_parse


def test_incremental_metadata_registration_revokes_ready_before_file_pipeline(store, monkeypatch):
    from app.executor import process_run
    from app.metadata import file_metadata_step
    from test_metadata import MetadataRemote
    settings, factory = store
    remote = MetadataRemote()
    remote.remote_files = [{'id': 'uploaded', 'name': 'one.txt', 'size_bytes': 1,
        'associations': [{'dataset_id': 'a', 'document_id': 'one'}], 'association_verified': True}]
    bind_remote(monkeypatch, remote)
    stamp = now()
    cursor = {'updated_at': {'type': 'datetime', 'value': stamp.isoformat()}, 'business_key': 1}
    rows = [{'id': 1, 'filename': 'one.txt', 'url': 'https://files.example/one', 'updated': stamp, 'title': 'new'}]
    monkeypatch.setattr('app.integrations.sources.iter_source_rows', lambda *_args, **_kwargs: iter([(rows, cursor, cursor)]))
    observed = {}
    def inspect_window(db, run, files, client, settings):
        with factory() as check:
            observed['ready'] = check.scalars(select(Document).where(Document.document_id == 'one')).one().ready_to_parse
            observed['pending_metadata'] = len(check.scalars(select(Operation).where(Operation.run_id == run.id,
                Operation.step == 'metadata', Operation.status == 'PENDING', Operation.document_ref_id.is_not(None))).all())
            parse_run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={'dataset_ids': ['a']})
            check.add(parse_run); check.commit()
            process_run(check, parse_run, settings)
        file_metadata_step(db, run, files, client, settings)
    monkeypatch.setattr('app.metadata.file_metadata_step', inspect_window)
    with factory() as db:
        db.add(Connection(id='source', type='postgresql', name='source', config={}, secrets_encrypted=''))
        workflow = Workflow(id='incremental-metadata', name='SQL', instance_id='rf', config={})
        db.add(workflow); db.flush()
        file = File(id='existing-metadata-file', instance_id='rf', workflow_id=workflow.id, business_key='1',
            original_name='one.txt', upload_name='one.txt', remote_file_id='uploaded', folder_id='folder',
            mapping_targets=['a'], metadata_values={'title': 'old'}, source_version='2026-01-01T00:00:00+00:00')
        db.add(file); db.flush()
        db.add(Document(instance_id='rf', dataset_id='a', document_id='one', file_id=file.id, ready_to_parse=True))
        run = Run(kind='WORKFLOW', workflow_id=workflow.id, instance_id='rf', config_snapshot={
            'steps': ['download', 'upload', 'map', 'metadata'], 'folder': {'mode': 'existing', 'folder_id': 'folder'},
            'dataset_ids': ['a'], 'source': {'type': 'sql', 'connection_id': 'source', 'sql': 'SELECT * FROM source',
                'mapping': {'business_key': 'id', 'file_name': 'filename', 'file_url': 'url', 'updated_at': 'updated', 'metadata': {'title': 'title'}}}})
        db.add(run); db.commit()
        process_run(db, run, settings)
        assert observed == {'ready': False, 'pending_metadata': 1}
        assert remote.submissions == [('a', ['one'])]
        assert run.status == 'SUCCEEDED'


def test_cron_metadata_revokes_all_valid_targets_before_execute_window(store, monkeypatch):
    from app.executor import process_run
    from app.metadata import execute_metadata
    from test_metadata import MetadataRemote
    settings, factory = store
    remote = MetadataRemote()
    bind_remote(monkeypatch, remote)
    monkeypatch.setattr('app.integrations.sources.iter_metadata_rows', lambda *_args: iter([{'id': 'one', 'title': 'new'}]))
    observed = {}
    def inspect_window(db, run, client, settings):
        with factory() as check:
            observed['ready'] = check.scalars(select(Document).where(Document.document_id == 'one')).one().ready_to_parse
            observed['phase'] = check.get(Run, run.id).input_snapshot['phase']
            parse_run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={'dataset_ids': ['a']})
            check.add(parse_run); check.commit()
            process_run(check, parse_run, settings)
        execute_metadata(db, run, client, settings)
    monkeypatch.setattr('app.metadata.execute_metadata', inspect_window)
    with factory() as db:
        db.add(Connection(id='source', type='postgresql', name='source', config={}, secrets_encrypted=''))
        db.add(Document(instance_id='rf', dataset_id='a', document_id='one', ready_to_parse=True))
        run = Run(kind='WORKFLOW', trigger='CRON', instance_id='rf', config_snapshot={
            'steps': ['metadata'], 'dataset_ids': ['a'], 'source': {'type': 'metadata_sql', 'connection_id': 'source',
                'sql': 'SELECT * FROM source', 'mapping': {'locator': {'document_id': 'id'}, 'metadata': {'title': 'title'}}}})
        db.add(run); db.commit()
        process_run(db, run, settings)
        assert observed == {'ready': False, 'phase': 'execute'}
        assert remote.submissions == [('a', ['one'])]
        assert run.status == 'SUCCEEDED'


def test_unrelated_instance_lock_does_not_serialize_document_metadata(store, monkeypatch):
    from app.db import advisory_lock
    from app.executor import process_run
    from test_metadata import MetadataRemote
    settings, factory = store
    remote = MetadataRemote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file = File(id='locked-metadata-file', instance_id='rf', original_name='one.txt', upload_name='one.txt', metadata_values={'title': 'new'})
        db.add(file); db.flush()
        document = Document(instance_id='rf', dataset_id='a', document_id='one', file_id=file.id, ready_to_parse=True)
        db.add(document)
        run = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={'steps': ['metadata'], 'source': {'type': 'local_files'}},
            input_snapshot={'file_ids': [file.id]})
        db.add(run); db.commit()
        with advisory_lock(db.get_bind(), 'instance:rf') as (locked, _):
            assert locked
            process_run(db, run, settings)
        assert run.status == 'SUCCEEDED' and remote.metadata['one']['title'] == 'new'


def test_metadata_registration_preserves_existing_attempt_source_snapshot(store, monkeypatch):
    from app.executor import process_run
    from test_metadata import MetadataRemote
    settings, factory = store
    remote = MetadataRemote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file = File(id='frozen-metadata-file', instance_id='rf', original_name='one.txt', upload_name='one.txt',
            metadata_values={'title': 'later source'}, source_version='2026-02-01T00:00:00+00:00')
        db.add(file); db.flush()
        document = Document(instance_id='rf', dataset_id='a', document_id='one', file_id=file.id, ready_to_parse=False)
        db.add(document); db.flush()
        run = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={'steps': ['metadata'], 'source': {'type': 'local_files'}},
            input_snapshot={'file_ids': [file.id]})
        db.add(run); db.flush()
        op = Operation(run_id=run.id, file_id=file.id, document_ref_id=document.id, dataset_id='a', document_id='one',
            step='metadata', input_data={'values': {'title': 'frozen source'}, 'source_values': {'title': 'frozen source'},
                'metadata_source': 'saved-source', 'source_version': '2026-01-01T00:00:00+00:00'})
        db.add(op); db.commit()
        process_run(db, run, settings)
        assert remote.metadata['one']['title'] == 'frozen source'
        assert document.metadata_version == '2026-01-01T00:00:00+00:00'


def test_partial_mapping_continues_confirmed_target_metadata_without_replaying_convert(store, monkeypatch):
    from app.executor import process_run
    from test_metadata import MetadataRemote
    settings, factory = store
    remote = MetadataRemote()
    remote.remote_files = [{'id': 'uploaded', 'name': 'one.txt', 'size_bytes': 1,
        'associations': [], 'association_verified': True}]
    def partial_convert(file_id, datasets, folder_id, file_name=None):
        remote.conversions.append((file_id, list(datasets)))
        remote.remote_files[0]['associations'] = [{'dataset_id': 'a', 'document_id': 'one'}]
        return {}
    remote.convert = partial_convert
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file = File(id='partial-metadata-file', instance_id='rf', original_name='one.txt', upload_name='one.txt',
            remote_file_id='uploaded', folder_id='folder', metadata_values={'title': 'saved'},
            source_values={'title': 'saved'}, source_version=now().isoformat())
        db.add(file)
        run = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={'steps': ['map', 'metadata', 'parse_ready'],
            'dataset_ids': ['a', 'b'], 'source': {'type': 'local_files'}}, input_snapshot={'file_ids': [file.id]})
        db.add(run); db.commit()
        process_run(db, run, settings)
        assert remote.metadata['one'] == {'kept': 'old', 'number': 10, 'title': 'saved'}
        assert remote.conversions == [('uploaded', ['a', 'b'])]
        documents = db.scalars(select(Document).where(Document.file_id == file.id)).all()
        assert len(documents) == 1 and documents[0].dataset_id == 'a'
        metadata_ops = db.scalars(select(Operation).where(Operation.run_id == run.id, Operation.step == 'metadata')).all()
        assert len(metadata_ops) == 1 and metadata_ops[0].status == 'SUCCEEDED' and metadata_ops[0].dataset_id == 'a'
        assert run.status == 'NEEDS_REVIEW'
        parse_run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={'dataset_ids': ['a', 'b']})
        db.add(parse_run); db.commit()
        process_run(db, parse_run, settings)
        assert parse_run.status == 'SUCCEEDED'
        assert remote.submissions == [('a', ['one'])]
        run.status = 'QUEUED'; db.commit()
        process_run(db, run, settings)
        assert len(remote.conversions) == 1 and len(remote.writes) == 1


def test_resumed_source_scan_appends_new_metadata_version_without_losing_old_snapshot(store, monkeypatch):
    from datetime import datetime, timezone
    from app.executor import process_run
    from test_metadata import MetadataRemote
    settings, factory = store
    remote = MetadataRemote()
    remote.remote_files = [{'id': 'uploaded', 'name': 'one.txt', 'size_bytes': 1,
        'associations': [{'dataset_id': 'a', 'document_id': 'one'}], 'association_verified': True}]
    bind_remote(monkeypatch, remote)
    v1, v2 = datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 2, tzinfo=timezone.utc)
    cursor1 = {'updated_at': {'type': 'datetime', 'value': v1.isoformat()}, 'business_key': 1}
    cursor2 = {'updated_at': {'type': 'datetime', 'value': v2.isoformat()}, 'business_key': 1}
    first_row = {'id': 1, 'name': 'one.txt', 'url': 'https://files.example/one', 'updated': v1, 'title': 'v1'}
    def first_scan(*_args, **_kwargs):
        yield [first_row], cursor1, cursor2
        raise RuntimeError('next source page failed')
    def resumed_scan(*_args, **kwargs):
        assert kwargs['cursor'] == cursor1
        yield [{**first_row, 'updated': v2, 'title': 'v2'}], cursor2, cursor2
    monkeypatch.setattr('app.integrations.sources.iter_source_rows', first_scan)
    with factory() as db:
        db.add(Connection(id='source', type='postgresql', name='source', config={}, secrets_encrypted=''))
        workflow = Workflow(id='resumed-source-workflow', name='source', instance_id='rf', config={})
        db.add(workflow); db.flush()
        file = File(id='resumed-source-file', instance_id='rf', workflow_id=workflow.id, business_key='1', original_name='one.txt',
            upload_name='one.txt', remote_file_id='uploaded', folder_id='folder', mapping_targets=['a'])
        db.add(file); db.flush()
        document = Document(instance_id='rf', dataset_id='a', document_id='one', file_id=file.id, ready_to_parse=True)
        db.add(document)
        run = Run(kind='WORKFLOW', instance_id='rf', workflow_id=workflow.id, config_snapshot={'steps': ['download', 'upload', 'map', 'metadata'],
            'source': {'type': 'sql', 'connection_id': 'source', 'sql': 'SELECT * FROM source',
                'mapping': {'business_key': 'id', 'file_name': 'name', 'file_url': 'url', 'updated_at': 'updated', 'metadata': {'title': 'title'}}},
            'folder': {'mode': 'existing', 'folder_id': 'folder'}, 'dataset_ids': ['a']})
        db.add(run); db.commit()
        process_run(db, run, settings)
        old = db.scalars(select(Operation).where(Operation.run_id == run.id, Operation.step == 'metadata')).one()
        download = db.scalars(select(Operation).where(Operation.run_id == run.id, Operation.step == 'download')).one()
        assert run.status == 'FAILED' and workflow.cursor == cursor1 and old.status == 'PENDING'
        original_snapshot = dict(old.input_data)
        retry = Operation(run_id=run.id, file_id=file.id, step='download', attempt=2, input_data=download.input_data)
        db.add(retry); db.flush()
        download.result = {**download.result, 'superseded_by': retry.id}; run.status = 'QUEUED'; db.commit()
        monkeypatch.setattr('app.integrations.sources.iter_source_rows', resumed_scan)
        process_run(db, run, settings)
        metadata_ops = db.scalars(select(Operation).where(Operation.run_id == run.id, Operation.step == 'metadata').order_by(Operation.attempt)).all()
        assert len(metadata_ops) == 2
        current = metadata_ops[1]
        assert old.input_data == original_snapshot and old.result['superseded_by'] == current.id
        assert old.status == 'PENDING' and not old.sent_at
        assert current.attempt == 2 and current.input_data['source_version'] == v2.isoformat()
        assert current.input_data['values'] == {'title': 'v2'} and current.status == 'SUCCEEDED'
        assert file.metadata_values == {'title': 'v2'} and workflow.cursor == cursor2
        assert document.metadata_version == v2.isoformat() and remote.metadata['one']['title'] == 'v2'
        assert run.status == 'SUCCEEDED' and len(remote.writes) == 1


def test_source_page_does_not_advance_past_unresolved_sent_metadata_attempt(store, monkeypatch):
    from datetime import datetime, timezone
    from app.executor import process_run
    from test_metadata import MetadataRemote
    settings, factory = store
    remote = MetadataRemote()
    bind_remote(monkeypatch, remote)
    v1, v2 = datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 2, tzinfo=timezone.utc)
    cursor1 = {'updated_at': {'type': 'datetime', 'value': v1.isoformat()}, 'business_key': 1}
    cursor2 = {'updated_at': {'type': 'datetime', 'value': v2.isoformat()}, 'business_key': 1}
    row = {'id': 1, 'name': 'one.txt', 'url': 'https://files.example/one', 'updated': v2, 'title': 'v2'}
    monkeypatch.setattr('app.integrations.sources.iter_source_rows', lambda *_args, **_kwargs: iter([([row], cursor2, cursor2)]))
    with factory() as db:
        db.add(Connection(id='source', type='postgresql', name='source', config={}, secrets_encrypted=''))
        workflow = Workflow(id='unknown-source-workflow', name='source', instance_id='rf', cursor=cursor1, config={})
        db.add(workflow); db.flush()
        file = File(id='unknown-source-file', instance_id='rf', workflow_id=workflow.id, business_key='1', original_name='one.txt',
            upload_name='one.txt', remote_file_id='uploaded', folder_id='folder', metadata_values={'title': 'v1'},
            source_values={'id': 1, 'title': 'v1'}, source_version=v1.isoformat())
        db.add(file); db.flush()
        document = Document(instance_id='rf', dataset_id='a', document_id='one', file_id=file.id, ready_to_parse=False)
        db.add(document); db.flush()
        run = Run(kind='WORKFLOW', instance_id='rf', workflow_id=workflow.id, config_snapshot={'steps': ['download', 'metadata'],
            'source': {'type': 'sql', 'connection_id': 'source', 'sql': 'SELECT * FROM source',
                'mapping': {'business_key': 'id', 'file_name': 'name', 'file_url': 'url', 'updated_at': 'updated', 'metadata': {'title': 'title'}}}})
        db.add(run); db.flush()
        old = Operation(run_id=run.id, file_id=file.id, document_ref_id=document.id, dataset_id='a', document_id='one',
            step='metadata', status='UNKNOWN', sent_at=now(), input_data={'values': {'title': 'v1'},
                'source_values': {'id': 1, 'title': 'v1'}, 'source_version': v1.isoformat(), 'metadata_source': 'workflow:' + workflow.id})
        db.add(old); db.commit()
        original_snapshot = dict(old.input_data)
        process_run(db, run, settings)
        db.refresh(file); db.refresh(workflow)
        assert workflow.cursor == cursor1 and file.metadata_values == {'title': 'v1'} and file.source_version == v1.isoformat()
        assert old.input_data == original_snapshot and old.status == 'UNKNOWN' and old.sent_at
        assert len(db.scalars(select(Operation).where(Operation.run_id == run.id, Operation.step == 'metadata')).all()) == 1
        assert not document.ready_to_parse and not remote.writes
        assert run.status == 'NEEDS_REVIEW'
