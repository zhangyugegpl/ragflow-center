from copy import deepcopy
import hashlib

import pytest
from sqlalchemy import func, select

from app.core import AppError
from app.models import File, Operation, Run
from test_api import PREFIX, client, connection, login
from test_run_watermark import FIRST, SECOND, setup_run
from test_worker import Remote, bind_remote, store


def optional_workflow(client, mapping=None, timed=False):
    instance = connection(client)
    source_id = client.post(PREFIX + '/connections', json={'name': 'optional source', 'type': 'mysql',
        'config': {'host': 'source.test', 'port': 3306, 'database': 'source', 'username': 'reader'},
        'secrets': {'password': 'test-password'}}).json()['id']
    source = {'type': 'sql', 'connection_id': source_id, 'sql': 'SELECT filename, url FROM docs',
              'parameters': {}, 'mapping': mapping or {'file_name': 'filename', 'file_url': 'url'}}
    if timed:
        source.update(sql='SELECT filename, url FROM docs WHERE changed >= :since',
                      time_parameter='since', parameters={'since': '2026-01-01 00:00:00'})
    return client.post(PREFIX + '/workflows', json={'name': 'optional mappings', 'instance_id': instance,
                                                  'steps': ['download'], 'source': source})


@pytest.mark.parametrize('timed', [False, True])
@pytest.mark.parametrize('optional', [{}, {'business_key': '', 'updated_at': ''}])
def test_api_only_requires_filename_and_url_mapping(client, timed, optional):
    login(client)
    response = optional_workflow(client, {'file_name': 'filename', 'file_url': 'url', **optional}, timed)
    assert response.status_code == 201, response.text


@pytest.mark.parametrize('missing', ['file_name', 'file_url'])
def test_api_still_requires_filename_and_url(client, missing):
    login(client)
    mapping = {'file_name': 'filename', 'file_url': 'url'}
    mapping[missing] = ''
    assert optional_workflow(client, mapping).status_code == 422


def test_url_fallback_identity_is_locked_after_first_run(client):
    login(client)
    response = optional_workflow(client)
    assert response.status_code == 201, response.text
    workflow = response.json()
    assert client.post(PREFIX + '/workflows/' + workflow['id'] + '/runs', json={},
                       headers={'Idempotency-Key': 'optional-run'}).status_code == 202
    source = deepcopy(workflow['source'])
    source['mapping']['file_url'] = 'other_url'
    response = client.patch(PREFIX + '/workflows/' + workflow['id'], json={'source': source})
    assert response.status_code == 409 and response.json()['error']['code'] == 'WORKFLOW_IDENTITY_LOCKED'


def test_full_query_rejects_backfill_without_time_parameter_or_column(client):
    login(client)
    response = optional_workflow(client)
    assert response.status_code == 201, response.text
    response = client.post(PREFIX + '/workflows/' + response.json()['id'] + '/runs',
        json={'start_at_override': '2026-01-01T00:00:00+08:00'},
        headers={'Idempotency-Key': 'invalid-full-scan-backfill'})
    assert response.status_code == 422


@pytest.mark.parametrize('timed', [False, True])
def test_url_identity_is_bounded_and_reused_across_runs_without_time_column(store, monkeypatch, timed):
    from app.executor import process_run
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    calls = []
    url = 'https://files.test/' + 'long-path-' * 500
    row = {'filename': 'one.txt', 'url': url}
    def scan(_connection, _source, **options):
        calls.append(deepcopy(options))
        yield [row], {'business_key': url}, {'business_key': url}
    monkeypatch.setattr('app.integrations.sources.iter_source_rows', scan)
    monkeypatch.setattr('app.executor.download_file', lambda *args: {'size_bytes': 1, 'checksum': 'test'})
    with factory() as db:
        workflow, run = setup_run(db)
        source = deepcopy(workflow.config['source'])
        source['mapping'] = {'file_name': 'filename', 'file_url': 'url'}
        if not timed:
            source.pop('time_parameter'); source['parameters'] = {}; source['sql'] = 'SELECT filename, url FROM docs'
        workflow.config = {**workflow.config, 'source': deepcopy(source)}
        run.config_snapshot = deepcopy(workflow.config); db.commit()
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED', run.error
        file = db.scalar(select(File))
        assert file.business_key == 'url:' + hashlib.sha256(url.encode()).hexdigest()
        assert file.source_version == FIRST.isoformat()
        if timed:
            assert calls[0]['window']['upper_bound_applied'] is False
            assert workflow.cursor == {'last_run_at': FIRST.isoformat()}
        else:
            assert workflow.cursor is None
        second = Run(kind='WORKFLOW', instance_id='rf', workflow_id=workflow.id,
                     config_snapshot=deepcopy(workflow.config), started_at=SECOND)
        db.add(second); db.commit(); process_run(db, second, settings)
        assert second.status == 'SUCCEEDED', second.error
        assert db.scalar(select(func.count()).select_from(File)) == 1
        assert calls[1]['cursor'] is None


def test_full_query_failed_scan_restores_its_page_without_creating_global_cursor(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    row = {'filename': 'one.txt', 'url': 'https://files.test/one'}
    cursor = {'business_key': row['url']}
    def broken(*args, **kwargs):
        yield [row], cursor, cursor
        raise AppError('SOURCE_TIMEOUT', 'interrupted')
    monkeypatch.setattr('app.integrations.sources.iter_source_rows', broken)
    monkeypatch.setattr('app.executor.download_file', lambda *args: {'size_bytes': 1, 'checksum': 'test'})
    with factory() as db:
        workflow, run = setup_run(db)
        source = deepcopy(workflow.config['source'])
        source.pop('time_parameter'); source['parameters'] = {}; source['sql'] = 'SELECT filename,url FROM docs'
        source['mapping'] = {'file_name': 'filename', 'file_url': 'url'}
        workflow.config = {**workflow.config, 'source': deepcopy(source)}
        run.config_snapshot = deepcopy(workflow.config); db.commit(); process_run(db, run, settings)
        assert run.status == 'FAILED' and workflow.cursor is None
        assert run.result['source_page_cursor'] == cursor
        scan_op = db.scalar(select(Operation).where(Operation.run_id == run.id, Operation.file_id.is_(None)))
        assert scan_op.status == 'FAILED' and scan_op.input_data['source_scan'] is True
        calls = []
        monkeypatch.setattr('app.integrations.sources.iter_source_rows', lambda *args, **kw: calls.append(kw) or iter(()))
        scan_op.status = 'PENDING'; run.status = 'QUEUED'; db.commit(); process_run(db, run, settings)
        assert run.status == 'SUCCEEDED' and workflow.cursor is None
        assert calls[0]['cursor'] == cursor
