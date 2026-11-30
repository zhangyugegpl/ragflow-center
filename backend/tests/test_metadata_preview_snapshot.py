from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from app.core import AppError, as_utc
from app.models import Connection, Operation, now
from test_metadata import MetadataRemote, preview_run
from test_metadata_initial import metadata_api
from test_worker import store


def test_preview_rate_limit_has_a_real_finite_retry_after_deadline(store, metadata_api):
    from app.metadata import preview_metadata
    from app.stage_retry import _due
    settings, factory = store
    remote, _ = metadata_api
    def limited(*_):
        raise AppError('RAGFLOW_HTTP_ERROR', 'HTTP 429', 502, http_status=429, retry_after=17,
                       request_rejected=True, request_method='GET')
    remote.read_metadata = limited
    with factory() as db:
        run = preview_run(db, [{'id': 'doc', 'value': 0}])
        run.config_snapshot = {**run.config_snapshot, 'execution_mode': 'automatic', 'stage_retry_limit': 2}
        db.commit()
        before = now()
        preview_metadata(db, run, remote, settings)
        after = now()
        op = db.scalars(select(Operation).where(Operation.run_id == run.id)).one()
        due = _due(db, run, op)
        assert before + timedelta(seconds=17) <= due <= after + timedelta(seconds=17)
        assert op.error['http_status'] == 429 and op.error['retry_after'] == 17
        assert as_utc(datetime.fromisoformat(op.result['failure_at'])) <= after


def sql_preview(db, mapping=None):
    db.add(Connection(id='metadata-source', name='Read-only source', type='postgresql', config={}))
    run = preview_run(db, [], mapping)
    run.input_snapshot = {'phase': 'preview', 'source_type': 'sql'}
    run.config_snapshot = {**run.config_snapshot, 'execution_mode': 'automatic', 'stage_retry_limit': 2,
                           'source': {'type': 'metadata_sql', 'connection_id': 'metadata-source',
                                      'sql': 'SELECT frozen_input', 'parameters': {}}}
    db.commit()
    return run


def test_managed_source_failure_publishes_no_document_targets_and_preserves_scan_budget(store, monkeypatch):
    from app.metadata import preview_metadata
    settings, factory = store
    remote = MetadataRemote()
    reads = []
    original = remote.get_document
    remote.get_document = lambda *args: (reads.append(args), original(*args))[1]
    def interrupted(*_):
        yield {'id': 'one', 'value': 0, 'active': False, 'blank': None}
        raise AppError('SOURCE_TIMEOUT', 'source interrupted', 504)
    monkeypatch.setattr('app.integrations.sources.iter_metadata_rows', interrupted)
    with factory() as db:
        run = sql_preview(db)
        scan = Operation(run_id=run.id, step='metadata', status='RUNNING',
                         input_data={'source_scan': True}, result={'stage_retry': {'used': 1, 'limit': 2}})
        db.add(scan)
        db.commit()
        identifier = scan.id
        with pytest.raises(AppError, match='source interrupted'):
            preview_metadata(db, run, remote, settings)
        assert not reads
        assert db.get(Operation, identifier).result['stage_retry']['used'] == 1
        rows = [op for op in db.scalars(select(Operation).where(Operation.run_id == run.id))
                if not op.input_data.get('source_scan')]
        assert rows and all(op.document_ref_id is None and 'values' not in op.input_data for op in rows)
        assert not run.result.get('preview_source_complete')


def test_completed_source_snapshot_preserves_types_and_is_reused_without_sql(store, monkeypatch):
    from app.metadata import preview_metadata
    settings, factory = store
    remote = MetadataRemote()
    calls = []
    def records(*_):
        calls.append(True)
        yield {'id': 'one', 'number': Decimal('2'), 'stamp': datetime(2026, 1, 1, 8, 9, 10),
               'day': date(2026, 1, 1)}
    monkeypatch.setattr('app.integrations.sources.iter_metadata_rows', records)
    with factory() as db:
        run = sql_preview(db, {'locator': {'document_id': 'id'},
                               'metadata': {'number': 'number', 'stamp': 'stamp', 'day': 'day'}})
        preview_metadata(db, run, remote, settings)
        assert run.result.get('preview_source_complete') is True
        op = db.scalars(select(Operation).where(Operation.run_id == run.id)).one()
        assert op.input_data['values'] == {'number': 2, 'stamp': '2026-01-01T08:09:10+08:00', 'day': '2026-01-01'}
        frozen = dict(op.input_data['values'])
        preview_metadata(db, run, remote, settings)
        assert calls == [True] and op.input_data['values'] == frozen


