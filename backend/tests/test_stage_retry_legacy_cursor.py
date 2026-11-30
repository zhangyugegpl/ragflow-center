from copy import deepcopy

import pytest
from sqlalchemy import select

from app.core import AppError, encrypt_secrets
from app.models import Connection, File, Operation, Run, Workflow
from test_time_parameter import install_database
from test_worker import Remote, bind_remote, store


ROWS = [(number, f'2026-01-0{number + 1} 08:00:00', f'{number}.txt', f'https://files.test/{number}', 7)
        for number in (1, 2, 3)]


def source_config():
    return {'type': 'sql', 'connection_id': 'source',
            'sql': 'SELECT id, updated, filename, url FROM data', 'parameters': {},
            'start_at': '2026-01-01T00:00:00+08:00', 'timezone': 'Asia/Shanghai', 'page_size': 1,
            'mapping': {'business_key': 'id', 'updated_at': 'updated', 'file_name': 'filename', 'file_url': 'url'}}


def setup_run(db, settings, managed=True, override=None):
    db.add(Connection(id='source', name='source', type='postgresql', config={},
                      secrets_encrypted=encrypt_secrets({}, settings)))
    config = {'source': source_config(), 'steps': ['download'], 'execution_mode': 'automatic'}
    if managed:
        config['stage_retry_limit'] = 0
    workflow = Workflow(id='legacy-timed', name='legacy timed', instance_id='rf', config=config)
    db.add(workflow); db.flush()
    run = Run(kind='WORKFLOW', instance_id='rf', workflow_id=workflow.id, config_snapshot=deepcopy(config),
              input_snapshot={'start_at_override': override} if override else {})
    db.add(run); db.commit()
    return workflow, run


def save_download(_url, target, _settings):
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b'body')
    return {'size_bytes': 4, 'checksum': 'fixture'}


