from contextlib import contextmanager

import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError

from app.core import AppError
from app.schemas import Login, MetadataSQL, SQLPreview
from app.settings import Settings, get_settings


@pytest.fixture(autouse=True)
def isolated_sql_limit(monkeypatch):
    monkeypatch.delenv('OPS_MAX_SQL_LENGTH', raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def sql_of_length(length, character='x'):
    return "SELECT '" + character * (length - 9) + "'"


def model_input(model, sql):
    common = {'connection_id': 'source', 'sql': sql, 'parameters': {}, 'mapping': {}}
    if model is SQLPreview:
        return {**common, 'purpose': 'download'}
    return {**common, 'instance_id': 'rf', 'dataset_ids': ['kb']}


@pytest.mark.parametrize('model', [SQLPreview, MetadataSQL])
def test_default_sql_limit_accepts_long_query_and_rejects_above_boundary(model):
    assert Settings().max_sql_length == 100000
    for size in (4097, 100000):
        sql = sql_of_length(size)
        assert model.model_validate(model_input(model, sql)).sql == sql
    with pytest.raises(ValidationError) as failure:
        model.model_validate(model_input(model, sql_of_length(100001)))
    assert failure.value.errors()[0]['loc'] == ('sql',)
    assert '100000' in failure.value.errors()[0]['msg']


@pytest.mark.parametrize('model', [SQLPreview, MetadataSQL])
@pytest.mark.parametrize('size', [32, 150000])
def test_environment_sql_limit_is_dynamic_and_measured_in_characters(monkeypatch, model, size):
    monkeypatch.setenv('OPS_MAX_SQL_LENGTH', str(size))
    sql = sql_of_length(size, '中')
    assert len(sql) == size and len(sql.encode()) > size
    assert model.model_validate(model_input(model, sql)).sql == sql
    with pytest.raises(ValidationError) as failure:
        model.model_validate(model_input(model, sql + ' '))
    assert str(size) in failure.value.errors()[0]['msg']


@pytest.mark.parametrize('raw', ['0', '-1', '1.5', 'abc', '', 'true', '+1', '1_000', '１２３', '500000#comment'])
def test_invalid_environment_sql_limit_is_rejected(monkeypatch, raw, tmp_path):
    monkeypatch.setenv('OPS_MAX_SQL_LENGTH', raw)
    with pytest.raises(ValueError, match='OPS_MAX_SQL_LENGTH'):
        settings = Settings(operator_password='test-passphrase', master_key=Fernet.generate_key().decode(), data_dir=tmp_path)
        settings.validate()


@pytest.mark.parametrize('value', [0, -1, 1.5, True, '100000'])
def test_injected_sql_limit_must_be_a_positive_integer(value, tmp_path):
    with pytest.raises(ValueError, match='OPS_MAX_SQL_LENGTH'):
        Settings(max_sql_length=value, operator_password='test-passphrase',
                 master_key=Fernet.generate_key().decode(), data_dir=tmp_path).validate()


def test_non_sql_text_keeps_existing_4096_limit(monkeypatch):
    monkeypatch.setenv('OPS_MAX_SQL_LENGTH', '500000')
    with pytest.raises(ValidationError) as failure:
        Login(username='operator', password='x' * 4097)
    assert failure.value.errors()[0]['loc'] == ('password',)


def test_parser_workflow_validation_and_probe_share_configured_limit(monkeypatch):
    from app.deployment.probe import sql_probe
    from app.integrations.sources import prepare_sql, validate_sql
    from app.routes.validation import source_sql

    monkeypatch.setenv('OPS_MAX_SQL_LENGTH', '150000')
    sql = sql_of_length(100001)
    assert validate_sql(sql) is not None
    prepared, parameters = prepare_sql(sql)
    assert len(prepared) > 100000 and parameters == {}
    for kind in ('sql', 'metadata_sql'):
        source_sql({'type': kind, 'sql': sql, 'connection_id': 'source', 'parameters': {}}, 'postgresql')
    assert sql_probe(sql)['ok'] is True
    too_long = sql_of_length(150001)
    with pytest.raises(AppError, match='150000'):
        validate_sql(too_long)
    assert sql_probe(too_long)['ok'] is False


@pytest.mark.parametrize('call', ['preview', 'download', 'metadata'])
def test_execution_rejects_sql_above_limit_before_opening_source(monkeypatch, call):
    from app.integrations import sources

    monkeypatch.setenv('OPS_MAX_SQL_LENGTH', '32')
    @contextmanager
    def forbidden_session(*args):
        pytest.fail('Source database must not be opened for over-limit SQL')
        yield
    monkeypatch.setattr(sources, 'source_session', forbidden_session)
    connection = {'type': 'postgresql'}
    sql = sql_of_length(33)
    with pytest.raises(AppError, match='32'):
        if call == 'preview':
            sources.source_preview(connection, sql, {}, {}, 'download')
        elif call == 'download':
            list(sources.iter_source_rows(connection, {'sql': sql, 'parameters': {}, 'mapping': {}}))
        else:
            list(sources.iter_metadata_rows(connection, sql, {}))


@pytest.mark.parametrize('call', ['preview', 'download', 'metadata'])
@pytest.mark.parametrize('connection_limit,environment_limit', [(5000, 32), (32, 150000)])
def test_source_execution_honors_injected_settings_in_worker_threads(monkeypatch, call, connection_limit, environment_limit):
    from concurrent.futures import ThreadPoolExecutor
    from app.integrations import sources
    from app.settings import get_sql_max_length

    monkeypatch.setenv('OPS_MAX_SQL_LENGTH', str(environment_limit))
    opened = []
    class Cursor:
        description = []
        def execute(self, *args):
            pass
        def fetchall(self):
            return []
        def fetchmany(self, *args):
            return []
    @contextmanager
    def session(*args):
        opened.append(True)
        yield Cursor()
    monkeypatch.setattr(sources, 'source_session', session)
    connection = {'type': 'mysql', '_settings': Settings(max_sql_length=connection_limit)}
    sql = sql_of_length(33)
    def run():
        try:
            if call == 'preview':
                return sources.source_preview(connection, sql, {}, {}, 'download')
            if call == 'download':
                return list(sources.iter_source_rows(connection, {'sql': sql, 'parameters': {},
                    'mapping': {'file_name': 'name', 'file_url': 'url'}}))
            return list(sources.iter_metadata_rows(connection, sql, {}))
        finally:
            assert get_sql_max_length() == environment_limit
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run)
        if connection_limit > len(sql):
            future.result(timeout=10)
            assert opened == [True]
        else:
            with pytest.raises(AppError, match=str(connection_limit)):
                future.result(timeout=10)
            assert opened == []
    assert get_sql_max_length() == environment_limit


