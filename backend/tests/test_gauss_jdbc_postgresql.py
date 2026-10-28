"""Optional adapter checks with a PostgreSQL JDBC JAR and an isolated ops_test DB.

This verifies the adapter and TLS behavior; PostgreSQL is not GaussDB acceptance.
"""
import os
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest


@pytest.fixture
def jdbc_source(monkeypatch):
    if os.getenv('OPS_TEST_GAUSS_JDBC') != '1':
        pytest.skip('requires isolated PostgreSQL, JRE and a PostgreSQL-compatible JDBC JAR')
    import psycopg
    from psycopg import sql
    from psycopg.types.json import Jsonb
    from sqlalchemy.engine import make_url
    from app.settings import Settings

    url = make_url(os.environ['OPS_TEST_DATABASE_URL'])
    assert url.database == 'ops_test', 'never run against a business database'
    ca = Path(os.environ['OPS_TEST_PG_CA']).resolve()
    options = dict(host=url.host, port=url.port or 5432, dbname=url.database,
                   user=url.username, password=url.password, sslmode='verify-full', sslrootcert=str(ca))
    table = 'jdbc_' + uuid4().hex
    stamp = datetime(2026, 10, 19, 2, 3, 4, 123456, tzinfo=timezone.utc)
    naive = datetime(2026, 10, 19, 10, 3, 4, 123456)
    amount = Decimal('123456789012345678901234567890.123456789')
    with psycopg.connect(**options) as db:
        db.execute(sql.SQL('CREATE TABLE {} (id bigint PRIMARY KEY, filename text, url text, updated timestamptz, local_stamp timestamp, day date, amount numeric, active boolean, payload jsonb)').format(sql.Identifier(table)))
        with db.cursor() as cursor:
            cursor.executemany(sql.SQL('INSERT INTO {} VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)').format(sql.Identifier(table)),
                               [(index, f'{index}.pdf', 'https://files.example/file', stamp, naive, date(2026, 10, 19), amount, False, Jsonb({'key': 1})) for index in range(1, 1002)])
    monkeypatch.setenv('OPS_GAUSSDB_VENDOR_DRIVER', 'jdbc')
    connection = {'type': 'gaussdb', '_settings': Settings(ca_dir=ca.parent),
                  'config': {'host': url.host, 'port': url.port or 5432, 'database': url.database,
                             'username': url.username, 'ca_bundle_name': ca.name},
                  'secrets': {'password': url.password}}
    try:
        yield connection, table, options, stamp, naive, amount
    finally:
        with psycopg.connect(**options) as db:
            db.execute(sql.SQL('DROP TABLE {}').format(sql.Identifier(table)))


def test_jdbc_bound_queries_aliases_precision_and_streaming(jdbc_source):
    from app.integrations.sources import iter_metadata_rows, iter_source_rows, source_preview
    connection, table, _, stamp, naive, amount = jdbc_source
    sql = f'SELECT id AS business_id, filename, url, updated, local_stamp, day, amount, active FROM "{table}" WHERE id > :floor AND filename LIKE \'%.pdf\' AND payload ? :json_key'
    parameters = {'floor': 0, 'json_key': 'key'}
    mapping = {'business_key': 'business_id', 'file_name': 'filename', 'file_url': 'url', 'updated_at': 'updated'}
    preview = source_preview(connection, sql, parameters, mapping, 'download', limit=2)
    assert preview['mapping_valid'] and preview['truncated']
    assert preview['rows'][0]['amount'] == str(amount)
    assert preview['rows'][0]['active'] is False
    assert preview['rows'][0]['local_stamp'] == naive.isoformat()
    pages = list(iter_source_rows(connection, {'sql': sql, 'parameters': parameters, 'mapping': mapping,
                                             'start_at': '2026-10-19T00:00:00+00:00', 'timezone': 'Asia/Shanghai'}))
    assert [len(rows) for rows, _, _ in pages] == [500, 500, 1]
    assert [row['business_id'] for rows, _, _ in pages for row in rows] == list(range(1, 1002))
    assert pages[0][0][0]['amount'] == amount
    assert pages[0][0][0]['updated'] == stamp
    assert list(iter_source_rows(connection, {'sql': sql, 'parameters': parameters, 'mapping': mapping,
                                             'start_at': '2026-10-19T00:00:00+00:00'}, cursor=pages[-1][1])) == []
    rows = list(iter_metadata_rows(connection, sql, parameters))
    assert len(rows) == 1001
    assert rows[0]['day'] == date(2026, 10, 19)
    assert rows[0]['local_stamp'] == naive


def test_jdbc_transaction_is_readonly_and_uses_one_snapshot(jdbc_source):
    import psycopg
    from psycopg import sql
    from app.core import AppError
    from app.integrations.sources import source_session
    connection, table, options, *_ = jdbc_source
    with source_session(connection) as cursor:
        cursor.execute(f'SELECT count(*) AS count FROM "{table}"')
        assert cursor.fetchall()[0]['count'] == 1001
        with psycopg.connect(**options) as db:
            db.execute(sql.SQL('INSERT INTO {} (id) VALUES (1002)').format(sql.Identifier(table)))
        cursor.execute(f'SELECT count(*) AS count FROM "{table}"')
        assert cursor.fetchall()[0]['count'] == 1001
    with pytest.raises(AppError):
        with source_session(connection) as cursor:
            cursor.execute(f'UPDATE "{table}" SET active = true')
    with psycopg.connect(**options) as db:
        assert db.execute(sql.SQL('SELECT count(*) FROM {} WHERE active').format(sql.Identifier(table))).fetchone()[0] == 0


def test_jdbc_verify_full_rejects_wrong_hostname(jdbc_source):
    from app.core import AppError
    from app.integrations.sources import test_source
    connection, *_ = jdbc_source
    assert test_source(connection)['ok']
    connection['config']['host'] = 'jdbc-wrong'
    with pytest.raises(AppError):
        test_source(connection)


def test_jdbc_query_deadline_is_enforced(jdbc_source):
    from app.core import AppError
    from app.integrations.sources import source_session
    connection, *_ = jdbc_source
    connection['_settings'].sql_timeout_seconds = 1
    started = time.monotonic()
    query_started = False
    with pytest.raises(AppError):
        with source_session(connection) as cursor:
            query_started = True
            cursor.execute('SELECT pg_sleep(5)')
            cursor.fetchall()
    assert query_started, 'the timeout check must reach query execution'
    assert time.monotonic() - started < 5


@pytest.mark.parametrize('literal', ["DATE 'infinity'", "DATE '10001-01-01'", "TIMESTAMP '0001-01-01 BC'"])
def test_jdbc_rejects_unrepresentable_temporal_values(jdbc_source, literal):
    from app.core import AppError
    from app.integrations.sources import source_session
    connection, *_ = jdbc_source
    with source_session(connection) as cursor:
        cursor.execute(f'SELECT {literal} AS stamp')
        with pytest.raises(AppError):
            cursor.fetchall()
