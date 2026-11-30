"""Maintenance commands must be read-only unless explicitly initializing an empty DB."""

import hashlib
import json
import os
import subprocess
import sys

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from app.core import encrypt_secrets, verify_password
from app.db import engine_for
from app.models import Base, Connection, NotificationChannel, NotificationDelivery, Operation, Operator, ParseSession, Run
from app.settings import Settings


@pytest.fixture
def settings(tmp_path):
    value = Settings(database_url='sqlite:///' + (tmp_path / 'test.sqlite').as_posix(),
                     data_dir=tmp_path / 'not-created-by-probe', master_key=Fernet.generate_key().decode(),
                     master_key_file='', operator_username='test-admin', operator_password='test-password-12345')
    engine = engine_for(value.database_url)
    with engine.connect():
        pass
    yield value
    engine.dispose()
    engine_for.cache_clear()


def initialized(settings):
    engine = engine_for(settings.database_url)
    Base.metadata.create_all(engine)
    return engine


def test_sql_probe_accepts_read_only_sql_and_never_exposes_literals(monkeypatch):
    from app.deployment import probe
    sql = "SELECT 'private-diagnostic-marker', :cursor AS id; -- 原始输入\n"
    monkeypatch.setattr('app.db.engine_for', lambda *_: pytest.fail('SQL probe connected to a DB'))
    result = probe.sql_probe(sql)
    assert result['ok'] and result['valid']
    assert result['length'] == len(sql)
    assert result['sha256'] == hashlib.sha256(sql.encode('utf-8')).hexdigest()
    assert 'private-diagnostic-marker' not in json.dumps(result)
    assert 'cursor' not in json.dumps(result)


@pytest.mark.parametrize('sql', ["SELECT 'private-diagnostic-marker' FROM", "DELETE FROM private_diagnostic_marker", 'SELECT 1; SELECT 2', 'SELECT ' + 'x' * 100001],
                         ids=['syntax', 'write', 'multiple', 'too-long'])
def test_sql_probe_rejects_bad_input_without_sql_or_parser_errors(sql):
    from app.deployment import probe
    result = probe.sql_probe(sql)
    assert not result['ok'] and not result['valid']
    assert result['code'] in {'INVALID_SQL', 'READ_ONLY_SQL_REQUIRED'}
    assert set(result) == {'ok', 'code', 'valid', 'length', 'sha256', 'line', 'column'}
    assert 'private' not in json.dumps(result)


def test_sql_cli_reads_utf8_stdin_and_returns_only_json():
    sql = "SELECT '字面值-private-marker' FROM"
    process = subprocess.run([sys.executable, '-m', 'app.deployment.probe', 'sql'],
                             input=sql.encode('utf-8'), capture_output=True, timeout=20)
    assert process.returncode == 1
    result = json.loads(process.stdout)
    assert result['length'] == len(sql) and not result['valid']
    assert b'private-marker' not in process.stdout + process.stderr
    assert process.stderr == b''


def test_runtime_probe_never_connects_validates_settings_or_creates_directories(settings, monkeypatch):
    from app.deployment import probe
    monkeypatch.setattr('app.db.engine_for', lambda *_: pytest.fail('runtime connected to a DB'))
    monkeypatch.setattr(Settings, 'validate', lambda *_: pytest.fail('probe validated/created data directory'))
    result = probe.runtime_probe(settings)
    assert result['python'] and result['sqlglot']
    assert len(result['sources_sha256']) == 64
    assert result['key_readable'] is True
    assert isinstance(result['jar_exists'], bool)
    assert not settings.data_dir.exists()
    assert settings.master_key not in json.dumps(result)


def test_runtime_missing_keyfile_is_safe(settings):
    from app.deployment import probe
    settings.master_key_file = str(settings.data_dir / 'private-key-marker')
    result = probe.runtime_probe(settings)
    assert not result['ok'] and result['key_readable'] is False
    assert 'private-key-marker' not in json.dumps(result)


def test_schema_probe_empty_database_does_not_create_or_validate(settings, monkeypatch):
    from app.deployment import probe
    monkeypatch.setattr(Settings, 'validate', lambda *_: pytest.fail('schema called settings.validate'))
    monkeypatch.setattr(Base.metadata, 'create_all', lambda *_: pytest.fail('schema probe created tables'))
    result = probe.schema_probe(settings)
    assert result['ok'] and result['schema_version'] == 'empty'
    assert result['tables'] == []
    assert inspect(engine_for(settings.database_url)).get_table_names() == []
    assert not settings.data_dir.exists()