def test_managed_legacy_stamp_advances_only_after_original_run_completes(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    install_database(monkeypatch, ROWS)
    bind_remote(monkeypatch, Remote())
    monkeypatch.setattr('app.executor.download_file', lambda *_: (_ for _ in ()).throw(
        AppError('DOWNLOAD_HTTP_ERROR', 'denied', http_status=403, request_rejected=True)))
    with factory() as db:
        workflow, run = setup_run(db, settings)
        process_run(db, run, settings)
        assert run.status in {'FAILED', 'PARTIAL_FAILED'}
        assert workflow.cursor is None, 'an unsuccessful managed run advanced the normal workflow cursor'
        assert run.result['source_start_cursor'] is None
        assert run.result['source_page_cursor']['business_key'] == 3
        assert run.result['source_upper_bound']['business_key'] == 3
        for op in db.scalars(select(Operation).where(Operation.run_id == run.id, Operation.file_id.is_not(None))):
            op.status = 'PENDING'
        run.status = 'QUEUED'; db.commit()
        monkeypatch.setattr('app.executor.download_file', save_download)
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED'
        assert workflow.cursor == run.result['source_page_cursor']


def test_old_unmanaged_stamp_keeps_its_existing_per_page_cursor_behavior(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    install_database(monkeypatch, ROWS)
    bind_remote(monkeypatch, Remote())
    monkeypatch.setattr('app.executor.download_file', lambda *_: (_ for _ in ()).throw(AppError('DOWNLOAD_FAILED', 'offline')))
    with factory() as db:
        workflow, run = setup_run(db, settings, managed=False)
        process_run(db, run, settings)
        assert run.status == 'FAILED'
        assert workflow.cursor['business_key'] == 3


def test_managed_interrupted_scan_keeps_original_page_and_upper_bound_on_resume(store, monkeypatch):
    from app.executor import process_run
    from app.integrations import sources
    settings, factory = store
    database = install_database(monkeypatch, ROWS)
    real_scan = sources.iter_source_rows
    def interrupted(*args, **kwargs):
        iterator = real_scan(*args, **kwargs)
        yield next(iterator)
        iterator.close()
        raise AppError('SOURCE_QUERY_FAILED', 'fixture interruption', retryable=False)
    monkeypatch.setattr(sources, 'iter_source_rows', interrupted)
    monkeypatch.setattr('app.executor.download_file', save_download)
    bind_remote(monkeypatch, Remote())
    with factory() as db:
        workflow, run = setup_run(db, settings)
        process_run(db, run, settings)
        assert workflow.cursor is None
        assert run.result['source_page_cursor']['business_key'] == 1
        frozen_upper = deepcopy(run.result['source_upper_bound'])
        database.db.execute('INSERT INTO data VALUES (?, ?, ?, ?, ?)',
                            (4, '2026-01-05 08:00:00', '4.txt', 'https://files.test/4', 7))
        for op in db.scalars(select(Operation).where(Operation.run_id == run.id, Operation.file_id.is_(None))):
            op.status = 'PENDING'
        run.status = 'QUEUED'; db.commit()
        monkeypatch.setattr(sources, 'iter_source_rows', real_scan)
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED', run.error
        assert run.result['source_upper_bound'] == frozen_upper
        assert {file.business_key for file in db.scalars(select(File))} == {'1', '2', '3'}
        assert workflow.cursor['business_key'] == 3


@pytest.mark.parametrize('reason', ['newer-cursor', 'backfill'])
def test_managed_success_never_overwrites_newer_progress_or_normal_progress_from_backfill(store, monkeypatch, reason):
    from app.executor import finish_run, source_files
    settings, factory = store
    install_database(monkeypatch, ROWS)
    with factory() as db:
        workflow, run = setup_run(db, settings, override='2025-12-01T00:00:00+08:00' if reason == 'backfill' else None)
        from app.models import now
        run.started_at = now(); db.commit()
        source_files(db, run, settings)
        newer = {'business_key': 100, 'updated_at': {'type': 'datetime', 'value': '2026-02-01T08:00:00'}}
        if reason == 'newer-cursor':
            workflow.cursor = newer
        for op in db.scalars(select(Operation).where(Operation.run_id == run.id)):
            op.status = 'SUCCEEDED'
        expected = deepcopy(workflow.cursor)
        db.commit(); finish_run(db, run)
        assert run.status == 'SUCCEEDED' and workflow.cursor == expected


@pytest.mark.parametrize('timestamp_type', [1114, 1184])
def test_legacy_stamp_iterator_resumes_with_frozen_upper_stamp_and_key(monkeypatch, timestamp_type):
    from app.integrations import sources
    database = install_database(monkeypatch, ROWS, timestamp_type=timestamp_type)
    iterator = sources.iter_source_rows({'type': 'postgresql'}, source_config())
    _, cursor, upper = next(iterator)
    iterator.close()
    database.db.execute('INSERT INTO data VALUES (?, ?, ?, ?, ?)',
                        (4, '2026-01-05 08:00:00', '4.txt', 'https://files.test/4', 7))
    pages = list(sources.iter_source_rows({'type': 'postgresql'}, source_config(), cursor=cursor, upper_bound=upper))
    assert [row['id'] for rows, _, _ in pages for row in rows] == [2, 3]
    assert pages[-1][2] == upper


@pytest.mark.parametrize('upper', [
    {'business_key': 3},
    {'business_key': 3, 'updated_at': 'not-a-typed-date'},
    {'business_key': True, 'updated_at': {'type': 'datetime', 'value': '2026-01-04T08:00:00'}},
])
def test_restored_legacy_stamp_upper_bound_requires_a_typed_date_and_stable_key(monkeypatch, upper):
    from app.integrations import sources
    install_database(monkeypatch, ROWS)
    with pytest.raises(AppError) as caught:
        list(sources.iter_source_rows({'type': 'postgresql'}, source_config(), upper_bound=upper))
    assert caught.value.code == 'INVALID_SOURCE_CURSOR'
