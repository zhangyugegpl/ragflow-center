"""JDBC failures must be actionable without exposing connection or query secrets."""

import logging

import pytest

from app.core import AppError
from app.integrations import gauss_jdbc


LOGGER = 'app.integrations.gauss_jdbc'


class JDBCError(Exception):
    def __init__(self, message='vendor diagnostic', state='08001', code=8123, cause=None, next_error=None):
        super().__init__(message)
        self.state, self.code, self.cause, self.next_error = state, code, cause, next_error
        self.state_reads = 0

    def getSQLState(self):
        self.state_reads += 1
        return self.state

    def getErrorCode(self):
        return self.code

    def getCause(self):
        return self.cause

    def getNextException(self):
        return self.next_error


class Properties(dict):
    def setProperty(self, key, value):
        self[key] = value


class Statement:
    def __init__(self, error, fail_at='execute'):
        self.error, self.fail_at, self.closed = error, fail_at, False

    def setQueryTimeout(self, timeout):
        if self.fail_at == 'query_timeout':
            raise self.error

    def setFetchSize(self, size):
        pass

    def setString(self, index, value):
        pass

    def execute(self):
        raise self.error

    def close(self):
        self.closed = True


class RawConnection:
    def __init__(self, statement=None, error=None, fail_at=None):
        self.statement, self.error, self.fail_at = statement, error, fail_at
        self.closed = False

    def prepareStatement(self, *args):
        return self.statement

    def setAutoCommit(self, value):
        if self.fail_at == 'set_autocommit':
            raise self.error

    def setReadOnly(self, value):
        if self.fail_at == 'set_readonly':
            raise self.error

    def close(self):
        self.closed = True


def diagnostic_records(caplog):
    return [record for record in caplog.records if record.name == LOGGER]


def diagnostic_text(caplog):
    return ' '.join(record.getMessage() for record in diagnostic_records(caplog))


def assert_public_failure(error, stage, state=None):
    assert error.code == 'SOURCE_QUERY_FAILED'
    assert error.status == 502
    assert stage in error.message
    if state:
        assert state in error.message