def test_schema_probe_matches_full_schema_and_verifies_keys_without_values(settings):
    from app.deployment import probe
    engine = initialized(settings)
    with Session(engine) as db:
        db.add(Connection(name='private-connection-marker', type='postgresql',
                          secrets_encrypted=encrypt_secrets({'password': 'private-password-marker'}, settings)))
        db.add(NotificationChannel(name='private-channel-marker',
                                   secrets_encrypted=encrypt_secrets({'webhook_url': 'private-webhook-marker'}, settings)))
        db.commit()
    result = probe.schema_probe(settings)
    assert result['ok'] and result['schema_version'] == '288685b-14'
    assert len(result['tables']) == 13 and len(result['fingerprint']) == 64
    assert result['credentials_decryptable'] is True
    assert 'private-' not in json.dumps(result)
    assert not settings.data_dir.exists()
    settings.master_key = Fernet.generate_key().decode()
    rejected = probe.schema_probe(settings)
    assert not rejected['ok'] and rejected['code'] == 'CREDENTIAL_DECRYPTION_FAILED'
    assert probe.schema_probe(settings, check_secrets=False)['ok']


@pytest.mark.parametrize('change', ['table', 'column', 'index', 'nullable', 'type', 'unique', 'partial_index'])
def test_schema_probe_rejects_partial_or_changed_schema(settings, change):
    from app.deployment import probe
    engine = initialized(settings)
    with engine.begin() as connection:
        if change == 'table':
            connection.execute(text('DROP TABLE notification_deliveries'))
        elif change == 'column':
            connection.execute(text('ALTER TABLE runs DROP COLUMN notification_cycle'))
        elif change == 'index':
            connection.execute(text('DROP INDEX ix_runs_status'))
        elif change == 'partial_index':
            connection.execute(text('DROP INDEX one_active_parse_per_document'))
            connection.execute(text('CREATE UNIQUE INDEX one_active_parse_per_document ON operations(document_ref_id)'))
        else:
            connection.execute(text('DROP TABLE operator_account'))
            columns = 'id INTEGER NOT NULL PRIMARY KEY, username VARCHAR(128) NOT NULL, password_hash TEXT NOT NULL, session_hash VARCHAR(64), csrf_token VARCHAR(128), expires_at DATETIME, failed_count INTEGER NOT NULL, blocked_until DATETIME'
            if change == 'nullable':
                columns = columns.replace('username VARCHAR(128) NOT NULL', 'username VARCHAR(128)')
            elif change == 'type':
                columns = columns.replace('username VARCHAR(128)', 'username INTEGER')
            else:
                connection.execute(text('CREATE UNIQUE INDEX unexpected_unique_name ON connections(name)'))
            connection.execute(text('CREATE TABLE operator_account (' + columns + ')'))
    result = probe.schema_probe(settings)
    assert not result['ok'] and result['schema_version'] == 'unknown'


def test_probe_does_not_create_missing_sqlite_database(settings, tmp_path):
    from app.deployment import probe
    missing = tmp_path / 'must-not-exist.sqlite'
    settings.database_url = 'sqlite:///' + missing.as_posix()
    result = probe.schema_probe(settings)
    assert not result['ok'] and result['code'] == 'DATABASE_UNAVAILABLE'
    assert not missing.exists()


def test_queues_probe_returns_counts_including_blocked_work_without_data(settings):
    from app.deployment import probe
    engine = initialized(settings)
    with Session(engine) as db:
        db.add_all([Connection(id='private-instance', name='private-instance', type='ragflow'),
                    Run(id='private-active', kind='WORKFLOW', status='RUNNING'),
                    Run(kind='WORKFLOW', status='QUEUED'), Run(kind='WORKFLOW', status='SUCCEEDED')])
        db.commit()
        db.add_all([Operation(run_id='private-active', step='upload', status='UNKNOWN'),
                    ParseSession(instance_id='private-instance', dataset_id='private-dataset', status='BLOCKED'),
                    NotificationDelivery(event_type='private-event', event_key='private-event-key', status='PENDING'),
                    NotificationDelivery(event_type='private-event', event_key='private-sending-key', status='SENDING'),
                    NotificationDelivery(event_type='private-event', event_key='private-sent-key', status='SENT')])
        db.commit()
    result = probe.queues_probe(settings)
    assert result == {'ok': True, 'code': 'OK', 'active_runs': 2, 'queued_runs': 1,
                      'unknown_operations': 1, 'isolated_metadata_operations': 0, 'activation_blockers': 1,
                      'metadata_isolation_policy': 'stopped-metadata-v1',
                      'active_parse_sessions': 1, 'pending_notifications': 2}
    assert 'private' not in json.dumps(result)
    assert not settings.data_dir.exists()


def test_initialize_creates_empty_schema_once_and_never_resets_credentials(settings):
    from app.deployment import initialize
    first = initialize.initialize_database(settings)
    assert first['ok'] and first['schema_version'] == '288685b-14'
    assert first['table_count'] == 13
    settings.operator_password = 'another-password-123456'
    second = initialize.initialize_database(settings)
    assert not second['ok'] and second['code'] == 'DATABASE_NOT_EMPTY'
    with Session(engine_for(settings.database_url)) as db:
        operator = db.get(Operator, 1)
        assert operator.username == 'test-admin'
        assert verify_password('test-password-12345', operator.password_hash)
        assert not verify_password(settings.operator_password, operator.password_hash)


