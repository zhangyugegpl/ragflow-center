from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core import AppError, as_utc
from app.models import Connection, File, Operation, Run, Workflow
from test_worker import Remote, bind_remote, store
from test_api import PREFIX, client, connection, login


INITIAL = '2026-10-01T00:00:00+08:00'
FIRST = datetime(2026, 10, 2, tzinfo=timezone.utc)
SECOND = FIRST + timedelta(days=1)


def source_config(connection_id='source'):
    return {'type': 'sql', 'connection_id': connection_id,
            'sql': 'SELECT id, filename, url, updated FROM docs WHERE updated >= :last_run_time',
            'time_parameter': 'last_run_time', 'parameters': {'last_run_time': INITIAL},
            'timezone': 'Asia/Shanghai', 'mapping': {'business_key': 'id', 'file_name': 'filename',
                'file_url': 'url', 'updated_at': 'updated'}}


def setup_run(db, started=FIRST, cursor=None, override=None):
    source = Connection(id='source', type='mysql', name='source', config={})
    workflow = Workflow(id='timed', name='timed', instance_id='rf',
                        config={'steps': ['download'], 'source': source_config()}, cursor=cursor)
    db.add_all([source, workflow]); db.flush()
    run = Run(kind='WORKFLOW', instance_id='rf', workflow_id=workflow.id,
              config_snapshot=deepcopy(workflow.config), started_at=started,
              input_snapshot={'start_at_override': override} if override else {})
    db.add(run); db.commit()
    return workflow, run


def empty_rows(calls):
    def scan(_connection, source, **options):
        calls.append((deepcopy(source), deepcopy(options)))
        return iter([])
    return scan


