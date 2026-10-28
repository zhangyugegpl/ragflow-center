from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("sql", ["DELETE FROM x", "SELECT 1; SELECT 2", "WITH x AS (DELETE FROM source RETURNING *) SELECT * FROM x", "SELECT * INTO backup FROM source", "SELECT * FROM source FOR UPDATE", "CALL proc()", "SELECT pg_sleep(60)", "SELECT nextval('sequence')", "SELECT 1 INTO OUTFILE '/tmp/data'"])
def test_sql_rejects_write_ast_and_side_effecting_functions(sql):
    from app.core import AppError
    from app.integrations.sources import validate_sql
    with pytest.raises(AppError):
        validate_sql(sql)


def test_sql_preserves_bound_values_and_literal_colons():
    from app.integrations.sources import prepare_sql
    sql, parameters = prepare_sql("SELECT ':not_parameter' AS text, :key AS id", {"key": "O'Reilly"}, "postgresql")
    assert "O'Reilly" not in sql
    assert "':not_parameter'" in sql
    assert "%(key)s" in sql and parameters == {"key": "O'Reilly"}


def test_mysql_bound_values_do_not_modify_percent_literal():
    from app.integrations.sources import prepare_sql
    sql, parameters = prepare_sql("SELECT filename FROM docs WHERE id = :id AND filename LIKE '%pdf%'", {"id": 7}, "mysql")
    assert "%(id)s" in sql and "'%%pdf%%'" in sql
    assert parameters == {"id": 7}


def test_query_wrapper_accepts_trailing_semicolon_and_line_comment():
    from app.integrations.sources import prepare_sql
    sql, parameters = prepare_sql("SELECT 1 AS id; -- read only", {}, "postgresql")
    assert ';' not in sql and sql.endswith('\n')


def test_metadata_keeps_native_zero_bool_and_date_and_rejects_precision_loss():
    from app.core import AppError
    from app.integrations.sources import metadata_values
    row = {"count": 0, "active": False, "date": datetime(2026, 1, 1, tzinfo=timezone.utc)}
    assert metadata_values(row, {"count": "count", "active": "active", "date": "date"}) == {"count": 0, "active": False, "date": "2026-01-01T08:00:00+08:00"}
    with pytest.raises(AppError):
        metadata_values({"amount": Decimal('0.1')}, {"amount": "amount"})


def test_gaussdb_requires_explicit_vendor_driver(monkeypatch):
    from app.core import AppError
    from app.integrations.sources import source_session
    monkeypatch.delenv('OPS_GAUSSDB_VENDOR_DRIVER', raising=False)
    with pytest.raises(AppError) as failure:
        with source_session({"type": "gaussdb", "config": {}, "secrets": {}}):
            pass
    assert failure.value.code == 'GAUSSDB_DRIVER_UNAVAILABLE'


def test_gaussdb_jdbc_uses_verified_tls_timeout_and_rolls_back(monkeypatch, tmp_path):
    import sys
    from app.integrations.sources import source_session
    from app.settings import Settings
    calls = []
    ca = tmp_path / 'database-ca.pem'
    ca.write_text('test CA is passed to JDBC', encoding='ascii')

    class Cursor:
        def execute(self, sql, params):
            calls.append((sql, params))

        def close(self):
            calls.append('cursor_closed')

    class Connection:
        def cursor(self):
            return Cursor()

        def rollback(self):
            calls.append('rollback')

        def close(self):
            calls.append('connection_closed')

    def connect(options, timeout):
        assert options == {
            'host': 'source.test', 'port': 5432, 'dbname': 'db',
            'user': 'readonly', 'password': 'private', 'connect_timeout': 10,
            'sslmode': 'verify-full', 'sslrootcert': str(ca),
        }
        assert timeout == 60
        calls.append('jdbc_connected')
        return Connection()

    monkeypatch.setenv('OPS_GAUSSDB_VENDOR_DRIVER', 'jdbc')
    monkeypatch.setitem(sys.modules, 'app.integrations.gauss_jdbc', SimpleNamespace(connect=connect))
    connection = {
        'type': 'gaussdb', '_settings': Settings(ca_dir=tmp_path),
        'config': {'host': 'source.test', 'port': 5432, 'database': 'db',
                   'username': 'readonly', 'ca_bundle_name': ca.name},
        'secrets': {'password': 'private'},
    }
    with source_session(connection):
        assert calls[0] == 'jdbc_connected'
        assert calls[1] == ("SELECT set_config('statement_timeout', %s, true)", ('60000',))
    assert calls[-3:] == ['cursor_closed', 'rollback', 'connection_closed']


