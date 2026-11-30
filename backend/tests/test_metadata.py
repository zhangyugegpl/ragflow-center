import pytest
from sqlalchemy import select

from app.models import Document, Operation, Run
from test_worker import Remote, bind_remote, doc, store


class MetadataRemote(Remote):
    def __init__(self, metadata=None, verified=True, docs=None):
        super().__init__(docs=docs or {'a': [doc('one')]})
        self.metadata = {'one': metadata if metadata is not None else {'kept': 'old', 'number': 10}}
        self.verified = verified
        self.writes = []

    def read_metadata(self, dataset, document):
        return dict(self.metadata.get(document, {})), self.verified

    def update_metadata(self, dataset, document, values):
        self.writes.append((dataset, document, values))
        self.metadata[document] = dict(values)
        return {}

    def initialize_metadata(self, dataset, document, values):
        from app.core import AppError
        self.update_metadata(dataset, document, values)
        actual, verified = self.read_metadata(dataset, document)
        if not verified or any(key not in actual or type(value) is not type(actual[key])
                               or value != actual[key] for key, value in values.items()):
            raise AppError('METADATA_READBACK_MISMATCH', 'Initial metadata was not confirmed')
        return {'meta_fields': actual, 'verified': True, 'skipped': False}


def preview_run(db, rows, mapping=None):
    if mapping is None:
        rows = [{'active': None, 'blank': None, **row} for row in rows]
    run = Run(kind='METADATA', instance_id='rf', config_snapshot={'dataset_ids': ['a'],
        'mapping': mapping or {'locator': {'document_id': 'id'}, 'metadata': {'number': 'value', 'active': 'active', 'blank': 'blank'}}},
        input_snapshot={'phase': 'preview', 'source_type': 'sql', 'rows': rows,
                        'connection_id': 'source', 'sql': 'SELECT 1'})
    db.add(run); db.commit()
    return run