def test_first_and_second_empty_runs_advance_to_successful_start_time(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    calls = []
    monkeypatch.setattr('app.integrations.sources.iter_source_rows', empty_rows(calls))
    with factory() as db:
        workflow, run = setup_run(db)
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED'
        window = run.input_snapshot['incremental_window']
        assert as_utc(datetime.fromisoformat(window['start_at'])) == datetime.fromisoformat(INITIAL)
        assert datetime.fromisoformat(window['end_at']) == FIRST
        assert window['parameter'] == 'last_run_time'
        assert workflow.cursor == {'last_run_at': FIRST.isoformat()}
        assert run.config_snapshot['source']['parameters']['last_run_time'] == INITIAL
        second = Run(kind='WORKFLOW', instance_id='rf', workflow_id=workflow.id,
                     config_snapshot=deepcopy(workflow.config), started_at=SECOND)
        db.add(second); db.commit()
        process_run(db, second, settings)
        assert second.status == 'SUCCEEDED'
        assert datetime.fromisoformat(second.input_snapshot['incremental_window']['start_at']) == FIRST
        assert workflow.cursor == {'last_run_at': SECOND.isoformat()}
        assert calls[1][1]['window'] == second.input_snapshot['incremental_window']


def test_scan_failure_keeps_watermark_and_resume_reuses_window_and_page(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    row = {'id': 1, 'filename': 'a.txt', 'url': 'https://files.test/a',
           'updated': FIRST - timedelta(hours=1)}
    cursor = {'updated_at': {'type': 'datetime', 'value': row['updated'].isoformat()}, 'business_key': 1}
    calls = []
    def broken(_connection, _source, **options):
        calls.append(deepcopy(options))
        yield [row], cursor, {}
        raise AppError('SOURCE_TIMEOUT', 'scan interrupted')
    monkeypatch.setattr('app.integrations.sources.iter_source_rows', broken)
    with factory() as db:
        workflow, run = setup_run(db)
        process_run(db, run, settings)
        assert run.status == 'FAILED' and workflow.cursor is None
        assert run.result['source_page_cursor'] == cursor
        failed_scan = db.scalar(select(Operation).where(Operation.run_id == run.id,
            Operation.file_id.is_(None), Operation.step == 'download'))
        assert failed_scan.status == 'FAILED' and failed_scan.input_data['source_scan'] is True
        frozen = deepcopy(run.input_snapshot['incremental_window'])
        monkeypatch.setattr('app.integrations.sources.iter_source_rows', empty_rows(calls))
        monkeypatch.setattr('app.executor.download_file', lambda *args: {'size_bytes': 1, 'checksum': 'test'})
        run.status = 'QUEUED'; db.commit()
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED'
        assert run.input_snapshot['incremental_window'] == frozen
        assert calls[-1][1]['cursor'] == cursor
        assert workflow.cursor == {'last_run_at': FIRST.isoformat()}


def test_partial_download_failure_does_not_advance_until_original_run_succeeds(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    row = {'id': 1, 'filename': 'a.txt', 'url': 'https://files.test/a', 'updated': FIRST - timedelta(hours=1)}
    page = {'updated_at': {'type': 'datetime', 'value': row['updated'].isoformat()}, 'business_key': 1}
    monkeypatch.setattr('app.integrations.sources.iter_source_rows', lambda *args, **kw: iter([([row], page, {})]))
    def fail(*args):
        raise AppError('DOWNLOAD_FAILED', 'offline')
    monkeypatch.setattr('app.executor.download_file', fail)
    with factory() as db:
        workflow, run = setup_run(db)
        process_run(db, run, settings)
        assert run.status in {'PARTIAL_FAILED', 'FAILED'} and workflow.cursor is None
        assert run.result['source_scan_complete'] is True
        frozen = deepcopy(run.input_snapshot['incremental_window'])
        op = db.scalar(select(Operation).where(Operation.run_id == run.id, Operation.file_id.is_not(None)))
        op.status, run.status = 'PENDING', 'QUEUED'; db.commit()
        monkeypatch.setattr('app.executor.download_file', lambda *args: {'size_bytes': 1, 'checksum': 'test'})
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED' and workflow.cursor == {'last_run_at': FIRST.isoformat()}
        assert run.input_snapshot['incremental_window'] == frozen


def test_old_run_finishing_later_never_rewinds_newer_watermark(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    monkeypatch.setattr('app.integrations.sources.iter_source_rows', lambda *args, **kw: iter([]))
    with factory() as db:
        workflow, run = setup_run(db)
        run.input_snapshot = {'incremental_window': {'start_at': INITIAL,
            'end_at': FIRST.isoformat(), 'parameter': 'last_run_time'}}
        run.result = {'source_scan_complete': True}
        workflow.cursor = {'last_run_at': SECOND.isoformat()}
        db.commit()
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED'
        assert workflow.cursor == {'last_run_at': SECOND.isoformat()}


def test_backfill_uses_its_own_lower_bound_without_advancing_normal_watermark(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    calls = []
    monkeypatch.setattr('app.integrations.sources.iter_source_rows', empty_rows(calls))
    with factory() as db:
        workflow, run = setup_run(db, started=SECOND, cursor={'last_run_at': FIRST.isoformat()}, override=INITIAL)
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED'
        assert datetime.fromisoformat(run.input_snapshot['incremental_window']['start_at']) == datetime.fromisoformat(INITIAL)
        assert workflow.cursor == {'last_run_at': FIRST.isoformat()}


def create_timed_workflow(client):
    instance = connection(client)
    source = client.post(PREFIX + '/connections', json={'name': 'source', 'type': 'mysql',
        'config': {'host': 'source.test', 'port': 3306, 'database': 'source', 'username': 'reader'},
        'secrets': {'password': 'test-source-password'}}).json()['id']
    return client.post(PREFIX + '/workflows', json={'name': 'timed', 'instance_id': instance,
                       'steps': ['download'], 'source': source_config(source)})


def test_api_accepts_time_parameter_without_duplicate_initial_time_and_locks_its_identity(client):
    login(client)
    response = create_timed_workflow(client)
    assert response.status_code == 201, response.text
    workflow = response.json()
    run = client.post(PREFIX + '/workflows/' + workflow['id'] + '/runs', json={},
                      headers={'Idempotency-Key': 'timed-run'})
    assert run.status_code == 202, run.text
    changed = {**workflow['source'], 'time_parameter': 'another', 'parameters': {'another': INITIAL}}
    response = client.patch(PREFIX + '/workflows/' + workflow['id'], json={'source': changed})
    assert response.status_code == 409 and response.json()['error']['code'] == 'WORKFLOW_IDENTITY_LOCKED'


def test_run_detail_exposes_only_the_incremental_time_window(client):
    login(client)
    instance = connection(client)
    window = {'start_at': INITIAL, 'end_at': FIRST.isoformat(), 'parameter': 'last_run_time'}
    with client.app.state.session_factory() as db:
        run = Run(kind='WORKFLOW', instance_id=instance, status='FAILED', input_snapshot={'incremental_window': window})
        db.add(run); db.commit(); identifier = run.id
    response = client.get(PREFIX + '/runs/' + identifier)
    assert response.status_code == 200
    assert response.json()['incremental_window'] == window


def test_source_scan_failure_is_recoverable_with_existing_operation_resume(client):
    login(client)
    response = create_timed_workflow(client)
    assert response.status_code == 201, response.text
    workflow = response.json()
    window = {'start_at': INITIAL, 'end_at': FIRST.isoformat(), 'parameter': 'last_run_time'}
    with client.app.state.session_factory() as db:
        run = Run(kind='WORKFLOW', instance_id=workflow['instance_id'], workflow_id=workflow['id'],
                  status='FAILED', config_snapshot={'steps': ['download'], 'source': workflow['source']},
                  input_snapshot={'incremental_window': window})
        db.add(run); db.flush()
        op = Operation(run_id=run.id, step='download', status='FAILED', input_data={'source_scan': True})
        db.add(op); db.commit(); identifier, operation_id = run.id, op.id
    response = client.post(PREFIX + f'/runs/{identifier}/resume', json={'operation_ids': [operation_id]},
                           headers={'Idempotency-Key': 'resume-scan'})
    assert response.status_code == 202, response.text
    assert client.get(PREFIX + '/runs/' + identifier).json()['incremental_window'] == window