def test_gaussdb_transport_defaults_to_verified_tls_and_can_be_configured(monkeypatch):
    from app.settings import Settings
    monkeypatch.delenv('OPS_GAUSSDB_SSLMODE', raising=False)
    assert Settings().gaussdb_sslmode == 'verify-full'
    monkeypatch.setenv('OPS_GAUSSDB_SSLMODE', 'disable')
    assert Settings().gaussdb_sslmode == 'disable'


@pytest.mark.parametrize('mode', ['', 'prefer', 'allow', 'require', 'verify-ca'])
def test_gaussdb_transport_rejects_unsupported_deployment_mode(tmp_path, mode):
    from cryptography.fernet import Fernet
    from app.settings import Settings
    settings = Settings(data_dir=tmp_path, master_key=Fernet.generate_key().decode(),
                        master_key_file='', operator_password='test-password-long-enough')
    settings.gaussdb_sslmode = mode
    with pytest.raises(ValueError):
        settings.validate()


@pytest.mark.parametrize(('kind', 'driver', 'mode', 'connection_id', 'expected_mode'), [
    ('gaussdb', 'jdbc', 'disable', 'existing-source', 'disable'),
    ('gaussdb', 'jdbc', 'disable', 'new-source', 'disable'),
    ('gaussdb', 'jdbc', 'disable', None, 'disable'),
    ('gaussdb', 'jdbc', 'verify-full', 'existing-source', 'verify-full'),
    ('gaussdb', 'psycopg2', 'disable', 'existing-source', 'verify-full'),
    ('postgresql', 'jdbc', 'disable', 'existing-source', 'verify-full'),
])
def test_gaussdb_transport_applies_to_existing_and_new_jdbc_connections_only(monkeypatch, tmp_path, kind, driver, mode, connection_id, expected_mode):
    import sys
    import psycopg
    from app.integrations import sources
    from app.settings import Settings
    options_received = []
    ca_reads = []

    @contextmanager
    def root_cert(config, settings):
        ca_reads.append(True)
        yield '/certificates/source.pem'

    class Cursor:
        def execute(self, sql, parameters):
            assert sql == "SELECT set_config('statement_timeout', %s, true)"
            assert parameters == ('60000',)

        def close(self):
            pass

    class Connection:
        def cursor(self, **kwargs):
            return Cursor()

        def set_session(self, **kwargs):
            assert kwargs == {'readonly': True, 'isolation_level': 'REPEATABLE READ'}

        def rollback(self):
            pass

        def close(self):
            pass

    def connect(**options):
        options_received.append(options)
        return Connection()

    monkeypatch.setenv('OPS_GAUSSDB_VENDOR_DRIVER', driver)
    monkeypatch.setattr(sources, '_source_root_cert', root_cert)
    monkeypatch.setattr(psycopg, 'connect', connect)
    monkeypatch.setitem(sys.modules, 'app.integrations.gauss_jdbc', SimpleNamespace(connect=lambda options, timeout: connect(**options)))
    original_import = sources.importlib.import_module
    monkeypatch.setattr(sources.importlib, 'import_module', lambda name: SimpleNamespace(connect=connect) if name == 'psycopg2' else SimpleNamespace(RealDictCursor=object) if name == 'psycopg2.extras' else original_import(name))
    settings = Settings(ca_dir=tmp_path)
    settings.gaussdb_sslmode = mode
    connection = {'id': connection_id, 'type': kind, '_settings': settings,
                  'config': {'host': 'db.test', 'database': 'app', 'username': 'reader'},
                  'secrets': {'password': 'private'}}
    with sources.source_session(connection):
        pass
    assert options_received[0]['sslmode'] == expected_mode
    if expected_mode == 'disable':
        assert 'sslrootcert' not in options_received[0]
        assert not ca_reads
    else:
        assert options_received[0]['sslrootcert'] == '/certificates/source.pem'
        assert ca_reads == [True]


