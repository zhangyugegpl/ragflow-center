from copy import deepcopy

from app.models import Operation, now
from test_metadata_initial import metadata_api
from test_metadata import MetadataRemote, preview_run
from test_metadata_overwrite import SQL_VALUES, metadata_operation
from test_worker import store


def test_restart_resumes_paid_reading_attempt_without_spending_another_budget(store, metadata_api):
    from app.stage_retry import run_stage
    _, factory = store
    remote, state = metadata_api
    state['old'] = deepcopy(SQL_VALUES)
    with factory() as db:
        run, file, _, op = metadata_operation(db)
        run.config_snapshot = {**run.config_snapshot, 'stage_retry_limit': 1}
        op.status, op.sent_at = 'UNKNOWN', now()
        op.input_data = {**op.input_data, 'merged_metadata': deepcopy(SQL_VALUES)}
        op.result = {'metadata_mode': 'initial', 'write_uncertain': True,
                     'stage_retry': {'cycle': 1, 'limit': 1, 'used': 1, 'reads': 0, 'writes': 1,
                                     'root_operation_id': op.id, 'phase': 'reading'}}
        db.commit()
        run_stage(db, run, 'metadata', [file], lambda _: None, remote)
        assert op.status == 'SUCCEEDED'
        assert len(state['puts']) == 0 and state['gets'] == 1
        assert op.result['stage_retry']['used'] == 1


def test_manual_retry_reads_shared_metadata_owner_once_not_once_per_duplicate_row(store, metadata_api):
    from app.automation import prepare_retry
    from app.metadata import execute_metadata
    from app.stage_retry import run_stage
    settings, factory = store
    remote, state = metadata_api
    state['old'] = deepcopy(SQL_VALUES)
    with factory() as db:
        run, file, document, owner = metadata_operation(db)
        run.config_snapshot = {**run.config_snapshot, 'stage_retry_limit': 0}
        owner.status, owner.sent_at = 'FAILED', now()
        owner.input_data = {**owner.input_data, 'merged_metadata': deepcopy(SQL_VALUES)}
        owner.result = {'metadata_mode': 'merge', 'write_uncertain': True}
        duplicate = Operation(run_id=run.id, file_id=file.id, document_ref_id=document.id,
                              dataset_id=document.dataset_id, document_id=document.document_id,
                              step='metadata', status='FAILED', sent_at=owner.sent_at,
                              input_data={'values': deepcopy(SQL_VALUES)}, result={'duplicate_of': owner.id})
        db.add(duplicate)
        db.flush()
        run.input_snapshot = {'retry_operation_ids': [owner.id, duplicate.id]}
        db.commit()
        prepare_retry(db, run, remote)
        run_stage(db, run, 'metadata', [file],
                  lambda _: execute_metadata(db, run, remote, settings, finalize=False), remote)
        assert state['gets'] == 1
        assert not state['puts']


def test_automatic_metadata_owner_recovery_also_completes_identical_duplicate_rows(store, monkeypatch):
    from sqlalchemy import select
    from app.core import AppError
    from app.executor import process_run
    from test_worker import bind_remote
    settings, factory = store
    remote = MetadataRemote()
    def applied_then_lost(dataset, document, values):
        remote.metadata[document] = dict(values)
        remote.writes.append((dataset, document, values))
        raise AppError('RAGFLOW_TIMEOUT', 'response lost', 504)
    remote.update_metadata = applied_then_lost
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = preview_run(db, [{'id': 'one', 'value': 0}, {'id': 'one', 'value': 0}])
        run.config_snapshot = {**run.config_snapshot, 'execution_mode': 'automatic', 'stage_retry_limit': 1}
        db.commit()
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED'
        current = [op for op in db.scalars(select(Operation).where(Operation.run_id == run.id))
                   if not op.result.get('superseded_by')]
        assert all(op.status == 'SUCCEEDED' for op in current)
        assert len(remote.writes) == 1


def test_preview_authentication_failure_remains_a_concrete_failure_not_an_overwrite_decision(store, metadata_api, monkeypatch):
    from sqlalchemy import select
    from app.core import AppError
    from app.executor import process_run
    from test_worker import bind_remote
    settings, factory = store
    remote, state = metadata_api
    state['old'] = {'keep': 'existing'}
    def denied(*_):
        raise AppError('RAGFLOW_HTTP_ERROR', 'HTTP 401', 502, http_status=401,
                       request_rejected=True, request_method='GET')
    remote.read_metadata = denied
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = preview_run(db, [{'id': 'doc', 'value': 0}])
        run.config_snapshot = {**run.config_snapshot, 'execution_mode': 'automatic', 'stage_retry_limit': 2}
        db.commit()
        process_run(db, run, settings)
        op = next(item for item in db.scalars(select(Operation).where(Operation.run_id == run.id))
                  if not item.input_data.get('source_scan'))
        assert run.status in {'FAILED', 'PARTIAL_FAILED'} and op.status == 'FAILED'
        assert op.error.get('http_status') == 401
        assert not op.result.get('requires_metadata_overwrite')
        assert not state['puts']
