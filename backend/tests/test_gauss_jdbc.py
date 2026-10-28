from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest


def adapter():
    assert importlib.util.find_spec('app.integrations.gauss_jdbc'), 'JDBC adapter is missing'
    from app.integrations import gauss_jdbc
    return gauss_jdbc


@pytest.mark.parametrize(('sql', 'parameters', 'expected_sql', 'expected_values'), [
    ("SELECT %(key)s, %(key)s, '%%pdf%%', 'literal ?'", {'key': "O'Reilly?"},
     "SELECT ?, ?, '%pdf%', 'literal ?'", ["O'Reilly?", "O'Reilly?"]),
    ("SELECT payload ? %(key)s, payload ?| array['a'], 5 %% 2", {'key': 'a'},
     "SELECT payload ?? ?, payload ??| array['a'], 5 % 2", ['a']),
    ("SELECT set_config('statement_timeout', %s, true)", ('60000',),
     "SELECT set_config('statement_timeout', ?, true)", ['60000']),
    ("SELECT $$?%%(fake)s$$, E'\\\'?still literal', %(real)s -- ?\n/* ? */", {'real': 9},
     "SELECT $$?%(fake)s$$, E'\\\'?still literal', ? -- ?\n/* ? */", [9]),
    (r"SELECT E'\%%foo'", {}, r"SELECT E'\%foo'", []),
    (r"SELECT E'\%%(literal)s', %(real)s", {'real': "O'Reilly"},
     r"SELECT E'\%(literal)s', ?", ["O'Reilly"]),
])
def test_bindings_preserve_literals_operators_and_repeated_values(sql, parameters, expected_sql, expected_values):
    compiled, values = adapter()._compile(sql, parameters)
    assert compiled == expected_sql
    assert values == expected_values


@pytest.mark.parametrize(('sql', 'parameters'), [
    ('SELECT %(missing)s', {}), ('SELECT %(x)s', {'x': 1, 'extra': 2}),
    ('SELECT %s', ()), ('SELECT %s', (1, 2)), ('SELECT %(x)s', (1,)),
])
def test_binding_mismatch_fails_before_execution(sql, parameters):
    from app.core import AppError
    with pytest.raises(AppError):
        adapter()._compile(sql, parameters)


def test_jdbc_url_cannot_inject_connection_properties():
    from app.core import AppError
    module = adapter()
    assert module._url({'host': '::1', 'port': 5432, 'dbname': 'name?sslmode=disable'}) == 'jdbc:postgresql://[::1]:5432/name%3Fsslmode%3Ddisable'
    for host in ('db.test?sslmode=disable', 'db.test/other', 'db.test,user@evil', '[::1]:1234', '::1%?sslmode=disable'):
        with pytest.raises(AppError):
            module._url({'host': host, 'port': 5432, 'dbname': 'db'})


@pytest.fixture
def java():
    jpype = pytest.importorskip('jpype')
    jar = Path(os.getenv('OPS_GAUSSDB_JDBC_JAR', '/drivers/gsjdbc4-1.1.jar'))
    if not jar.is_file():
        pytest.skip('requires the operator-supplied JDBC jar and JRE')
    if not jpype.isJVMStarted():
        adapter()._driver()
    return jpype.JClass


class Result:
    def __init__(self, columns, rows, text_rows=None):
        self.columns, self.rows, self.index, self.closed = columns, rows, -1, False
        self.text_rows = text_rows

    def getMetaData(self):
        return self

    def getColumnCount(self):
        return len(self.columns)

    def getColumnLabel(self, column):
        return self.columns[column - 1][0]

    def getColumnType(self, column):
        return self.columns[column - 1][1]

    def getColumnTypeName(self, column):
        return self.columns[column - 1][2]

    def next(self):
        self.index += 1
        return self.index < len(self.rows)

    def getObject(self, column):
        return self.rows[self.index][column - 1]

    def getString(self, column):
        if self.text_rows is not None:
            return self.text_rows[self.index][column - 1]
        value = self.getObject(column)
        return None if value is None else str(value)

    def close(self):
        self.closed = True