def test_long_sql_still_rejects_writes_and_keeps_bound_values(monkeypatch):
    from app.integrations.sources import prepare_sql, validate_sql

    monkeypatch.setenv('OPS_MAX_SQL_LENGTH', '150000')
    with pytest.raises(AppError):
        validate_sql('DELETE FROM source_docs' + ' ' * 5000)
    sql, parameters = prepare_sql('SELECT :value AS title' + ' ' * 5000, {'value': "O'Reilly"})
    assert "O'Reilly" not in sql and parameters == {'value': "O'Reilly"}


def test_api_apps_use_their_own_sql_limit_and_reset_after_errors(tmp_path):
    from fastapi.testclient import TestClient
    from app.api import create_app
    from app.settings import get_sql_max_length
    from app.integrations.sources import validate_sql
    from test_api import PREFIX, login

    def client_for(name, maximum):
        directory = tmp_path / name
        directory.mkdir()
        settings = Settings(database_url=f'sqlite:///{directory / "app.sqlite"}', data_dir=directory,
            master_key=Fernet.generate_key().decode(), operator_username='operator',
            operator_password='test-passphrase', allowed_origins=['http://localhost'], max_sql_length=maximum)
        app = create_app(settings)
        @app.post(PREFIX + '/sql-limit-check')
        def check(body: SQLPreview):
            validate_sql(body.sql)
            return {'limit': get_sql_max_length(), 'length': len(body.sql)}
        return TestClient(app, base_url='http://localhost')

    with client_for('small', 32) as small, client_for('large', 150000) as large:
        for client in (small, large):
            client.headers['Origin'] = 'http://localhost'
            login(client)
        body = model_input(SQLPreview, sql_of_length(5000))
        assert small.post(PREFIX + '/sql-limit-check', json=body).status_code == 422
        assert get_sql_max_length() == 100000
        response = large.post(PREFIX + '/sql-limit-check', json=body)
        assert response.status_code == 200 and response.json() == {'limit': 150000, 'length': 5000}
        assert get_sql_max_length() == 100000
        assert small.post(PREFIX + '/sql-limit-check', json=model_input(SQLPreview, sql_of_length(32))).status_code == 200
        assert large.post(PREFIX + '/sql-limit-check', json=model_input(SQLPreview, sql_of_length(150001))).status_code == 422
        assert get_sql_max_length() == 100000