def test_initialize_rejects_even_unrecognized_existing_table(settings):
    from app.deployment import initialize
    engine = engine_for(settings.database_url)
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE unrelated_existing_data (id INTEGER PRIMARY KEY)'))
        connection.execute(text('INSERT INTO unrelated_existing_data VALUES (42)'))
    result = initialize.initialize_database(settings)
    assert not result['ok'] and result['code'] == 'DATABASE_NOT_EMPTY'
    assert inspect(engine).get_table_names() == ['unrelated_existing_data']
    assert not settings.data_dir.exists()


def test_cli_sanitizes_unexpected_failure(settings, monkeypatch, capsys):
    from app.deployment import probe
    monkeypatch.setattr(probe, 'runtime_probe', lambda *_: (_ for _ in ()).throw(RuntimeError('private-password-marker')))
    assert probe.main(['runtime']) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {'ok': False, 'code': 'PROBE_FAILED'}
    assert captured.err == ''


def test_postgresql_reflected_partial_index_matches_model_predicate():
    from app.deployment.probe import _predicate
    reflected = "((workflow_id IS NOT NULL) AND ((status)::text = ANY ((ARRAY['RECEIVING'::character varying, 'AWAITING_CONFIRMATION'::character varying, 'QUEUED'::character varying, 'RUNNING'::character varying, 'NEEDS_REVIEW'::character varying])::text[])))"
    assert _predicate(reflected) == "workflow_id IS NOT NULL AND status IN ('RECEIVING', 'AWAITING_CONFIRMATION', 'QUEUED', 'RUNNING', 'NEEDS_REVIEW')"


def test_sql_probe_does_not_log_unsupported_sql_text(caplog):
    from app.deployment import probe
    result = probe.sql_probe("FETCH private_diagnostic_marker")
    assert not result['valid']
    assert 'private_diagnostic_marker' not in caplog.text


def test_cli_initializes_fresh_database_and_refuses_second_initialization(tmp_path):
    env = {key: value for key, value in os.environ.items() if not key.startswith('OPS_')}
    env.update(OPS_DATABASE_URL='sqlite:///' + (tmp_path / 'cli.sqlite').as_posix(),
               OPS_MASTER_KEY=Fernet.generate_key().decode(), OPS_OPERATOR_USERNAME='test-cli-admin',
               OPS_OPERATOR_PASSWORD='private-cli-password-12345', OPS_DATA_DIR=str(tmp_path / 'data'))
    def invoke(module, *args):
        process = subprocess.run([sys.executable, '-m', 'app.deployment.' + module, *args], env=env,
                                 capture_output=True, timeout=20)
        assert process.stderr == b''
        assert b'private-cli-password' not in process.stdout
        assert env['OPS_MASTER_KEY'].encode() not in process.stdout
        return process.returncode, json.loads(process.stdout)
    code, result = invoke('initialize')
    assert code == 0 and result['table_count'] == 13
    code, result = invoke('probe', 'schema')
    assert code == 0 and result['schema_version'] == '288685b-14'
    code, result = invoke('probe', 'queues')
    assert code == 0 and result['active_runs'] == result['pending_notifications'] == 0
    code, result = invoke('initialize')
    assert code == 1 and result['code'] == 'DATABASE_NOT_EMPTY'


def test_initialize_sanitizes_invalid_settings(monkeypatch, capsys):
    from app.deployment import initialize
    monkeypatch.setattr(initialize, 'get_settings', lambda: (_ for _ in ()).throw(ValueError('private-settings-marker')))
    assert initialize.main([]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {'ok': False, 'code': 'INITIALIZATION_FAILED'}
    assert captured.err == ''


@pytest.mark.parametrize('command', ['schema', 'initialize'])
def test_nondefault_schema_relations_prevent_empty_database_classification(settings, monkeypatch, command):
    from app.deployment import initialize, probe
    module = initialize if command == 'initialize' else probe
    real_inspect = module.inspect
    class Inspector:
        def __init__(self, connection):
            self.actual = real_inspect(connection)
        def __getattr__(self, name):
            return getattr(self.actual, name)
        def get_schema_names(self):
            return ['main', 'legacy']
        def get_table_names(self, schema=None):
            return ['legacy_data'] if schema == 'legacy' else self.actual.get_table_names(schema=schema)
        def get_view_names(self, schema=None):
            return [] if schema == 'legacy' else self.actual.get_view_names(schema=schema)
    monkeypatch.setattr(module, 'inspect', Inspector)
    result = module.initialize_database(settings) if command == 'initialize' else module.schema_probe(settings)
    assert not result['ok']
    if command == 'initialize':
        assert result['code'] == 'DATABASE_NOT_EMPTY'
    else:
        assert result['schema_version'] == 'unknown'
    assert inspect(engine_for(settings.database_url)).get_table_names() == []
    assert not settings.data_dir.exists()