class Statement:
    def __init__(self, result=None, fail=False):
        self.result, self.fail, self.bound, self.closed = result, fail, [], False
        self.bind_methods = []
        self.timeout = self.fetch_size = None

    def setQueryTimeout(self, timeout):
        self.timeout = timeout

    def setFetchSize(self, size):
        self.fetch_size = size

    def __getattr__(self, name):
        if name.startswith('set'):
            def bind(index, value, *extra):
                self.bound.append((index, value))
                self.bind_methods.append(name)
            return bind
        raise AttributeError(name)

    def execute(self):
        assert self.timeout == 17 and self.fetch_size == 500
        if self.fail:
            raise RuntimeError('password=must-not-leak')
        return self.result is not None

    def getResultSet(self):
        return self.result

    def close(self):
        self.closed = True


class RawConnection:
    def __init__(self, statements):
        self.statements, self.calls, self.rollbacks, self.closes = list(statements), [], 0, 0

    def prepareStatement(self, sql, *options):
        self.calls.append(sql)
        return self.statements.pop(0)

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closes += 1


def test_cursor_keeps_aliases_decimals_and_temporal_types(java):
    module = adapter()
    columns = [('alias', 2, 'numeric'), ('large', -5, 'int8'), ('day', 91, 'date'),
               ('stamp', 93, 'timestamp'), ('offset', 2014, 'timestamptz'), ('active', 16, 'bool'), ('metadata', 1111, 'jsonb')]
    stamp = java('java.sql.Timestamp').valueOf('2026-10-19 12:34:56.000001')
    offset = java('java.time.OffsetDateTime').parse('2026-10-19T12:34:56.123456+08:00')
    result = Result(columns, [[java('java.math.BigDecimal')('123456789012345678901234567890.123456789'),
                              java('java.lang.Long')(9223372036854775807), java('java.sql.Date').valueOf('2026-10-19'),
                              stamp, offset, java('java.lang.Boolean')(False), '{"a":1}']])
    raw = RawConnection([Statement(result)])
    connection = module._Connection(raw, 17)
    cursor = connection.cursor(name='stream', cursor_factory=object)
    cursor.execute('SELECT %(key)s', {'key': "O'Reilly"})
    row = cursor.fetchall()[0]
    assert row == {'alias': Decimal('123456789012345678901234567890.123456789'), 'large': 9223372036854775807,
                   'day': date(2026, 10, 19), 'stamp': datetime(2026, 10, 19, 12, 34, 56, 1),
                   'offset': datetime(2026, 10, 19, 12, 34, 56, 123456, timezone(timedelta(hours=8))),
                   'active': False, 'metadata': {'a': 1}}
    assert cursor.description[0][0] == 'alias'
    assert cursor.connection is connection
    cursor.close()
    cursor.close()
    assert result.closed


def test_bound_types_do_not_round_decimal_or_timestamp(java):
    module = adapter()
    statement = Statement()
    connection = module._Connection(RawConnection([statement]), 17)
    cursor = connection.cursor()
    values = [Decimal('1.00000000000000000001'), 2 ** 80, datetime(2026, 1, 1, 1, 2, 3, 1),
              datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=8))), date(2026, 1, 1), False, None]
    cursor.execute('SELECT ' + ','.join(['%s'] * len(values)), values)
    assert str(statement.bound[0][1]) == '1.00000000000000000001'
    assert str(statement.bound[1][1]) == '1208925819614629174706176'
    assert statement.bind_methods[2] == 'setObject'
    assert isinstance(statement.bound[2][1], java('java.time.LocalDateTime'))
    assert statement.bound[2][1].getNano() == 1000
    assert str(statement.bound[3][1]).endswith('+08:00')
    assert str(statement.bound[4][1]) == '2026-01-01'