def test_preview_preserves_ready_and_execute_saved_rows_merges_zero_false(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        db.add(Document(instance_id='rf', dataset_id='a', document_id='one', ready_to_parse=True)); db.commit()
        run = preview_run(db, [{'id': 'one', 'value': 0, 'active': False, 'blank': '  '}])
        process_run(db, run, settings)
        assert run.status == 'AWAITING_CONFIRMATION'
        assert not remote.writes and db.scalars(select(Document)).one().ready_to_parse
        run.input_snapshot = {**run.input_snapshot, 'phase': 'execute', 'rows': [{'id': 'one', 'value': 99}]}
        run.status = 'QUEUED'; db.commit()
        process_run(db, run, settings)
        assert remote.metadata['one'] == {'kept': 'old', 'number': 0, 'active': False}
        assert db.scalars(select(Document)).one().ready_to_parse


@pytest.mark.parametrize('old,verified,code', [({'unsafe': ['a', 'b']}, True, 'UNSAFE_OLD_METADATA'), ({}, False, 'METADATA_UNVERIFIED')])
def test_unsafe_or_unverified_old_metadata_refuses_before_write(store, monkeypatch, old, verified, code):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote(metadata=old, verified=verified)
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = preview_run(db, [{'id': 'one', 'value': 0}])
        process_run(db, run, settings)
        op = db.scalars(select(Operation).where(Operation.step == 'metadata')).one()
        assert op.status == 'FAILED' and op.error['code'] == code
        assert not remote.writes


def test_duplicate_conflicts_reject_all_and_identical_rows_coalesce(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        conflict = preview_run(db, [{'id': 'one', 'value': 1}, {'id': 'one', 'value': 2}])
        process_run(db, conflict, settings)
        assert conflict.result['preview_summary']['target_count'] == 0
        assert all(op.error['code'] == 'DUPLICATE_TARGET_CONFLICT' for op in db.scalars(select(Operation).where(Operation.run_id == conflict.id)))
        same = preview_run(db, [{'id': 'one', 'value': 0}, {'id': 'one', 'value': 0}])
        process_run(db, same, settings)
        same.input_snapshot = {**same.input_snapshot, 'phase': 'execute'}; same.status = 'QUEUED'; db.commit()
        process_run(db, same, settings)
        assert len(remote.writes) == 1


def test_invalid_explicit_id_does_not_fallback_and_filename_ambiguous(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote(docs={'a': [doc('one'), {**doc('two'), 'name': 'one.txt'}]})
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = preview_run(db, [{'id': 'missing', 'name': 'one.txt', 'value': 1}],
            {'locator': {'document_id': 'id', 'file_name': 'name'}, 'metadata': {'number': 'value'}})
        process_run(db, run, settings)
        assert db.scalars(select(Operation).where(Operation.run_id == run.id)).one().error['code'] == 'INVALID_DOCUMENT_ID'
        run2 = preview_run(db, [{'name': 'one.txt', 'value': 1}],
            {'locator': {'file_name': 'name'}, 'metadata': {'number': 'value'}})
        process_run(db, run2, settings)
        assert db.scalars(select(Operation).where(Operation.run_id == run2.id)).one().error['code'] == 'AMBIGUOUS_NAME'


def test_stale_source_cannot_overwrite_and_timeout_revokes_ready(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = preview_run(db, [{'id': 'one', 'value': 0}])
        process_run(db, run, settings)
        target = db.scalars(select(Document)).one()
        op = db.scalars(select(Operation).where(Operation.run_id == run.id)).one()
        target.metadata_source = op.input_data['metadata_source']
        target.metadata_version = '2099-01-01T00:00:00+00:00'
        target.ready_to_parse = True
        run.input_snapshot = {**run.input_snapshot, 'phase': 'execute'}; run.status = 'QUEUED'; db.commit()
        process_run(db, run, settings)
        assert op.error['code'] == 'STALE_SOURCE_VERSION' and not remote.writes
        assert not target.ready_to_parse


def test_metadata_timeout_persists_intent_and_reconcile_is_read_only(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = preview_run(db, [{'id': 'one', 'value': 0}])
        process_run(db, run, settings)
        op = db.scalars(select(Operation).where(Operation.run_id == run.id)).one()
        target = db.get(Document, op.document_ref_id)
        def lost_response(dataset, document, values):
            with factory() as check:
                assert check.get(Operation, op.id).sent_at
                assert not check.get(Document, target.id).ready_to_parse
            remote.metadata[document] = dict(values)
            raise TimeoutError('lost after remote write')
        remote.update_metadata = lost_response
        run.input_snapshot = {**run.input_snapshot, 'phase': 'execute'}; run.status = 'QUEUED'; db.commit()
        process_run(db, run, settings)
        assert op.status == 'FAILED' and op.result['write_uncertain'] and not target.ready_to_parse
        reconcile = Run(kind='RECONCILE', instance_id='rf', input_snapshot={'operation_ids': [op.id], 'source_run_id': run.id})
        db.add(reconcile); db.commit()
        remote.update_metadata = lambda *_: pytest.fail('reconcile cannot write')
        process_run(db, reconcile, settings)
        assert op.status == 'SUCCEEDED' and target.ready_to_parse


def test_zero_and_false_duplicate_values_are_a_conflict(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = preview_run(db, [{'id': 'one', 'value': 0}, {'id': 'one', 'value': False}])
        process_run(db, run, settings)
        assert run.result['preview_summary']['target_count'] == 0
        assert all(op.error['code'] == 'DUPLICATE_TARGET_CONFLICT' for op in db.scalars(select(Operation).where(Operation.run_id == run.id)))


def test_csv_values_stay_text_and_full_scope_filename_is_ambiguous(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote(docs={'a': [doc('one')], 'b': [{**doc('two', 'b'), 'name': 'one.txt'}]})
    bind_remote(monkeypatch, remote)
    path = settings.data_dir / 'rows.csv'
    path.write_text('\ufeffid,active,value\none,false,0\n', encoding='utf-8')
    with factory() as db:
        run = Run(kind='METADATA', instance_id='rf', config_snapshot={'dataset_ids': ['a'],
            'mapping': {'locator': {'document_id': 'id'}, 'metadata': {'active': 'active', 'number': 'value'}}},
            input_snapshot={'phase': 'preview', 'source_type': 'csv', 'csv_path': 'rows.csv'})
        db.add(run); db.commit()
        process_run(db, run, settings)
        run.input_snapshot = {**run.input_snapshot, 'phase': 'execute'}; run.status = 'QUEUED'; db.commit()
        process_run(db, run, settings)
        assert remote.metadata['one']['active'] == 'false' and remote.metadata['one']['number'] == '0'
        other = preview_run(db, [{'name': 'one.txt', 'value': 2}],
            {'locator': {'file_name': 'name'}, 'metadata': {'number': 'value'}})
        other.config_snapshot = {**other.config_snapshot, 'dataset_ids': ['a', 'b']}; db.commit()
        process_run(db, other, settings)
        assert db.scalars(select(Operation).where(Operation.run_id == other.id)).one().error['code'] == 'AMBIGUOUS_NAME'


def test_preview_new_history_target_remains_eligible_until_confirmation(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = preview_run(db, [{'id': 'one', 'value': 0}])
        process_run(db, run, settings)
        assert db.scalars(select(Document)).one().ready_to_parse


def test_reconcile_coalesced_timeout_resolves_all_duplicate_rows(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = preview_run(db, [{'id': 'one', 'value': 0}, {'id': 'one', 'value': 0}])
        process_run(db, run, settings)
        owner = next(op for op in db.scalars(select(Operation).where(Operation.run_id == run.id)) if not op.result.get('duplicate_of'))
        def lost_response(dataset, document, values):
            remote.metadata[document] = dict(values)
            raise TimeoutError('lost response')
        remote.update_metadata = lost_response
        run.input_snapshot = {**run.input_snapshot, 'phase': 'execute'}; run.status = 'QUEUED'; db.commit()
        process_run(db, run, settings)
        assert run.status == 'FAILED'
        reconcile = Run(kind='RECONCILE', instance_id='rf', input_snapshot={'operation_ids': [owner.id], 'source_run_id': run.id})
        db.add(reconcile); db.commit()
        process_run(db, reconcile, settings)
        assert all(op.status == 'SUCCEEDED' for op in db.scalars(select(Operation).where(Operation.run_id == run.id)))
        assert run.status == 'SUCCEEDED'


def test_reconciling_old_equal_values_does_not_roll_back_newer_source_version(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = preview_run(db, [{'id': 'one', 'value': 0}])
        process_run(db, run, settings)
        owner = db.scalars(select(Operation).where(Operation.run_id == run.id)).one()
        target = db.get(Document, owner.document_ref_id)
        owner.status, owner.sent_at = 'UNKNOWN', run.created_at
        owner.input_data = {**owner.input_data, 'merged_metadata': {'kept': 'old', 'number': 0}}
        remote.metadata['one'] = {'kept': 'old', 'number': 0}
        target.metadata_source = owner.input_data['metadata_source']
        target.metadata_version, target.ready_to_parse = '2099-01-01T00:00:00+00:00', False
        run.status = 'NEEDS_REVIEW'; db.commit()
        reconcile = Run(kind='RECONCILE', instance_id='rf', input_snapshot={'operation_ids': [owner.id], 'source_run_id': run.id})
        db.add(reconcile); db.commit()
        process_run(db, reconcile, settings)
        assert target.metadata_version == '2099-01-01T00:00:00+00:00'
        assert not target.ready_to_parse


def test_rejected_preview_row_cannot_write_when_requeued_as_pending(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote(docs={'a': [doc('one'), doc('two')]})
    remote.metadata['two'] = {'kept': 'old'}
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = preview_run(db, [{'id': 'one', 'value': 1}, {'id': 'one', 'value': 2}, {'id': 'two', 'value': 3}])
        process_run(db, run, settings)
        run.input_snapshot = {**run.input_snapshot, 'phase': 'execute'}; run.status = 'QUEUED'; db.commit()
        process_run(db, run, settings)
        assert run.status == 'PARTIAL_FAILED' and len(remote.writes) == 1
        rejected = next(op for op in db.scalars(select(Operation).where(Operation.run_id == run.id)) if op.result.get('valid') is False)
        retry = Operation(run_id=run.id, file_id=rejected.file_id, document_ref_id=rejected.document_ref_id,
            dataset_id=rejected.dataset_id, document_id=rejected.document_id, step='metadata', attempt=2,
            input_data=rejected.input_data, result=rejected.result)
        db.add(retry); db.flush()
        rejected.result = {**rejected.result, 'superseded_by': retry.id}; run.status = 'QUEUED'; db.commit()
        process_run(db, run, settings)
        assert retry.status == 'FAILED' and not retry.sent_at
        assert len(remote.writes) == 1 and remote.metadata['one']['number'] == 10