def test_connect_diagnostic_has_sqlstate_vendor_code_and_cause_without_public_raw_message(caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    error = JDBCError('remote handshake ended', cause=EOFError('unexpected end of stream'))
    failure = gauss_jdbc._failure(error, stage='connect', include_message=True)

    assert_public_failure(failure, 'connect', '08001')
    assert 'remote handshake ended' not in failure.message
    logged = diagnostic_text(caplog)
    assert 'connect' in logged and '08001' in logged and '8123' in logged
    assert 'JDBCError' in logged and 'EOFError' in logged
    assert 'remote handshake ended' in logged
    assert all(record.levelno == logging.WARNING for record in diagnostic_records(caplog))


def test_diagnostic_masks_credentials_explicit_redactions_and_log_line_injection(caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    message = ('server private-db.internal rejected private-reader using given-passphrase; '
               'password=hidden-password token:hidden-token secret=hidden-secret\r\n'
               'FORGED LOG ENTRY ' + 'x' * 64000)
    failure = gauss_jdbc._failure(JDBCError(message), stage='connect', include_message=True,
                                 redactions=('private-db.internal', 'private-reader', 'given-passphrase'))

    logged = diagnostic_text(caplog)
    for secret in ('private-db.internal', 'private-reader', 'given-passphrase',
                   'hidden-password', 'hidden-token', 'hidden-secret'):
        assert secret not in logged
        assert secret not in failure.message
    assert len(logged) < 10000
    assert all('\r' not in record.getMessage() and '\n' not in record.getMessage()
               for record in diagnostic_records(caplog))


def test_unknown_query_failures_log_metadata_only(caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    error = JDBCError('private_business_sql password=must-not-leak bound=private-value', state='42601')
    failure = gauss_jdbc._failure(error, stage='query.execute')

    assert_public_failure(failure, 'query.execute', '42601')
    logged = diagnostic_text(caplog)
    assert '42601' in logged and '8123' in logged
    for secret in ('private_business_sql', 'must-not-leak', 'private-value'):
        assert secret not in logged
        assert secret not in failure.message


def test_exception_chains_are_deduplicated_and_bounded_even_with_cycles(caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    errors = [JDBCError(f'node-{index:02}', code=9000 + index) for index in range(20)]
    for index, error in enumerate(errors):
        error.cause = errors[(index + 1) % len(errors)]
        error.next_error = error.cause

    failure = gauss_jdbc._failure(errors[0], stage='connect', include_message=True)

    assert_public_failure(failure, 'connect', '08001')
    visited = [error for error in errors if error.state_reads]
    assert 1 <= len(visited) <= 8
    assert all(error.state_reads == 1 for error in visited)
    assert 'node-00' in diagnostic_text(caplog)
    assert 'node-19' not in diagnostic_text(caplog)


def test_next_sql_exception_branch_is_captured_alongside_non_sql_cause(caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    next_error = JDBCError('follow-up diagnostic', state='57P01', code=9012)
    error = JDBCError('primary diagnostic', cause=EOFError('socket closed'), next_error=next_error)
    failure = gauss_jdbc._failure(error, stage='connect', include_message=True)

    assert_public_failure(failure, 'connect', '08001')
    logged = diagnostic_text(caplog)
    assert 'EOFError' in logged
    assert '57P01' in logged and '9012' in logged
    assert 'follow-up diagnostic' in logged


def test_broken_vendor_diagnostic_getters_cannot_replace_original_failure(caplog):
    class BrokenError(JDBCError):
        def getSQLState(self):
            raise RuntimeError('broken state getter')

        def getErrorCode(self):
            raise RuntimeError('broken code getter')

        def getCause(self):
            raise RuntimeError('broken cause getter')

        def getNextException(self):
            raise RuntimeError('broken next getter')

    caplog.set_level(logging.WARNING, logger=LOGGER)
    failure = gauss_jdbc._failure(BrokenError(), stage='connect')
    assert_public_failure(failure, 'connect')
    assert 'BrokenError' in diagnostic_text(caplog)


@pytest.mark.parametrize('stage', ['driver_load', 'connect', 'set_autocommit'])
def test_connect_reports_exact_failing_initialization_stage(monkeypatch, caplog, stage):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    error = JDBCError('handshake for private-reader password=private-password', cause=EOFError('closed'))
    raw = RawConnection(error=error, fail_at=stage)

    class Driver:
        def connect(self, url, properties):
            assert properties['ssl'] == 'false'
            if stage == 'connect':
                raise error
            return raw

    def driver():
        if stage == 'driver_load':
            raise error
        return Driver()

    monkeypatch.setattr(gauss_jdbc, '_driver', driver)
    monkeypatch.setattr(gauss_jdbc, '_java', lambda name: Properties)
    with pytest.raises(AppError) as raised:
        gauss_jdbc.connect({'host': 'private-db.internal', 'port': 20002, 'dbname': 'private-database',
                            'user': 'private-reader', 'password': 'private-password', 'sslmode': 'disable'}, 17)

    assert_public_failure(raised.value, stage, '08001')
    logged = diagnostic_text(caplog)
    assert stage in logged and '08001' in logged and 'EOFError' in logged
    assert 'private-reader' not in logged and 'private-password' not in logged
    if stage == 'set_autocommit':
        assert raw.closed


@pytest.mark.parametrize(('sql', 'parameters', 'operation'), [
    ('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY', None, 'set_transaction'),
    ('SHOW transaction_isolation', None, 'read_isolation'),
    ('SHOW transaction_read_only', None, 'read_only'),
    ("SELECT set_config('statement_timeout', %s, true)", ('17000',), 'statement_timeout'),
    ('SELECT 1 AS connection_test', None, 'connection_test'),
])
def test_fixed_initialization_sql_reports_operation_and_vendor_message(caplog, sql, parameters, operation):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    error = JDBCError('unsupported fixed initialization operation', state='42601')
    statement = Statement(error)
    cursor = gauss_jdbc._Connection(RawConnection(statement), 17).cursor()
    with pytest.raises(AppError) as raised:
        cursor.execute(sql, parameters)

    assert_public_failure(raised.value, operation + '.execute', '42601')
    logged = diagnostic_text(caplog)
    assert operation + '.execute' in logged
    assert 'unsupported fixed initialization operation' in logged
    assert 'unsupported fixed initialization operation' not in raised.value.message
    assert statement.closed


def test_cursor_identifies_timeout_setup_failure_before_sql_execution(caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    statement = Statement(JDBCError('driver timeout not supported', state='0A000'), fail_at='query_timeout')
    cursor = gauss_jdbc._Connection(RawConnection(statement), 17).cursor()
    with pytest.raises(AppError) as raised:
        cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')

    assert_public_failure(raised.value, 'set_transaction.query_timeout', '0A000')
    assert 'set_transaction.query_timeout' in diagnostic_text(caplog)
    assert statement.closed


@pytest.mark.parametrize('error', [
    JDBCError('SELECT private_column FROM private_table; bound=private-value password=must-not-leak', state='42601'),
    RuntimeError('SELECT private_column FROM private_table; bound=private-value password=must-not-leak'),
])
def test_generic_business_sql_and_bound_values_are_never_logged_or_returned(caplog, error):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    statement = Statement(error)
    cursor = gauss_jdbc._Connection(RawConnection(statement), 17).cursor()
    with pytest.raises(AppError) as raised:
        cursor.execute('SELECT private_column FROM private_table WHERE private_key = %s', ('private-value',))

    assert_public_failure(raised.value, 'query.execute')
    logged = diagnostic_text(caplog)
    assert 'query.execute' in logged
    for secret in ('private_column', 'private_table', 'private_key', 'private-value', 'must-not-leak'):
        assert secret not in logged
        assert secret not in raised.value.message
    assert statement.closed


@pytest.mark.parametrize('pending_failure', [True, False])
def test_source_session_cleanup_preserves_primary_failure_and_still_closes(monkeypatch, pending_failure):
    from app.integrations import sources
    from app.settings import Settings

    calls = []
    primary_error = AppError('SOURCE_QUERY_FAILED', 'primary query diagnostic', 502)
    cleanup_error = AppError('SOURCE_QUERY_FAILED', 'rollback diagnostic', 502)

    class Cursor:
        def execute(self, sql, parameters):
            calls.append('set_timeout')

        def close(self):
            calls.append('cursor_closed')

    class Connection:
        def cursor(self):
            return Cursor()

        def rollback(self):
            calls.append('rollback')
            raise cleanup_error

        def close(self):
            calls.append('connection_closed')

    def connect(options, timeout):
        assert options['sslmode'] == 'disable'
        return Connection()

    monkeypatch.setenv('OPS_GAUSSDB_VENDOR_DRIVER', 'jdbc')
    monkeypatch.setenv('OPS_GAUSSDB_SSLMODE', 'disable')
    monkeypatch.setattr(gauss_jdbc, 'connect', connect)
    connection = {'id': 'approved-test-source', 'type': 'gaussdb', '_settings': Settings(),
                  'config': {'host': 'db.test', 'port': 20002, 'database': 'app', 'username': 'reader'},
                  'secrets': {'password': 'private'}}

    with pytest.raises(AppError) as raised:
        with sources.source_session(connection):
            if pending_failure:
                raise primary_error

    assert raised.value is (primary_error if pending_failure else cleanup_error)
    assert calls == ['set_timeout', 'cursor_closed', 'rollback', 'connection_closed']