def test_gaussdb_plaintext_mode_does_not_disable_mysql_tls(monkeypatch):
    import pymysql
    from app.integrations import sources
    from app.settings import Settings
    secure_context = object()
    received = []

    class Cursor:
        def execute(self, *args):
            pass

        def close(self):
            pass

    class Connection:
        _secure = True

        def cursor(self):
            return Cursor()

        def rollback(self):
            pass

        def close(self):
            pass

    def connect(**options):
        received.append(options)
        return Connection()

    monkeypatch.setattr(sources, 'tls_context', lambda config, settings: secure_context)
    monkeypatch.setattr(pymysql, 'connect', connect)
    settings = Settings()
    settings.gaussdb_sslmode = 'disable'
    with sources.source_session({'id': 'existing-source', 'type': 'mysql', '_settings': settings,
                                 'config': {'host': 'db.test', 'database': 'app', 'username': 'reader'},
                                 'secrets': {'password': 'private'}}):
        pass
    assert received[0]['ssl'] is secure_context
    assert 'sslmode' not in received[0]


@pytest.mark.parametrize(('kind', 'driver', 'mode', 'connection_id', 'expected_check'), [
    ('gaussdb', 'jdbc', 'disable', 'existing-source', 'unencrypted_connection'),
    ('gaussdb', 'jdbc', 'disable', 'new-source', 'unencrypted_connection'),
    ('gaussdb', 'jdbc', 'disable', None, 'unencrypted_connection'),
    ('gaussdb', 'jdbc', 'verify-full', 'existing-source', 'tls'),
    ('gaussdb', 'psycopg2', 'disable', 'existing-source', 'tls'),
    ('postgresql', 'jdbc', 'disable', 'existing-source', 'tls'),
])
def test_connection_test_reports_actual_transport(monkeypatch, kind, driver, mode, connection_id, expected_check):
    from app.integrations import sources
    from app.settings import Settings

    class Cursor:
        def execute(self, sql):
            assert sql == 'SELECT 1 AS connection_test'

        def fetchall(self):
            return [{'connection_test': 1}]

    @contextmanager
    def session(connection):
        yield Cursor()

    monkeypatch.setenv('OPS_GAUSSDB_VENDOR_DRIVER', driver)
    monkeypatch.setattr(sources, 'source_session', session)
    settings = Settings()
    settings.gaussdb_sslmode = mode
    result = sources.test_source({'id': connection_id, 'type': kind, '_settings': settings})
    assert result['ok'] is True
    assert result['checks'] == ['readonly_connection', 'query', expected_check]


def test_pg_readonly_connection_applies_deadline_tls_and_rolls_back(monkeypatch):
    import psycopg
    from app.integrations.sources import source_session
    calls = []
    class Cursor:
        def execute(self, sql, params):
            calls.append((sql, params))
        def close(self):
            calls.append('cursor_closed')
    class Connection:
        def cursor(self):
            return Cursor()
        def rollback(self):
            calls.append('rollback')
        def close(self):
            calls.append('connection_closed')
    instance = Connection()
    def connect(**kwargs):
        assert kwargs['sslmode'] == 'verify-full'
        assert kwargs['connect_timeout'] <= 10
        return instance
    monkeypatch.setattr(psycopg, 'connect', connect)
    with source_session({'type': 'postgresql', 'config': {'host': 'source.test', 'database': 'db', 'username': 'readonly'}, 'secrets': {'password': 'private'}}):
        assert instance.read_only is True
        assert instance.isolation_level == psycopg.IsolationLevel.REPEATABLE_READ
    assert calls[0] == ("SELECT set_config('statement_timeout', %s, true)", ('60000',))
    assert calls[-3:] == ['cursor_closed', 'rollback', 'connection_closed']