def test_real_jdbc_binds_naive_timestamp_with_explicit_type_and_preserves_aware_offset(java):
    import jpype
    module = adapter()
    unsafe_field = java('sun.misc.Unsafe').class_.getDeclaredField('theUnsafe')
    unsafe_field.setAccessible(True)
    unsafe = unsafe_field.get(None)
    statement = unsafe.allocateInstance(java('org.postgresql.jdbc.PgPreparedStatement').class_)
    provider = jpype.JProxy('org.postgresql.core.Provider', dict(get=lambda: java('java.util.TimeZone').getTimeZone('UTC')))
    timestamp_utils = java('org.postgresql.jdbc.TimestampUtils')(False, provider)
    connection = jpype.JProxy('org.postgresql.core.BaseConnection', dict(getTimestampUtils=lambda: timestamp_utils))
    connection_field = java('org.postgresql.jdbc.PgStatement').class_.getDeclaredField('connection')
    connection_field.setAccessible(True)
    connection_field.set(statement, connection)
    registry = jpype.JProxy('org.postgresql.core.v3.TypeTransferModeRegistry', dict(useBinaryForSend=lambda oid: False, useBinaryForReceive=lambda oid: False))
    parameter_constructor = java('org.postgresql.core.v3.SimpleParameterList').class_.getDeclaredConstructors()[0]
    parameter_constructor.setAccessible(True)
    parameters = parameter_constructor.newInstance(java('java.lang.Integer')(2), registry)
    parameter_field = java('org.postgresql.jdbc.PgPreparedStatement').class_.getDeclaredField('preparedParameters')
    parameter_field.setAccessible(True)
    parameter_field.set(statement, parameters)
    module._bind(statement, 1, datetime(2026, 1, 1, 8, 0, 0, 123456))
    module._bind(statement, 2, datetime(2026, 1, 1, 8, 0, 0, 123456, timezone(timedelta(hours=8))))
    assert list(parameters.getTypeOIDs()) == [1114, 1184]
    assert '2026-01-01 08:00:00.123456' in str(parameters.toString(1, False))
    assert '2026-01-01 08:00:00.123456+08' in str(parameters.toString(2, False))


def test_query_failure_closes_statement_and_redacts_driver_error(java):
    from app.core import AppError
    module = adapter()
    statement = Statement(fail=True)
    connection = module._Connection(RawConnection([statement]), 17)
    with pytest.raises(AppError) as failure:
        connection.cursor().execute('SELECT 1')
    assert 'must-not-leak' not in str(failure.value)
    assert statement.closed
    connection.rollback()
    connection.close()
    connection.close()
    assert connection._raw.closes == 1


def test_unknown_complex_values_are_rejected_instead_of_stringified(java):
    from app.core import AppError
    module = adapter()
    result = Result([('shape', 1111, 'geometry')], [[java('java.lang.Object')()]])
    cursor = module._Connection(RawConnection([Statement(result)]), 17).cursor()
    cursor.execute('SELECT shape')
    with pytest.raises(AppError):
        cursor.fetchall()


@pytest.mark.parametrize('options', [
    {}, {'sslmode': 'prefer'}, {'sslmode': 'allow'},
    {'sslmode': 'verify-ca'}, {'sslmode': 'verify-ca', 'sslrootcert': ''},
    {'sslmode': 'verify-full'}, {'sslmode': 'verify-full', 'sslrootcert': ''},
])
def test_connect_refuses_implicit_or_unsupported_tls_modes_before_loading_driver(monkeypatch, options):
    from app.core import AppError
    module = adapter()

    def unexpected_driver():
        raise AssertionError('invalid transport must fail before loading the driver')

    monkeypatch.setattr(module, '_driver', unexpected_driver)
    with pytest.raises(AppError) as failure:
        module.connect(options, 17)
    assert failure.value.code == 'SOURCE_TLS_REQUIRED'


