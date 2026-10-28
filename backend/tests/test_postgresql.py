"""Optional real PostgreSQL checks against a dedicated database named ops_test."""
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core import encrypt_secrets
from app.db import advisory_lock, engine_for, session_factory
from app.models import Base, Connection, File, Operation, Run, Workflow
from app.settings import Settings


@pytest.fixture
def pg_settings():
    url = os.getenv('OPS_TEST_DATABASE_URL')
    if not url:
        pytest.skip('set OPS_TEST_DATABASE_URL for a dedicated ops_test database')
    engine = engine_for(url)
    assert engine.url.database == 'ops_test', 'never run against a business database'
    Base.metadata.create_all(engine)
    return Settings(database_url=url, master_key=Fernet.generate_key().decode())


def test_postgres_large_file_timestamp_and_active_run_constraint(pg_settings):
    suffix = uuid4().hex
    factory = session_factory(pg_settings)
    with factory() as db:
        db.add(Connection(id=suffix, type='ragflow', name='isolated', config={}, secrets_encrypted=encrypt_secrets({}, pg_settings)))
        db.flush()
        db.add(Workflow(id=suffix, name='isolated', instance_id=suffix, config={}))
        db.flush()
        run = Run(kind='IMPORT', workflow_id=suffix, instance_id=suffix, status='RECEIVING')
        db.add(run)
        db.flush()
        file = File(instance_id=suffix, import_run_id=run.id, original_name='file.txt', upload_name='file.txt', last_modified_ms=1791500000000, size_bytes=4294967296)
        db.add(file)
        db.commit()
        assert db.get(File, file.id).last_modified_ms == 1791500000000
        assert db.get(File, file.id).size_bytes == 4294967296
        db.add(Run(kind='WORKFLOW', workflow_id=suffix, instance_id=suffix, status='QUEUED'))
        with pytest.raises(IntegrityError):
            db.commit()


def test_postgres_advisory_lock_excludes_second_connection(pg_settings):
    engine = engine_for(pg_settings.database_url)
    name = 'isolated-test:' + uuid4().hex
    with advisory_lock(engine, name) as (first, _):
        assert first
        with advisory_lock(engine, name) as (second, _):
            assert not second
    with advisory_lock(engine, name) as (released, _):
        assert released


@pytest.mark.parametrize('scan_complete', [False, True])
def test_postgres_source_files_with_json_and_download_retry_attempts(pg_settings, monkeypatch, scan_complete):
    from app.executor import source_files
    suffix = uuid4().hex
    factory = session_factory(pg_settings)
    monkeypatch.setattr('app.integrations.sources.iter_source_rows', lambda *args, **kwargs: iter(()))
    with factory() as db:
        db.add_all([
            Connection(id=suffix, type='ragflow', name='isolated instance', config={}),
            Connection(id='source-' + suffix, type='mysql', name='isolated source', config={},
                       secrets_encrypted=encrypt_secrets({}, pg_settings)),
        ])
        db.flush()
        source = {'type': 'sql', 'connection_id': 'source-' + suffix,
                  'mapping': {'file_name': 'filename', 'file_url': 'url'}}
        workflow = Workflow(id=suffix, name='isolated JSON selection', instance_id=suffix,
                            config={'steps': ['download'], 'source': source})
        db.add(workflow); db.flush()
        run = Run(kind='WORKFLOW', workflow_id=suffix, instance_id=suffix,
                  config_snapshot=workflow.config, result={'source_scan_complete': scan_complete})
        other_run = Run(kind='WORKFLOW', instance_id=suffix)
        file = File(instance_id=suffix, workflow_id=suffix, original_name='selected.txt', upload_name='selected.txt',
                    metadata_values={'title': 'JSON regression', 'active': False},
                    source_values={'nested': {'list': [1, None]}}, mapping_targets=['kb-test'])
        unrelated = File(instance_id=suffix, original_name='unrelated.txt', upload_name='unrelated.txt')
        db.add_all([run, other_run, file, unrelated]); db.flush()
        db.add_all([
            Operation(run_id=run.id, file_id=file.id, step='download', attempt=1, status='FAILED'),
            Operation(run_id=run.id, file_id=file.id, step='download', attempt=2, status='PENDING'),
            Operation(run_id=run.id, step='download', status='SUCCEEDED', input_data={'source_scan': True}),
            Operation(run_id=run.id, file_id=unrelated.id, step='upload', status='PENDING'),
            Operation(run_id=other_run.id, file_id=unrelated.id, step='download', status='PENDING'),
        ])
        db.commit()
        selected = source_files(db, run, pg_settings)
        assert [item.id for item in selected] == [file.id]
        assert selected[0].metadata_values == {'title': 'JSON regression', 'active': False}
        assert selected[0].source_values == {'nested': {'list': [1, None]}}
        assert selected[0].mapping_targets == ['kb-test']
        assert selected[0].local_path is None and selected[0].receive_status == 'PENDING'


def test_postgres_source_keyset_same_timestamp_across_500_row_pages(pg_settings):
    import psycopg
    from psycopg import sql
    from app.integrations.sources import iter_source_rows, source_preview
    url = engine_for(pg_settings.database_url).url
    ca_file = os.getenv('OPS_TEST_PG_CA')
    if not ca_file:
        pytest.skip('OPS_TEST_PG_CA is required for source TLS verification')
    table = 'source_' + uuid4().hex
    with psycopg.connect(host=url.host, port=url.port, user=url.username, password=url.password, dbname=url.database) as db:
        db.execute(sql.SQL('CREATE TABLE {} (id bigint PRIMARY KEY, filename text, url text, updated_at timestamptz, active boolean)').format(sql.Identifier(table)))
        stamp = datetime(2026, 10, 9, 2, 3, 4, 123456, tzinfo=timezone.utc)
        with db.cursor() as cursor:
            cursor.executemany(sql.SQL('INSERT INTO {} VALUES (%s,%s,%s,%s,%s)').format(sql.Identifier(table)), [(i, f'{i}.txt', 'https://files.example/file', stamp, False) for i in range(1, 1002)])
    ca = Path(ca_file).resolve()
    settings = Settings(ca_dir=ca.parent)
    connection = {'type': 'postgresql', '_settings': settings,
                  'config': {'host': url.host, 'port': url.port, 'database': url.database, 'username': url.username, 'ca_bundle_name': ca.name},
                  'secrets': {'password': url.password}}
    source = {'sql': f'SELECT * FROM "{table}" WHERE id > :floor', 'parameters': {'floor': 0},
              'start_at': '2026-10-09T00:00:00+00:00', 'timezone': 'UTC',
              'mapping': {'business_key': 'id', 'file_name': 'filename', 'file_url': 'url', 'updated_at': 'updated_at', 'metadata': {'active': 'active'}}}
    pages = list(iter_source_rows(connection, source))
    assert [len(page[0]) for page in pages] == [500, 500, 1]
    assert [row['id'] for page, _, _ in pages for row in page] == list(range(1, 1002))
    assert list(iter_source_rows(connection, source, cursor=pages[-1][1])) == []
    preview = source_preview(connection, source['sql'], source['parameters'], source['mapping'], 'download', limit=2)
    assert preview['mapping_valid'] and preview['truncated'] and preview['rows'][0]['active'] is False