@pytest.mark.parametrize('kind', ['postgresql', 'gaussdb'])
@pytest.mark.parametrize('fallback', [False, True])
def test_source_system_trust_pem_remains_readable_until_close_and_temp_is_cleaned(tmp_path, monkeypatch, kind, fallback):
    import psycopg
    import ssl
    from app.core import AppError
    from app.integrations import sources
    from app.settings import Settings
    certificates = ssl.create_default_context().get_ca_certs(binary_form=True)
    assert certificates, 'test host must provide system trust roots'
    system_pem = tmp_path / 'system-roots.pem'
    system_pem.write_text(ssl.DER_cert_to_PEM_cert(certificates[0]), encoding='ascii')
    monkeypatch.setattr(ssl, 'get_default_verify_paths', lambda: SimpleNamespace(cafile=None if fallback else str(system_pem)))
    paths = []
    class Cursor:
        def execute(self, *args):
            pass
        def close(self):
            pass
    class Connection:
        def cursor(self, **kwargs):
            return Cursor()
        def set_session(self, **kwargs):
            assert kwargs['readonly'] is True
        def rollback(self):
            pass
        def close(self):
            assert paths[-1].is_file(), 'CA must remain available through connection close'
    def connect(**kwargs):
        assert kwargs['sslmode'] == 'verify-full'
        path = Path(kwargs['sslrootcert'])
        paths.append(path)
        assert 'BEGIN CERTIFICATE' in path.read_text(encoding='ascii')
        context = ssl.create_default_context(cafile=str(path))
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        return Connection()
    if kind == 'postgresql':
        monkeypatch.setattr(psycopg, 'connect', connect)
    else:
        monkeypatch.setenv('OPS_GAUSSDB_VENDOR_DRIVER', 'psycopg2')
        original = sources.importlib.import_module
        monkeypatch.setattr(sources.importlib, 'import_module', lambda name: SimpleNamespace(connect=connect) if name == 'psycopg2' else SimpleNamespace(RealDictCursor=object) if name == 'psycopg2.extras' else original(name))
    settings = Settings(data_dir=tmp_path, ca_dir=tmp_path)
    connection = {'type': kind, '_settings': settings, 'config': {'host': 'source.test', 'database': 'db', 'username': 'readonly', 'ca_bundle_name': None}, 'secrets': {'password': 'private'}}
    with sources.source_session(connection):
        assert paths[-1].is_file()
    assert paths[-1].exists() is not fallback
    if fallback:
        assert not paths[-1].parent.exists()
        with pytest.raises(AppError):
            with sources.source_session(connection):
                raise AppError('STOP_TEST', 'exercise failure cleanup')
        assert not paths[-1].parent.exists()
    assert system_pem.is_file()


def test_naive_source_timestamp_receives_matching_bound_in_source_zone(monkeypatch):
    from app.integrations import sources
    stamp = datetime(2026, 1, 1, 8, 0, 0, 123456)
    class Cursor:
        def execute(self, sql, params=None):
            if 'IS NULL' in sql or 'HAVING COUNT' in sql:
                self.rows = []
            elif 'DESC' in sql:
                assert 'WHERE' not in sql
                self.rows = [{'id': 1, 'updated': stamp}]
            else:
                assert params['_ops_stamp'] == datetime(2026, 1, 1, 8, 0)
                self.rows = [{'id': 1, 'updated': stamp, 'filename': 'x.pdf', 'url': 'https://file.test'}]
        def fetchall(self):
            return self.rows
    @contextmanager
    def session(connection):
        yield Cursor()
    monkeypatch.setattr(sources, 'source_session', session)
    source = {'sql': 'SELECT id, updated, filename, url FROM data', 'mapping': {'business_key': 'id', 'updated_at': 'updated', 'file_name': 'filename', 'file_url': 'url'}, 'start_at': '2026-01-01T00:00:00+00:00', 'timezone': 'Asia/Shanghai'}
    rows = list(sources.iter_source_rows({'type': 'postgresql', 'config': {}, 'secrets': {}}, source))
    assert rows[0][1]['updated_at']['value'] == '2026-01-01T08:00:00.123456'