@pytest.mark.parametrize(('mode', 'certificate'), [
    ('disable', '/certificates/source.pem'), ('require', None),
    ('require', '/certificates/source.pem'), ('verify-ca', '/certificates/source.pem'),
    ('verify-full', '/certificates/source.pem'),
])
def test_explicit_transport_properties_preserve_readonly_transaction_and_timeouts(monkeypatch, mode, certificate):
    module = adapter()
    raw = RawConnection([
        Statement(),
        Statement(Result([('transaction_isolation', 12, 'text')], [['repeatable read']])),
        Statement(Result([('transaction_read_only', 12, 'text')], [['on']])),
    ])
    configuration = []
    raw.setAutoCommit = lambda enabled: configuration.append(('autocommit', enabled))
    raw.setReadOnly = lambda enabled: configuration.append(('readonly', enabled))

    class Properties(dict):
        def setProperty(self, name, value):
            self[name] = value

    properties = Properties()

    class Driver:
        def connect(self, url, provided):
            assert url == 'jdbc:postgresql://db.test:5432/app'
            assert provided['sslmode'] == mode
            assert provided['user'] == 'reader'
            assert provided['password'] == 'private'
            assert provided['socketTimeout'] == '17'
            assert provided['connectTimeout'] == '4'
            if mode == 'disable':
                assert provided['ssl'] == 'false'
                assert 'sslrootcert' not in provided
            elif mode == 'require':
                assert 'ssl' not in provided
                assert 'sslrootcert' not in provided
            else:
                assert provided['sslrootcert'] == '/certificates/source.pem'
                assert provided.get('ssl') != 'false'
            return raw

    monkeypatch.setattr(module, '_driver', lambda: Driver())
    monkeypatch.setattr(module, '_java', lambda name: lambda: properties)
    options = {'host': 'db.test', 'port': 5432, 'dbname': 'app',
               'user': 'reader', 'password': 'private', 'connect_timeout': 4, 'sslmode': mode}
    if certificate is not None:
        options['sslrootcert'] = certificate
    connection = module.connect(options, 17)
    assert configuration == [('autocommit', False)]
    assert raw.calls == ['SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY',
                         'SHOW transaction_isolation', 'SHOW transaction_read_only']
    assert raw.closes == 0
    connection.rollback()
    connection.close()
    assert raw.rollbacks == 1
    assert raw.closes == 1


def test_require_does_not_retry_plaintext_when_server_refuses_tls(monkeypatch, caplog):
    from app.core import AppError
    module = adapter()
    attempts = []

    class Properties(dict):
        def setProperty(self, name, value):
            self[name] = value

    class TLSRefused(RuntimeError):
        def getSQLState(self):
            return '08004'

    class Driver:
        def connect(self, url, properties):
            attempts.append(dict(properties))
            raise TLSRefused('SERVER_DOES_NOT_SUPPORT_SSL private-password')

    monkeypatch.setattr(module, '_driver', lambda: Driver())
    monkeypatch.setattr(module, '_java', lambda name: Properties)
    with pytest.raises(AppError) as failure:
        module.connect({'host': 'db.test', 'dbname': 'app', 'user': 'reader',
                        'password': 'private-password', 'sslmode': 'require'}, 17)

    assert failure.value.code == 'SOURCE_QUERY_FAILED'
    assert len(attempts) == 1
    assert attempts[0]['sslmode'] == 'require'
    assert 'ssl' not in attempts[0]
    assert 'sslrootcert' not in attempts[0]
    assert 'private-password' not in failure.value.message
    assert 'private-password' not in caplog.text


def test_gauss505_sets_transaction_readonly_without_changing_forbidden_session_default(monkeypatch):
    module = adapter()
    raw = RawConnection([
        Statement(),
        Statement(Result([('transaction_isolation', 12, 'text')], [['repeatable read']])),
        Statement(Result([('transaction_read_only', 12, 'text')], [['on']])),
    ])
    autocommit_values = []
    raw.setAutoCommit = autocommit_values.append

    class ForbiddenSessionDefault(RuntimeError):
        def getSQLState(self):
            return '55P02'

        def getErrorCode(self):
            return 13479

    def forbidden_readonly(enabled):
        raise ForbiddenSessionDefault('default_transaction_read_only cannot be changed now')

    raw.setReadOnly = forbidden_readonly
    properties = SimpleNamespace(setProperty=lambda name, value: None)
    monkeypatch.setattr(module, '_driver', lambda: SimpleNamespace(connect=lambda url, provided: raw))
    monkeypatch.setattr(module, '_java', lambda name: lambda: properties)
    connection = module.connect({'host': 'db.test', 'port': 5432, 'dbname': 'app',
                                 'user': 'reader', 'password': 'private', 'sslmode': 'disable'}, 17)
    assert autocommit_values == [False]
    assert raw.calls == ['SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY',
                         'SHOW transaction_isolation', 'SHOW transaction_read_only']
    assert raw.closes == 0
    connection.rollback()
    connection.close()
    assert raw.rollbacks == 1
    assert raw.closes == 1


def test_timestamp_submicrosecond_precision_is_not_silently_truncated():
    from app.core import AppError
    class Timestamp:
        def toLocalDateTime(self):
            return '2026-10-19T12:34:56.123456789'
    result = Result([('stamp', 93, 'timestamp')], [[Timestamp()]], [['2026-10-19 12:34:56.123456789']])
    result.next()
    with pytest.raises(AppError) as failure:
        adapter()._value(result, 1, 93, 'timestamp')
    assert failure.value.code == 'INVALID_SOURCE_VALUE'


