import psycopg
import pymysql
import pytest

from app.core import AppError
from app.settings import Settings


@pytest.mark.parametrize('failure,retryable', [
    (psycopg.errors.ConnectionFailure('private-token'), True),
    (psycopg.errors.QueryCanceled('private-token'), True),
    (psycopg.errors.SerializationFailure('private-token'), True),
    (psycopg.errors.DeadlockDetected('private-token'), True),
    (psycopg.errors.SyntaxError('private-token'), False),
    (psycopg.errors.InvalidPassword('private-token'), False),
    (psycopg.OperationalError('private-token'), False),
])
def test_postgresql_source_failure_preserves_only_structured_retry_class(monkeypatch, failure, retryable):
    from app.integrations.sources import source_session
    monkeypatch.setattr(psycopg, 'connect', lambda **_kwargs: (_ for _ in ()).throw(failure))
    settings = Settings()
    with pytest.raises(AppError) as caught:
        with source_session({'type': 'postgresql', '_settings': settings,
                             'config': {'host': 'source.test', 'database': 'source', 'username': 'reader', 'sslmode': 'disable'}}):
            pytest.fail('failed connection yielded a cursor')
    assert getattr(caught.value, 'retryable', None) is retryable
    assert 'private-token' not in str(caught.value)


@pytest.mark.parametrize('code,retryable', [
    (2002, True), (2003, True), (2006, True), (2013, True), (2055, True),
    (1205, True), (1213, True), (3024, True),
    (1045, False), (1064, False), (1146, False), (2026, False), (9999, False),
])
def test_mysql_source_error_code_distinguishes_transport_timeout_and_permanent_errors(monkeypatch, code, retryable):
    from app.integrations.sources import source_session
    failure = pymysql.OperationalError(code, 'private-token')
    monkeypatch.setattr(pymysql, 'connect', lambda **_kwargs: (_ for _ in ()).throw(failure))
    with pytest.raises(AppError) as caught:
        with source_session({'type': 'mysql', '_settings': Settings(),
                             'config': {'host': 'source.test', 'database': 'source', 'username': 'reader', 'sslmode': 'disable'}}):
            pytest.fail('failed connection yielded a cursor')
    assert getattr(caught.value, 'retryable', None) is retryable
    assert 'private-token' not in str(caught.value)


@pytest.mark.parametrize('state,retryable', [
    ('08006', True), ('08001', True), ('57014', True), ('40001', True), ('40P01', True),
    ('42601', False), ('28P01', False), (None, False),
])
def test_jdbc_sqlstate_classification_never_parses_vendor_messages(state, retryable):
    from app.integrations.gauss_jdbc import _failure
    from test_gauss_diagnostics import JDBCError
    error = _failure(JDBCError('private-token', state=state))
    assert getattr(error, 'retryable', None) is retryable
    assert 'private-token' not in str(error)


def test_jdbc_authentication_cause_prevents_retry_of_generic_connection_wrapper():
    from app.integrations.gauss_jdbc import _failure
    from test_gauss_diagnostics import JDBCError
    error = _failure(JDBCError(state='08001', cause=JDBCError(state='28P01')))
    assert getattr(error, 'retryable', None) is False