def test_legacy_partial_preview_with_frozen_target_is_not_deleted_or_rescanned(store, monkeypatch):
    from app.metadata import preview_metadata
    from app.models import Document
    settings, factory = store
    remote = MetadataRemote()
    calls = []
    def changed(*_):
        calls.append(True)
        yield {'id': 'one', 'value': 999, 'active': False, 'blank': None}
    monkeypatch.setattr('app.integrations.sources.iter_metadata_rows', changed)
    with factory() as db:
        run = sql_preview(db)
        document = Document(instance_id='rf', dataset_id='a', document_id='one')
        db.add(document)
        db.flush()
        op = Operation(run_id=run.id, document_ref_id=document.id, dataset_id='a', document_id='one',
                       step='metadata', input_data={'preview': True, 'source_values': {'id': 'one', 'value': 0},
                                                    'values': {'number': 0}}, result={'row_number': 1})
        db.add(op)
        db.commit()
        identifier = op.id
        with pytest.raises(AppError) as caught:
            preview_metadata(db, run, remote, settings)
        assert caught.value.code == 'SOURCE_SNAPSHOT_INCOMPLETE'
        assert not calls and db.get(Operation, identifier).input_data['values'] == {'number': 0}


def test_source_scan_operation_is_not_a_document_preview_or_metadata_write(store, monkeypatch):
    from app.metadata import confirm_metadata_preview, execute_metadata, preview_metadata
    settings, factory = store
    remote = MetadataRemote()
    monkeypatch.setattr('app.integrations.sources.iter_metadata_rows',
                        lambda *_: iter([{'id': 'one', 'value': 0, 'active': False, 'blank': None}]))
    with factory() as db:
        run = sql_preview(db)
        scan = Operation(run_id=run.id, step='metadata', status='SUCCEEDED',
                         input_data={'source_scan': True}, result={'stage_retry': {'used': 1, 'limit': 2}})
        db.add(scan)
        db.commit()
        identifier = scan.id
        preview_metadata(db, run, remote, settings)
        assert db.get(Operation, identifier) is not None
        confirm_metadata_preview(db, run)
        execute_metadata(db, run, remote, settings, finalize=False)
        db.expire_all()
        preserved = db.get(Operation, identifier)
        assert preserved.status == 'SUCCEEDED' and preserved.result['stage_retry']['used'] == 1
        assert run.result['preview_summary']['total_rows'] == 1
        assert len(remote.writes) == 1


def test_completed_source_snapshot_resumes_after_process_interruption_without_requery(store, monkeypatch):
    from app.metadata import preview_metadata
    settings, factory = store
    remote = MetadataRemote()
    calls = []
    def records(*_):
        calls.append(True)
        yield {'id': 'one', 'value': Decimal('2'), 'active': False, 'blank': None}
    monkeypatch.setattr('app.integrations.sources.iter_metadata_rows', records)
    original = remote.get_document
    def interrupted(*_):
        raise KeyboardInterrupt('worker stopped after complete SQL snapshot')
    remote.get_document = interrupted
    with factory() as db:
        run = sql_preview(db)
        with pytest.raises(KeyboardInterrupt):
            preview_metadata(db, run, remote, settings)
        assert run.result.get('preview_source_complete') is True
        remote.get_document = original
        preview_metadata(db, run, remote, settings)
        op = db.scalars(select(Operation).where(Operation.run_id == run.id)).one()
        assert calls == [True] and op.input_data['values']['number'] == 2
        assert type(op.input_data['values']['number']) is int
        assert op.document_id == 'one' and run.result['preview_complete'] is True


def test_restart_after_frozen_preview_target_resumes_initial_read_without_changing_values(store, monkeypatch):
    from app.executor import process_run
    from app.models import Run
    from app.worker import recover_interrupted
    from test_worker import bind_remote
    settings, factory = store
    remote, calls = MetadataRemote(), []
    remote.before_read = None
    def records(*_):
        calls.append(True)
        yield {'id': 'one', 'value': Decimal('2'), 'active': False, 'blank': None}
    monkeypatch.setattr('app.integrations.sources.iter_metadata_rows', records)
    bind_remote(monkeypatch, remote)
    original_read = remote.read_metadata
    def interrupted(*_):
        remote.before_read()
        raise KeyboardInterrupt('worker stopped after frozen target and values were committed')
    remote.read_metadata = interrupted
    with factory() as db:
        run = sql_preview(db)
        identifier = run.id
        with pytest.raises(KeyboardInterrupt):
            process_run(db, run, settings)
        frozen = db.scalars(select(Operation).where(Operation.run_id == identifier,
                           Operation.document_ref_id.is_not(None))).one()
        assert frozen.status == 'PENDING' and frozen.error is None and not frozen.result['valid']
        operation_id, values = frozen.id, dict(frozen.input_data['values'])
    remote.read_metadata = original_read
    with factory() as db:
        recover_interrupted(db)
        run = db.get(Run, identifier)
        process_run(db, run, settings)
        frozen = db.get(Operation, operation_id)
        assert run.status == 'SUCCEEDED', run.error
        assert frozen.document_id == 'one' and frozen.input_data['values'] == values
        assert calls == [True] and frozen.result['stage_retry']['used'] == 0