@pytest.mark.parametrize(('kind', 'name', 'text'), [
    (91, 'date', 'infinity'), (91, 'date', '-infinity'), (91, 'date', '0001-01-01 BC'),
    (93, 'timestamp', 'infinity'), (93, 'timestamp', '0001-01-01 00:00:00 BC'),
])
def test_temporal_infinity_and_bc_are_rejected_without_using_normalized_java_value(kind, name, text):
    from app.core import AppError
    class NormalizedJavaValue:
        def __str__(self):
            return '8994-08-16'

        def toLocalDateTime(self):
            return '0001-01-01T00:00:00'
    result = Result([('value', kind, name)], [[NormalizedJavaValue()]], [[text]])
    result.next()
    with pytest.raises(AppError) as failure:
        adapter()._value(result, 1, kind, name)
    assert failure.value.code == 'INVALID_SOURCE_VALUE'


@pytest.mark.parametrize('mode', ['disable', 'require', 'verify-ca', 'verify-full'])
def test_transaction_validation_rejects_writable_session_and_closes_connection(monkeypatch, mode):
    from app.core import AppError
    module = adapter()
    statements = [Statement(),
                  Statement(Result([('transaction_isolation', 12, 'text')], [['repeatable read']])),
                  Statement(Result([('transaction_read_only', 12, 'text')], [['off']]))]
    raw = RawConnection(statements)
    raw.setAutoCommit = lambda enabled: None
    raw.setReadOnly = lambda enabled: None
    class Properties(dict):
        def setProperty(self, name, value):
            self[name] = value
    properties = Properties()
    class Driver:
        def connect(self, url, provided):
            assert provided['sslmode'] == mode
            if mode in {'verify-ca', 'verify-full'}:
                assert provided['sslrootcert'] == '/certificates/source.pem'
            elif mode == 'disable':
                assert provided['ssl'] == 'false'
                assert 'sslrootcert' not in provided
            else:
                assert 'ssl' not in provided
                assert 'sslrootcert' not in provided
            assert provided['socketTimeout'] == '17'
            assert provided['connectTimeout'] == '10'
            assert 'password' not in url
            return raw
    monkeypatch.setattr(module, '_driver', lambda: Driver())
    monkeypatch.setattr(module, '_java', lambda name: lambda: properties)
    with pytest.raises(AppError) as failure:
        module.connect({'host': 'db.test', 'port': 5432, 'dbname': 'app', 'user': 'reader', 'password': 'private',
                        'sslmode': mode, 'sslrootcert': '/certificates/source.pem'}, 17)
    assert failure.value.code == 'SOURCE_READ_ONLY_REQUIRED'
    assert raw.calls == ['SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY',
                         'SHOW transaction_isolation', 'SHOW transaction_read_only']
    assert raw.closes == 1


def test_first_request_thread_attaches_to_jvm_as_daemon(monkeypatch):
    module = adapter()
    jar = Path(__file__).resolve()
    monkeypatch.setenv('OPS_GAUSSDB_JDBC_JAR', str(jar))
    monkeypatch.setattr(module, '_LOADED_JAR', None)
    state = {'started': False, 'daemon': False, 'options': {}, 'arguments': ()}
    class Thread:
        @staticmethod
        def detach():
            state['daemon'] = False

        @staticmethod
        def attachAsDaemon():
            state['daemon'] = True
    def start_jvm(*arguments, **options):
        state['started'] = True
        state['options'] = options
        state['arguments'] = arguments
        state['daemon'] = False
    fake = SimpleNamespace(isJVMStarted=lambda: state['started'], startJVM=start_jvm,
                           java=SimpleNamespace(lang=SimpleNamespace(Thread=Thread)),
                           JClass=lambda name: lambda: 'driver instance')
    monkeypatch.setitem(sys.modules, 'jpype', fake)
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(module._driver).result(timeout=5) == 'driver instance'
    assert state['daemon'], 'the request thread must not keep the JVM alive at process exit'
    assert state['options']['interrupt'] is False
    assert state['options']['convertStrings'] is False
    assert '-Duser.timezone=UTC' in state['arguments']
