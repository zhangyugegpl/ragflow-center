from copy import deepcopy

import pytest
from sqlalchemy import select

from app.models import Document, File, Operation, Run, now
from app.integrations.downloads import stable_upload_name
from test_metadata import MetadataRemote, preview_run
from test_worker import Remote, bind_remote, doc, store

STABLE_NAME = stable_upload_name('body.txt', 'body')


def automatic_upload(db, settings, steps=None):
    settings.data_dir.joinpath('body.txt').write_bytes(b'body')
    file = File(id='body', instance_id='rf', original_name='body.txt', upload_name=STABLE_NAME,
                local_path='body.txt', receive_status='RECEIVED', size_bytes=4)
    run = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={'execution_mode': 'automatic',
        'steps': steps or ['upload'], 'source': {'type': 'local_files'},
        'folder': {'mode': 'existing', 'folder_id': 'folder', 'filename_unique': True}, 'dataset_ids': ['a']},
        input_snapshot={'file_ids': ['body']})
    db.add_all([file, run]); db.commit()
    return file, run


def test_automatic_upload_timeout_recovers_same_run_and_continues_mapping(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote(docs={'a': [doc('mapped')]})
    def lost_upload(folder, files):
        remote.uploads.extend(files)
        remote.remote_files = [{'id': 'uploaded', 'name': STABLE_NAME, 'size_bytes': 4,
            'association_verified': True, 'associations': [{'dataset_id': 'a', 'document_id': 'mapped'}]}]
        raise TimeoutError('upload response lost')
    remote.upload = lost_upload
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file, run = automatic_upload(db, settings, ['upload', 'map', 'parse_ready'])
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED', run.error
        assert file.remote_file_id == 'uploaded'
        assert db.scalars(select(Document)).one().ready_to_parse
        assert len(remote.uploads) == 1 and not remote.conversions
        assert len(db.scalars(select(Run).where(Run.kind != 'PARSE_ROUND')).all()) == 1
        parsing = db.scalars(select(Run).where(Run.kind == 'PARSE_ROUND')).one()
        assert parsing.config_snapshot['dataset_ids'] == ['a'] and parsing.status == 'QUEUED'


def test_automatic_unresolved_write_finishes_failure_after_bounded_readbacks(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote()
    reads = []
    def missing(folder):
        reads.append(folder)
        return iter(())
    remote.iter_files = missing
    remote.upload = lambda *_: (_ for _ in ()).throw(TimeoutError('response lost'))
    bind_remote(monkeypatch, remote)
    with factory() as db:
        _, run = automatic_upload(db, settings)
        process_run(db, run, settings)
        op = db.scalars(select(Operation)).one()
        assert run.status == 'FAILED' and op.status == 'FAILED'
        assert op.error['code'] == 'AUTOMATIC_RECOVERY_EXHAUSTED'
        assert len(reads) == 3 and op.result['write_uncertain'] is True


def test_automatic_mapping_partial_keeps_documents_without_reconverting(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote(docs={'a': [doc('mapped')]}, files=[{'id': 'uploaded', 'name': STABLE_NAME,
        'size_bytes': 4, 'association_verified': True, 'associations': []}])
    def partial(file_id, datasets, folder_id, file_name=None):
        remote.conversions.append((file_id, datasets))
        remote.remote_files[0]['associations'] = [{'dataset_id': 'a', 'document_id': 'mapped'}]
    remote.convert = partial
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file, run = automatic_upload(db, settings, ['map', 'parse_ready'])
        file.remote_file_id, file.folder_id = 'uploaded', 'folder'
        run.config_snapshot = {**run.config_snapshot, 'dataset_ids': ['a', 'b']}; db.commit()
        process_run(db, run, settings)
        op = db.scalar(select(Operation).where(Operation.step == 'map', Operation.document_ref_id.is_(None)))
        assert run.status == 'PARTIAL_FAILED' and op.status == 'FAILED'
        assert db.scalars(select(Document)).one().ready_to_parse
        run.input_snapshot = {**run.input_snapshot, 'retry_operation_ids': [op.id]}
        run.status = 'QUEUED'; db.commit(); process_run(db, run, settings)
        assert len(remote.conversions) == 1
        assert len(db.scalars(select(Document)).all()) == 1
        assert run.status == 'PARTIAL_FAILED'


def test_retry_reuses_selected_operation_and_leaves_other_pending_files_untouched(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file, run = automatic_upload(db, settings)
        other = File(id='other', instance_id='rf', original_name='other.txt', upload_name='other.txt',
            local_path='body.txt', receive_status='RECEIVED', size_bytes=4)
        db.add(other); db.flush()
        chosen = Operation(run_id=run.id, file_id=file.id, step='upload', status='FAILED')
        untouched = Operation(run_id=run.id, file_id=other.id, step='upload', status='PENDING')
        db.add_all([chosen, untouched]); db.flush()
        window = {'start_at': '2026-01-01', 'end_at': '2026-01-02'}
        run.input_snapshot = {'file_ids': [file.id, other.id], 'retry_operation_ids': [chosen.id], 'incremental_window': window}
        db.commit(); process_run(db, run, settings)
        assert chosen.status == 'SUCCEEDED' and chosen.attempt == 2
        assert untouched.status == 'PENDING' and other.remote_file_id is None
        assert len(remote.uploads) == 1 and len(db.scalars(select(Operation)).all()) == 2
        assert run.input_snapshot['incremental_window'] == window
        assert 'retry_operation_ids' not in run.input_snapshot


def test_automatic_restart_queues_uncertain_write_while_legacy_requires_review(store):
    from app.worker import recover_interrupted
    _, factory = store
    with factory() as db:
        automatic = Run(kind='WORKFLOW', instance_id='rf', status='RUNNING', config_snapshot={'execution_mode': 'automatic'})
        legacy = Run(kind='WORKFLOW', instance_id='rf', status='RUNNING')
        db.add_all([automatic, legacy]); db.flush()
        db.add_all([Operation(run_id=run.id, step='upload', status='RUNNING', sent_at=now()) for run in [automatic, legacy]])
        db.commit(); recover_interrupted(db)
        assert automatic.status == 'QUEUED' and legacy.status == 'NEEDS_REVIEW'
        assert all(op.status == 'UNKNOWN' for op in db.scalars(select(Operation)))


@pytest.mark.parametrize('kind', ['METADATA', 'WORKFLOW'])
def test_automatic_metadata_previews_and_executes_without_confirmation(store, monkeypatch, kind):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = preview_run(db, [{'id': 'one', 'value': 0}])
        run.kind = kind
        run.config_snapshot = {**run.config_snapshot, 'execution_mode': 'automatic',
            'source': {'type': 'metadata_sql', 'connection_id': 'source', 'sql': 'SELECT 1'}}
        db.commit(); process_run(db, run, settings)
        assert run.status == 'SUCCEEDED', run.error
        assert remote.metadata['one']['number'] == 0
        assert len(remote.writes) == 1


def test_existing_metadata_unconfirmed_old_values_require_a_decision_after_read_budget(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote(metadata={}, verified=False)
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = preview_run(db, [{'id': 'one', 'value': 0}])
        run.config_snapshot = {**run.config_snapshot, 'execution_mode': 'automatic'}
        db.commit(); process_run(db, run, settings)
        assert run.status == 'NEEDS_REVIEW'
        op = db.scalars(select(Operation)).one()
        assert op.error['code'] == 'OLD_METADATA_UNCONFIRMED'
        assert op.result['requires_metadata_overwrite'] is True
        assert not remote.writes


def test_automatic_metadata_lost_response_is_read_back_without_duplicate_write(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote()
    def lost(dataset, document, values):
        remote.writes.append((dataset, document, deepcopy(values)))
        remote.metadata[document] = dict(values)
        raise TimeoutError('lost write response')
    remote.update_metadata = lost
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = preview_run(db, [{'id': 'one', 'value': 0}])
        run.config_snapshot = {**run.config_snapshot, 'execution_mode': 'automatic'}
        db.commit(); process_run(db, run, settings)
        assert run.status == 'SUCCEEDED'
        assert db.scalars(select(Document)).one().ready_to_parse
        assert len(remote.writes) == 1


def test_automatic_preflight_read_failure_is_unsent_and_retry_can_upload(store, monkeypatch):
    from app.core import AppError
    from app.executor import process_run
    settings, factory = store
    class CheckedRemote(Remote):
        before_write = None
        unavailable = True
        def upload(self, folder, files):
            if self.unavailable:
                raise AppError('REMOTE_QUERY_INCOMPLETE', 'folder read failed before upload')
            self.before_write()
            return super().upload(folder, files)
    remote = CheckedRemote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        _, run = automatic_upload(db, settings)
        process_run(db, run, settings)
        op = db.scalars(select(Operation)).one()
        assert run.status == 'FAILED' and op.status == 'FAILED' and op.sent_at is None
        remote.unavailable = False
        run.input_snapshot = {**run.input_snapshot, 'retry_operation_ids': [op.id]}
        run.status = 'QUEUED'; db.commit(); process_run(db, run, settings)
        assert run.status == 'SUCCEEDED' and op.sent_at


def test_retry_unknown_upload_reads_back_then_runs_downstream_without_resending(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote(docs={'a': [doc('mapped')]}, files=[{'id': 'uploaded', 'name': STABLE_NAME,
        'size_bytes': 4, 'association_verified': True, 'associations': [{'dataset_id': 'a', 'document_id': 'mapped'}]}])
    remote.upload = lambda *_: pytest.fail('uncertain upload must only be read back')
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file, run = automatic_upload(db, settings, ['upload', 'map', 'parse_ready'])
        op = Operation(run_id=run.id, file_id=file.id, step='upload', status='UNKNOWN', sent_at=now(),
            input_data={'folder_id': 'folder'})
        db.add(op); db.flush()
        run.input_snapshot = {**run.input_snapshot, 'retry_operation_ids': [op.id]}
        db.commit(); process_run(db, run, settings)
        assert run.status == 'SUCCEEDED'
        assert file.remote_file_id == 'uploaded' and db.scalars(select(Document)).one().ready_to_parse
        assert not remote.conversions


def test_retry_metadata_preview_read_failure_revalidates_only_saved_failed_row(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote(verified=False)
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = preview_run(db, [{'id': 'one', 'value': 0}])
        run.config_snapshot = {**run.config_snapshot, 'execution_mode': 'automatic'}
        db.commit(); process_run(db, run, settings)
        op = db.scalars(select(Operation)).one()
        assert op.status == 'UNKNOWN' and op.result['requires_metadata_overwrite'] is True
        remote.verified = True
        run.input_snapshot = {**run.input_snapshot, 'retry_operation_ids': [op.id], 'rows': [{'id': 'one', 'value': 99}]}
        run.status = 'QUEUED'; db.commit(); process_run(db, run, settings)
        assert run.status == 'SUCCEEDED'
        assert remote.metadata['one']['number'] == 0
        assert len(db.scalars(select(Operation)).all()) == 1


def test_automatic_folder_response_loss_continues_upload_in_same_run(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote()
    remote.create_folder = lambda *_: (_ for _ in ()).throw(TimeoutError('folder response lost'))
    remote.folders = lambda **_: {'items': [{'id': 'created', 'name': actual_names[0]}], 'has_more': False}
    actual_names = []
    def lost_folder(name):
        actual_names.append(name)
        raise TimeoutError('folder response lost')
    remote.create_folder = lost_folder
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file, run = automatic_upload(db, settings)
        run.config_snapshot = {**run.config_snapshot, 'folder': {'mode': 'create', 'name': 'new folder'}}
        db.commit(); process_run(db, run, settings)
        assert run.status == 'SUCCEEDED' and file.folder_id == 'created'
        assert len(remote.uploads) == 1


def test_automatic_upload_continues_later_batches_after_recovering_first_batch(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote()
    def upload(folder, files):
        result = Remote.upload(remote, folder, files)
        remote.remote_files.extend(result)
        if len(remote.uploads) == 10:
            raise TimeoutError('first batch response lost')
        return result
    remote.upload = upload
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file, run = automatic_upload(db, settings)
        extras = [File(id=f'body-{i}', instance_id='rf', original_name=f'{i}.txt', upload_name=f'{i}.txt',
            local_path='body.txt', receive_status='RECEIVED', size_bytes=4) for i in range(10)]
        db.add_all(extras)
        run.input_snapshot = {'file_ids': [file.id] + [extra.id for extra in extras]}
        db.commit(); process_run(db, run, settings)
        assert run.status == 'SUCCEEDED'
        assert len(remote.uploads) == 11
        assert all(item.remote_file_id for item in [file] + extras)


def test_automatic_existing_association_requires_verified_documents(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote(files=[{'id': 'uploaded', 'name': STABLE_NAME, 'size_bytes': 4,
        'association_verified': True, 'associations': [{'dataset_id': 'a', 'document_id': 'missing'}]}])
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file, run = automatic_upload(db, settings, ['map'])
        file.remote_file_id, file.folder_id = 'uploaded', 'folder'
        db.commit(); process_run(db, run, settings)
        assert run.status == 'FAILED' and not remote.conversions
        assert db.scalars(select(Operation)).one().error['code'] == 'ASSOCIATION_UNVERIFIED'


def test_retry_unsent_folder_creation_continues_its_waiting_files(store, monkeypatch):
    from app.core import AppError
    from app.executor import process_run
    settings, factory = store
    class FolderRemote(Remote):
        before_write = None
        available = False
        def create_folder(self, name):
            if not self.available:
                raise AppError('REMOTE_QUERY_INCOMPLETE', 'folder preflight unavailable')
            self.before_write()
            return {'id': 'created'}
        def upload(self, folder, files):
            self.before_write()
            return super().upload(folder, files)
    remote = FolderRemote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file, run = automatic_upload(db, settings)
        run.config_snapshot = {**run.config_snapshot, 'folder': {'mode': 'create', 'name': 'folder'}}
        db.commit(); process_run(db, run, settings)
        op = db.scalars(select(Operation)).one()
        assert run.status == 'FAILED' and op.sent_at is None
        run.input_snapshot = {**run.input_snapshot, 'retry_operation_ids': [op.id]}
        run.status, remote.available = 'QUEUED', True
        db.commit(); process_run(db, run, settings)
        assert run.status == 'SUCCEEDED' and file.folder_id == 'created'
        assert len(remote.uploads) == 1


@pytest.mark.parametrize('step', ['upload', 'map'])
def test_new_run_cannot_replay_previous_unresolved_file_write(store, monkeypatch, step):
    from app.executor import process_run
    settings, factory = store
    remote = Remote(files=[{'id': 'uploaded', 'name': STABLE_NAME, 'size_bytes': 4,
        'association_verified': True, 'associations': []}])
    writes = []
    def lost(*args):
        writes.append(args)
        raise TimeoutError('receipt lost without a verifiable result')
    if step == 'upload':
        remote.upload = lost; remote.remote_files = []
    else:
        remote.convert = lost
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file, first = automatic_upload(db, settings, [step])
        if step == 'map':
            file.remote_file_id, file.folder_id = 'uploaded', 'folder'
        db.commit(); process_run(db, first, settings)
        old = db.scalars(select(Operation)).one()
        assert old.status == 'FAILED' and old.result['write_uncertain']
        second = Run(kind='WORKFLOW', instance_id='rf', config_snapshot=deepcopy(first.config_snapshot),
            input_snapshot={'file_ids': [file.id]})
        db.add(second); db.commit(); process_run(db, second, settings)
        current = db.scalar(select(Operation).where(Operation.run_id == second.id))
        assert len(writes) == 1
        assert second.status == 'FAILED' and current.error['code'] == 'PREVIOUS_WRITE_UNRESOLVED'
        assert current.sent_at is None


def test_new_run_reads_back_previous_upload_before_reusing_its_receipt(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote()
    remote.upload = lambda *_: (_ for _ in ()).throw(TimeoutError('lost'))
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file, first = automatic_upload(db, settings)
        process_run(db, first, settings)
        old = db.scalars(select(Operation)).one()
        remote.remote_files = [{'id': 'late-upload', 'name': STABLE_NAME, 'size_bytes': 4,
            'association_verified': True, 'associations': []}]
        remote.upload = lambda *_: pytest.fail('late upload receipt must be reused')
        second = Run(kind='WORKFLOW', instance_id='rf', config_snapshot=deepcopy(first.config_snapshot),
            input_snapshot={'file_ids': [file.id]})
        db.add(second); db.commit(); process_run(db, second, settings)
        assert second.status == 'SUCCEEDED' and file.remote_file_id == 'late-upload'
        assert old.status == 'SUCCEEDED' and old.result['write_uncertain'] is False


def test_new_metadata_run_cannot_overwrite_while_previous_write_is_unresolved(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote()
    def lost(dataset, document, values):
        remote.writes.append((dataset, document, deepcopy(values)))
        raise TimeoutError('old request may still be in flight')
    remote.update_metadata = lost
    bind_remote(monkeypatch, remote)
    with factory() as db:
        first = preview_run(db, [{'id': 'one', 'value': 0}])
        first.config_snapshot = {**first.config_snapshot, 'execution_mode': 'automatic'}
        db.commit(); process_run(db, first, settings)
        old = db.scalar(select(Operation).where(Operation.run_id == first.id))
        assert old.result['write_uncertain']
        remote.update_metadata = lambda dataset, document, values: MetadataRemote.update_metadata(remote, dataset, document, values)
        second = preview_run(db, [{'id': 'one', 'value': 2}])
        second.config_snapshot = {**second.config_snapshot, 'execution_mode': 'automatic'}
        db.commit(); process_run(db, second, settings)
        current = db.scalar(select(Operation).where(Operation.run_id == second.id))
        assert len(remote.writes) == 1 and remote.metadata['one']['number'] == 10
        assert second.status == 'FAILED' and current.error['code'] == 'PREVIOUS_WRITE_UNRESOLVED'
        assert current.sent_at is None


def test_automatic_folder_timeout_never_reuses_historical_same_name_folder(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote()
    requested = []
    def lost(name):
        requested.append(name)
        raise TimeoutError('create folder response lost')
    remote.create_folder = lost
    remote.folders = lambda **_: {'items': [{'id': 'historical-folder', 'name': 'shared name'}], 'has_more': False}
    bind_remote(monkeypatch, remote)
    with factory() as db:
        file, run = automatic_upload(db, settings)
        run.config_snapshot = {**run.config_snapshot, 'folder': {'mode': 'create', 'name': 'shared name'}}
        db.commit(); process_run(db, run, settings)
        assert not remote.uploads and file.folder_id is None and run.status == 'FAILED'
        op = db.scalars(select(Operation)).one()
        assert requested == [op.input_data['name']]
        assert run.id in requested[0] and requested[0] != 'shared name'


def test_retry_duplicate_follows_recovered_owner_without_its_own_write_readback(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote()
    def lost(dataset, document, values):
        remote.writes.append((dataset, document, deepcopy(values)))
        raise TimeoutError('owner response lost')
    remote.update_metadata = lost
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = preview_run(db, [{'id': 'one', 'value': 0}, {'id': 'one', 'value': 0}])
        run.config_snapshot = {**run.config_snapshot, 'execution_mode': 'automatic'}
        db.commit(); process_run(db, run, settings)
        ops = list(db.scalars(select(Operation).where(Operation.run_id == run.id)))
        owner = next(op for op in ops if not op.result.get('duplicate_of'))
        duplicate = next(op for op in ops if op.result.get('duplicate_of'))
        assert owner.status == duplicate.status == 'FAILED'
        assert owner.result['write_uncertain'] is True
        assert not owner.result.get('requires_metadata_overwrite') and run.status == 'FAILED'
        remote.metadata['one'] = {'kept': 'old', 'number': 0}
        run.input_snapshot = {**run.input_snapshot, 'retry_operation_ids': [duplicate.id, owner.id]}
        run.status = 'QUEUED'; db.commit(); process_run(db, run, settings)
        assert run.status == 'SUCCEEDED' and owner.status == duplicate.status == 'SUCCEEDED'
        assert len(remote.writes) == 1


def test_retry_duplicate_with_successful_owner_does_not_read_copied_write_intent(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = preview_run(db, [{'id': 'one', 'value': 0}, {'id': 'one', 'value': 0}])
        run.config_snapshot = {**run.config_snapshot, 'execution_mode': 'automatic'}
        db.commit(); process_run(db, run, settings)
        ops = list(db.scalars(select(Operation).where(Operation.run_id == run.id)))
        owner = next(op for op in ops if not op.result.get('duplicate_of'))
        duplicate = next(op for op in ops if op.result.get('duplicate_of'))
        duplicate.status, duplicate.sent_at = 'FAILED', owner.sent_at
        run.input_snapshot = {**run.input_snapshot, 'retry_operation_ids': [duplicate.id]}
        run.status = 'QUEUED'; db.commit(); process_run(db, run, settings)
        assert run.status == 'SUCCEEDED' and duplicate.status == 'SUCCEEDED'
        assert len(remote.writes) == 1


@pytest.mark.parametrize('current_version,read_error,expected_error', [
    ('2026-01-01T00:00:00+00:00', False, 'STALE_SOURCE_VERSION'),
    ('2026-01-03T00:00:00+00:00', True, 'TARGET_NOT_FOUND'),
])
def test_previous_metadata_readback_precedes_version_check_and_revokes_readiness(
        store, current_version, read_error, expected_error):
    from app.core import AppError
    from app.metadata import update_operation
    _, factory = store
    remote = MetadataRemote(metadata={'kept': 'old', 'number': 2})
    if read_error:
        remote.get_document = lambda *_: (_ for _ in ()).throw(AppError('TARGET_NOT_FOUND', 'current preflight failed'))
    with factory() as db:
        previous_run = Run(kind='METADATA', instance_id='rf', status='FAILED', config_snapshot={'execution_mode': 'automatic'})
        current_run = Run(kind='METADATA', instance_id='rf', config_snapshot={'execution_mode': 'automatic'})
        local = Document(instance_id='rf', dataset_id='a', document_id='one', ready_to_parse=True,
            metadata_source='same-source', metadata_version='2025-12-31T00:00:00+00:00')
        db.add_all([previous_run, current_run, local]); db.flush()
        previous = Operation(run_id=previous_run.id, document_ref_id=local.id, dataset_id='a', document_id='one',
            step='metadata', status='FAILED', sent_at=now(), result={'write_uncertain': True},
            input_data={'values': {'number': 2}, 'merged_metadata': {'kept': 'old', 'number': 2},
                'metadata_source': 'same-source', 'source_version': '2026-01-02T00:00:00+00:00'})
        current = Operation(run_id=current_run.id, document_ref_id=local.id, dataset_id='a', document_id='one',
            step='metadata', input_data={'values': {'number': 0}, 'metadata_source': 'same-source',
                'source_version': current_version})
        db.add_all([previous, current]); db.commit()
        update_operation(db, current, remote)
        assert current.status == 'FAILED' and current.error['code'] == expected_error
        assert previous.status == 'SUCCEEDED' and local.metadata_version == '2026-01-02T00:00:00+00:00'
        assert not remote.writes and remote.metadata['one']['number'] == 2
        db.refresh(local)
        assert local.ready_to_parse is False