def test_source_increment_uses_joint_cursor_and_fixed_upper_bound(monkeypatch):
    from app.integrations import sources
    stamp = datetime(2026, 1, 1, 0, 0, 0, 123456, tzinfo=timezone.utc)
    calls = []
    class Cursor:
        description = [("id",), ("updated",), ("filename",), ("url",), ("amount",)]
        def execute(self, sql, params=None):
            calls.append((sql, params))
            if "IS NULL" in sql:
                self.rows = []
            elif "HAVING COUNT" in sql:
                self.rows = []
            elif "DESC" in sql:
                self.rows = [{"id": 3, "updated": stamp}]
            elif params.get("_ops_key") == 2:
                self.rows = [{"id": 3, "updated": stamp, "filename": "3.pdf", "url": "https://files.test/3", "amount": Decimal("123456789.123456789")}]
            elif params.get("_ops_key") == 3:
                self.rows = []
            else:
                self.rows = [{"id": 1, "updated": stamp, "filename": "1.pdf", "url": "https://files.test/1", "amount": Decimal("1.000000001")}, {"id": 2, "updated": stamp, "filename": "2.pdf", "url": "https://files.test/2", "amount": Decimal("2")}]
        def fetchall(self):
            return self.rows
    @contextmanager
    def session(connection):
        yield Cursor()
    monkeypatch.setattr(sources, "source_session", session)
    source = {"sql": "SELECT id, updated, filename, url, amount FROM data", "parameters": {}, "mapping": {"business_key": "id", "updated_at": "updated", "file_name": "filename", "file_url": "url", "metadata": {"amount": "amount"}}, "start_at": "2026-01-01T00:00:00+00:00", "page_size": 2}
    pages = list(sources.iter_source_rows({"type": "postgresql", "config": {}, "secrets": {}}, source))
    assert [row["id"] for rows, cursor, upper in pages for row in rows] == [1, 2, 3]
    assert pages[0][0][0]["amount"] == Decimal("1.000000001")
    assert pages[0][1]["updated_at"]["value"].endswith("123456+00:00")
    assert pages[0][2] == pages[1][2]
    assert any(" > " in sql and " = " in sql and "_ops_key" in (params or {}) for sql, params in calls)


def test_source_rejects_duplicate_keys_before_yield(monkeypatch):
    from app.core import AppError
    from app.integrations import sources
    class Cursor:
        def execute(self, sql, params=None):
            self.sql = sql
        def fetchall(self):
            return [{"id": 1}] if "HAVING COUNT" in self.sql else []
    @contextmanager
    def session(connection):
        yield Cursor()
    monkeypatch.setattr(sources, "source_session", session)
    source = {"sql": "SELECT id, updated, filename, url FROM data", "mapping": {"business_key": "id", "updated_at": "updated", "file_name": "filename", "file_url": "url"}, "start_at": "2026-01-01T00:00:00+00:00"}
    with pytest.raises(AppError):
        list(sources.iter_source_rows({"type": "postgresql", "config": {}, "secrets": {}}, source))


def test_metadata_sql_uses_server_cursor_and_closes_it(monkeypatch):
    from app.integrations import sources
    class Streaming:
        closed = False
        name = None
        def execute(self, sql, params):
            assert sql.strip() == 'SELECT doc, title FROM data'
            self.rows = [{'doc': 'd', 'title': 'x'}]
        def fetchmany(self, size):
            rows, self.rows = self.rows, []
            return rows
        def close(self):
            self.closed = True
    stream = Streaming()
    class Connection:
        def cursor(self, name):
            stream.name = name
            return stream
    class Cursor:
        connection = Connection()
        def execute(self, *args):
            raise AssertionError('unbounded buffered cursor used')
    @contextmanager
    def session(connection):
        yield Cursor()
    monkeypatch.setattr(sources, 'source_session', session)
    rows = list(sources.iter_metadata_rows({'type': 'postgresql', 'config': {}, 'secrets': {}}, 'SELECT doc, title FROM data', {}))
    assert rows == [{'doc': 'd', 'title': 'x'}] and stream.closed and stream.name