def test_incomplete_unpositioned_snapshot_can_restart_without_losing_source_scan_audit(store, monkeypatch):
    from app.metadata import preview_metadata
    settings, factory = store
    remote = MetadataRemote()
    calls = []
    def records(*_):
        calls.append(True)
        yield {'id': 'one', 'value': 0, 'active': False, 'blank': None}
        if len(calls) == 1:
            raise AppError('SOURCE_TIMEOUT', 'read interrupted', 504)
    monkeypatch.setattr('app.integrations.sources.iter_metadata_rows', records)
    with factory() as db:
        run = sql_preview(db)
        scan = Operation(run_id=run.id, step='metadata', status='RUNNING', input_data={'source_scan': True},
                         result={'stage_retry': {'used': 1, 'limit': 2}})
        db.add(scan)
        db.commit()
        identifier = scan.id
        with pytest.raises(AppError):
            preview_metadata(db, run, remote, settings)
        preview_metadata(db, run, remote, settings)
        rows = list(db.scalars(select(Operation).where(Operation.run_id == run.id)))
        assert calls == [True, True] and len(rows) == 2
        assert db.get(Operation, identifier).result['stage_retry']['used'] == 1
        assert [op.document_id for op in rows if not op.input_data.get('source_scan')] == ['one']


def test_managed_csv_is_fully_validated_before_publishing_document_targets(store):
    from app.metadata import preview_metadata
    settings, factory = store
    remote = MetadataRemote()
    path = settings.data_dir / 'partial.csv'
    path.write_text('id,value\none,0\ntwo,1,extra\n', encoding='utf-8')
    reads = []
    original = remote.get_document
    remote.get_document = lambda *args: (reads.append(args), original(*args))[1]
    with factory() as db:
        run = preview_run(db, [], {'locator': {'document_id': 'id'}, 'metadata': {'number': 'value'}})
        run.config_snapshot = {**run.config_snapshot, 'stage_retry_limit': 2, 'execution_mode': 'automatic'}
        run.input_snapshot = {'phase': 'preview', 'source_type': 'csv', 'csv_path': 'partial.csv'}
        db.commit()
        with pytest.raises(AppError) as caught:
            preview_metadata(db, run, remote, settings)
        assert caught.value.code == 'INVALID_CSV' and not reads
        assert not run.result.get('preview_source_complete')


@pytest.mark.parametrize('readback_status', [200, 429])
def test_preview_http_reads_are_charged_to_the_document_not_the_source_scan(store, metadata_api, readback_status):
    from app.metadata import preview_metadata
    from app.stage_retry import _due, tracked_reads
    settings, factory = store
    remote, _ = metadata_api
    gets = []
    def respond(request):
        assert request.method == 'GET' and request.url.params['id'] == 'doc'
        gets.append(True)
        if len(gets) == 2 and readback_status == 429:
            return httpx.Response(429, headers={'Retry-After': '17'}, json={'code': 1})
        return httpx.Response(200, json={'code': 0, 'data': {'total': 1,
                              'docs': [{'id': 'doc', 'name': 'doc.txt', 'meta_fields': {}}]}})
    remote.client.close()
    remote.client = httpx.Client(transport=httpx.MockTransport(respond))
    with factory() as db:
        run = preview_run(db, [{'id': 'doc', 'value': 0}])
        run.config_snapshot = {**run.config_snapshot, 'execution_mode': 'automatic', 'stage_retry_limit': 2}
        scan = Operation(run_id=run.id, step='metadata', status='RUNNING', input_data={'source_scan': True})
        db.add(scan)
        db.commit()
        before = now()
        with tracked_reads(db, remote, scan):
            preview_metadata(db, run, remote, settings)
        op = next(item for item in db.scalars(select(Operation).where(Operation.run_id == run.id))
                  if not item.input_data.get('source_scan'))
        assert len(gets) == 2 and op.result.get('stage_retry', {}).get('reads') == 2
        assert scan.result.get('stage_retry', {}).get('reads', 0) == 0
        if readback_status == 429:
            due = _due(db, run, op)
            assert before + timedelta(seconds=17) <= due <= now() + timedelta(seconds=17)
        else:
            assert op.result['valid'] is True
