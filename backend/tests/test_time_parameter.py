from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, timezone
import re
import sqlite3

import pytest

from app.core import AppError
from app.integrations import sources


def time_source():
    return {
        'sql': 'SELECT id, updated, filename, url FROM data WHERE updated >= :last_run_time AND tenant = :tenant',
        'time_parameter': 'last_run_time',
        'parameters': {'last_run_time': '2026-01-01 08:00:00.123456', 'tenant': 7},
        'timezone': 'Asia/Shanghai',
        'mapping': {'business_key': 'id', 'updated_at': 'updated', 'file_name': 'filename', 'file_url': 'url'},
        'page_size': 2,
    }


def test_time_parameter_validates_initial_database_datetime_and_legacy_is_optional():
    source = time_source()
    before = deepcopy(source)
    sources.validate_time_parameter(source, 'postgresql')
    assert source == before
    sources.validate_time_parameter({'sql': 'SELECT 1'}, 'postgresql')


@pytest.mark.parametrize(('field', 'value'), [
    ('time_parameter', '_ops_start'),
    ('time_parameter', 'last_run_time OR 1=1'),
    ('time_parameter', ''),
    ('time_parameter', 123),
    ('sql', "SELECT ':last_run_time' AS id -- :last_run_time"),
    ('sql', 'SELECT id FROM data WHERE updated >= :last_run_time_extra'),
    ('parameters', {'last_run_time': 1700000000, 'tenant': 7}),
    ('parameters', {'last_run_time': '2026-02-30 08:00:00', 'tenant': 7}),
    ('parameters', {'last_run_time': '2026-01-01 08:00:00.1234567', 'tenant': 7}),
    ('parameters', {'tenant': 7}),
    ('timezone', 'Invalid/Zone'),
])
def test_time_parameter_rejects_invalid_names_missing_placeholder_and_invalid_datetime(field, value):
    source = time_source()
    source[field] = value
    with pytest.raises(AppError) as failure:
        sources.validate_time_parameter(source, 'postgresql')
    assert failure.value.status == 422


def test_parse_source_time_interprets_local_datetimes_and_preserves_microseconds():
    local = sources.parse_source_time('2026-01-01 08:00:00.123456')
    assert local.isoformat() == '2026-01-01T08:00:00.123456+08:00'
    assert sources.parse_source_time('2026-01-01T00:00:00.123456Z').astimezone(timezone.utc).isoformat() == '2026-01-01T00:00:00.123456+00:00'


class DatabaseCursor:
    """Use SQLite to exercise the generated predicates without a business database."""

    def __init__(self, rows, timestamp_type=1114, timestamp_name=None):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.execute('CREATE TABLE data(id INTEGER, updated TEXT, filename TEXT, url TEXT, tenant INTEGER)')
        self.db.executemany('INSERT INTO data VALUES (?, ?, ?, ?, ?)', rows)
        self.timestamp_type = timestamp_type
        self.timestamp_name = timestamp_name
        self.aware_timestamp = timestamp_type in {1184, 2014} or timestamp_name == 'timestamptz'
        self.calls = []
        self.description = None

    def execute(self, sql, params=None):
        self.calls.append((sql, deepcopy(params)))
        if sql.startswith("SELECT set_config('TimeZone'") or sql.startswith('SET SESSION time_zone'):
            self.rows = []
            return
        sql = re.sub(r'%\(([A-Za-z_][A-Za-z0-9_]*)\)s', r':\1', sql)
        values = {}
        for key, value in (params or {}).items():
            if isinstance(value, datetime):
                if self.aware_timestamp and value.tzinfo is not None:
                    value = value.astimezone(timezone.utc).replace(tzinfo=None)
                value = value.isoformat(sep=' ')
            values[key] = value
        result = self.db.execute(sql, values)
        self.description = [(entry[0], self.timestamp_type if entry[0] == 'updated' else None) for entry in result.description]
        self._columns = [(name, kind, self.timestamp_name if name == 'updated' else '') for name, kind in self.description]
        self.rows = [dict(row) for row in result.fetchall()]
        for row in self.rows:
            if row.get('updated') is not None:
                row['updated'] = datetime.fromisoformat(row['updated'])
                if self.aware_timestamp:
                    row['updated'] = row['updated'].replace(tzinfo=timezone.utc)

    def fetchall(self):
        return self.rows


def install_database(monkeypatch, rows, timestamp_type=1114, timestamp_name=None):
    cursor = DatabaseCursor(rows, timestamp_type, timestamp_name)

    @contextmanager
    def session(connection):
        yield cursor

    monkeypatch.setattr(sources, 'source_session', session)
    return cursor


@pytest.mark.parametrize('kind', ['postgresql', 'gaussdb', 'mysql'])
def test_window_is_half_open_and_keeps_dynamic_lower_bound_fixed_across_pages(monkeypatch, kind):
    key = 9007199254740993
    database = install_database(monkeypatch, [
        (key - 1, '2026-01-01 08:00:00.123455', 'before.pdf', 'https://files/before', 7),
        (key, '2026-01-01 08:00:00.123456', 'first.pdf', 'https://files/first', 7),
        (key + 1, '2026-01-01 08:00:00.123456', 'second.pdf', 'https://files/second', 7),
        (key + 2, '2026-01-01 08:00:00.123456', 'third.pdf', 'https://files/third', 7),
        (key + 3, '2026-01-01 09:00:00.123456', 'next.pdf', 'https://files/next', 7),
    ], timestamp_type=12 if kind == 'mysql' else 1114)
    source = time_source()
    before = deepcopy(source)
    window = {'start_at': '2026-01-01T00:00:00.123456+00:00', 'end_at': '2026-01-01T01:00:00.123456+00:00', 'parameter': 'last_run_time'}
    pages = list(sources.iter_source_rows({'type': kind}, source, window=window))
    assert [row['id'] for rows, _, _ in pages for row in rows] == [key, key + 1, key + 2]
    assert pages[0][1]['business_key'] == key + 1
    assert pages[1][1]['updated_at']['value'] == '2026-01-01T08:00:00.123456'
    assert pages[0][2] == pages[1][2]
    assert source == before
    query_calls = [(sql, params) for sql, params in database.calls if 'FROM (' in sql and not sql.rstrip().endswith('LIMIT 0')]
    assert query_calls
    assert all(params['last_run_time'] == datetime(2026, 1, 1, 8, 0, 0, 123456) for _, params in query_calls)
    assert not any('DESC' in sql for sql, _ in database.calls)


def test_window_resume_uses_page_cursor_but_keeps_original_sql_parameter(monkeypatch):
    database = install_database(monkeypatch, [
        (1, '2026-01-01 08:00:00.123456', 'first.pdf', 'https://files/first', 7),
        (2, '2026-01-01 08:00:00.123456', 'second.pdf', 'https://files/second', 7),
        (3, '2026-01-01 08:30:00.654321', 'third.pdf', 'https://files/third', 7),
    ])
    window = {'start_at': '2026-01-01T08:00:00.123456+08:00', 'end_at': '2026-01-01T09:00:00+08:00', 'parameter': 'last_run_time'}
    page_cursor = {'updated_at': {'type': 'datetime', 'value': '2026-01-01T08:00:00.123456'}, 'business_key': 2}
    pages = list(sources.iter_source_rows({'type': 'postgresql'}, time_source(), cursor=page_cursor, window=window))
    assert [row['id'] for rows, _, _ in pages for row in rows] == [3]
    assert all(params['last_run_time'] == datetime(2026, 1, 1, 8, 0, 0, 123456) for sql, params in database.calls if 'FROM (' in sql and not sql.rstrip().endswith('LIMIT 0'))


def test_mysql_timestamp_window_uses_utc_session_and_native_utc_values(monkeypatch):
    database = install_database(monkeypatch, [
        (1, '2026-01-01 00:00:00.123456', 'first.pdf', 'https://files/first', 7),
        (2, '2026-01-01 00:00:00.123456', 'second.pdf', 'https://files/second', 7),
        (3, '2026-01-01 00:00:00.123456', 'third.pdf', 'https://files/third', 7),
        (4, '2026-01-01 01:00:00.123456', 'next.pdf', 'https://files/next', 7),
    ], timestamp_type=7)
    window = {'start_at': '2026-01-01T08:00:00.123456+08:00', 'end_at': '2026-01-01T09:00:00.123456+08:00', 'parameter': 'last_run_time'}
    pages = list(sources.iter_source_rows({'type': 'mysql'}, time_source(), window=window))
    assert [row['id'] for rows, _, _ in pages for row in rows] == [1, 2, 3]
    assert pages[0][0][0]['updated'].isoformat() == '2026-01-01T00:00:00.123456+00:00'
    assert pages[0][1]['updated_at']['value'] == '2026-01-01T00:00:00.123456+00:00'
    assert sources.metadata_values(pages[0][0][0], {'updated': 'updated'}) == {'updated': '2026-01-01T08:00:00.123456+08:00'}
    assert database.calls[0] == ('SET SESSION time_zone = %s', ('+00:00',))
    queries = [(sql, params) for sql, params in database.calls if 'WHERE' in sql and not sql.rstrip().endswith('LIMIT 0')]
    assert all(params['last_run_time'] == datetime(2026, 1, 1, 0, 0, 0, 123456) for _, params in queries)
    resumed = list(sources.iter_source_rows({'type': 'mysql'}, time_source(), window=window, cursor=pages[0][1]))
    assert [row['id'] for rows, _, _ in resumed for row in rows] == [3]


@pytest.mark.parametrize('window', [
    {'start_at': '2026-01-01T08:00:00+08:00', 'end_at': '2026-01-01T09:00:00+08:00', 'parameter': 'tenant'},
    {'start_at': '2026-01-01T09:00:00+08:00', 'end_at': '2026-01-01T08:00:00+08:00', 'parameter': 'last_run_time'},
])
def test_window_rejects_parameter_mismatch_or_reversed_interval_before_connect(monkeypatch, window):
    monkeypatch.setattr(sources, 'source_session', lambda *_: pytest.fail('invalid window must not connect'))
    with pytest.raises(AppError) as failure:
        list(sources.iter_source_rows({'type': 'postgresql'}, time_source(), window=window))
    assert failure.value.status == 422


def test_empty_window_does_not_yield_or_recompute_upper_bound(monkeypatch):
    database = install_database(monkeypatch, [])
    window = {'start_at': '2026-01-01T08:00:00+08:00', 'end_at': '2026-01-01T09:00:00+08:00', 'parameter': 'last_run_time'}
    assert list(sources.iter_source_rows({'type': 'postgresql'}, time_source(), window=window)) == []
    assert not any('DESC' in sql for sql, _ in database.calls)


@pytest.mark.parametrize(('column', 'value'), [('updated', date(2026, 1, 1)), ('id', True)])
def test_window_rejects_non_datetime_timestamp_and_boolean_keys_before_yield(monkeypatch, column, value):
    database = install_database(monkeypatch, [(1, '2026-01-01 08:00:00.123456', 'first.pdf', 'https://files/first', 7)])
    original_fetch = database.fetchall

    def fetched():
        rows = original_fetch()
        if database.calls[-1][0].startswith('SELECT *') and rows:
            rows[0][column] = value
        return rows

    database.fetchall = fetched
    window = {'start_at': '2026-01-01T08:00:00+08:00', 'end_at': '2026-01-01T09:00:00+08:00', 'parameter': 'last_run_time'}
    iterator = sources.iter_source_rows({'type': 'postgresql'}, time_source(), window=window)
    with pytest.raises(AppError):
        next(iterator)


def test_window_rejects_user_parameters_with_reserved_boundary_names(monkeypatch):
    source = time_source()
    source['parameters']['_ops_window_end'] = '2100-01-01 00:00:00'
    monkeypatch.setattr(sources, 'source_session', lambda *_: pytest.fail('invalid parameters must not connect'))
    window = {'start_at': '2026-01-01T08:00:00+08:00', 'end_at': '2026-01-01T09:00:00+08:00', 'parameter': 'last_run_time'}
    with pytest.raises(AppError) as failure:
        list(sources.iter_source_rows({'type': 'postgresql'}, source, window=window))
    assert failure.value.status == 422


@pytest.mark.parametrize(('kind', 'column_type', 'hour', 'serialized_time'), [
    ('postgresql', 1114, '08', '2026-01-01T08:00:00.123456'),
    ('gaussdb', 93, '08', '2026-01-01T08:00:00.123456'),
    ('mysql', 7, '00', '2026-01-01T00:00:00.123456+00:00'),
    ('mysql', 12, '08', '2026-01-01T08:00:00.123456'),
])
def test_preview_binds_initial_datetime_using_runtime_timezone_rules(monkeypatch, kind, column_type, hour, serialized_time):
    database = install_database(monkeypatch, [(1, f'2026-01-01 {hour}:00:00.123456', 'first.pdf', 'https://files/first', 7)], timestamp_type=column_type)
    source = time_source()
    original = deepcopy(source)
    result = sources.source_preview({'type': kind}, source['sql'], source['parameters'], source['mapping'], 'download', time_parameter='last_run_time', timezone_name='Asia/Shanghai')
    assert result['rows'][0]['updated'] == serialized_time
    assert result['mapping_valid'] is True
    assert source == original
    last_sql, parameters = database.calls[-1]
    assert parameters['last_run_time'] == datetime(2026, 1, 1, int(hour), 0, 0, 123456)
    assert '_ops_window_end' not in parameters


@pytest.mark.parametrize(('kind', 'column_type', 'type_name'), [
    ('postgresql', 1184, None), ('gaussdb', 1184, None),
    ('gaussdb', 2014, 'timestamptz'), ('gaussdb', 93, 'timestamptz'),
])
def test_timestamptz_window_preserves_distinct_instants_across_dst_fallback(monkeypatch, kind, column_type, type_name):
    database = install_database(monkeypatch, [
        (1, '2026-11-01 05:30:00', 'first.pdf', 'https://files/first', 7),
        (2, '2026-11-01 06:00:00', 'second.pdf', 'https://files/second', 7),
        (3, '2026-11-01 06:30:00', 'next.pdf', 'https://files/next', 7),
    ], timestamp_type=column_type, timestamp_name=type_name)
    source = time_source()
    source['timezone'] = 'America/New_York'
    window = {'start_at': '2026-11-01T05:30:00Z', 'end_at': '2026-11-01T06:30:00Z', 'parameter': 'last_run_time'}
    pages = list(sources.iter_source_rows({'type': kind}, source, window=window))
    assert [row['id'] for rows, _, _ in pages for row in rows] == [1, 2]
    _, parameters = database.calls[-1]
    assert parameters['last_run_time'].astimezone(timezone.utc).isoformat() == '2026-11-01T05:30:00+00:00'
    assert parameters['_ops_window_end'].astimezone(timezone.utc).isoformat() == '2026-11-01T06:30:00+00:00'
    assert parameters['last_run_time'].tzinfo is not None
    assert parameters['_ops_window_end'].tzinfo is not None


@pytest.mark.parametrize(('kind', 'column_type'), [('postgresql', 1114), ('gaussdb', 93), ('mysql', 12)])
@pytest.mark.parametrize(('start_at', 'end_at'), [
    ('2026-11-01T05:15:00Z', '2026-11-01T06:45:00Z'),
    ('2026-01-01T00:00:00Z', '2026-11-01T06:45:00Z'),
])
def test_naive_database_datetime_rejects_dst_offset_changes_or_ambiguous_boundaries(monkeypatch, kind, column_type, start_at, end_at):
    database = install_database(monkeypatch, [
        (1, '2026-11-01 01:10:00', 'first.pdf', 'https://files/first', 7),
        (2, '2026-11-01 01:50:00', 'second.pdf', 'https://files/second', 7),
    ], timestamp_type=column_type)
    source = time_source()
    source['timezone'] = 'America/New_York'
    window = {'start_at': start_at, 'end_at': end_at, 'parameter': 'last_run_time'}
    with pytest.raises(AppError) as failure:
        list(sources.iter_source_rows({'type': kind}, source, window=window))
    assert failure.value.status == 422
    assert not any('ORDER BY' in sql for sql, _ in database.calls)


def untimed_source():
    return {
        'sql': 'SELECT id, updated, filename, url FROM data WHERE tenant = :tenant',
        'parameters': {'tenant': 7}, 'mapping': {'file_name': 'filename', 'file_url': 'url'},
        'page_size': 2,
    }


@pytest.mark.parametrize('optional', [{}, {'business_key': '', 'updated_at': ''}])
def test_preview_accepts_missing_or_empty_optional_download_mappings(monkeypatch, optional):
    install_database(monkeypatch, [(1, None, 'first.pdf', 'https://files/first', 7)])
    source = untimed_source()
    source['mapping'].update(optional)
    result = sources.source_preview({'type': 'postgresql'}, source['sql'], source['parameters'], source['mapping'], 'download')
    assert result['mapping_valid'] is True
    assert result['issues'] == []


def test_preview_reports_only_configured_missing_optional_columns_and_deduplicates_required_values(monkeypatch):
    install_database(monkeypatch, [(1, None, '', ' ', 7), (2, None, '', ' ', 7)])
    source = untimed_source()
    source['mapping'].update(business_key='missing_key', updated_at='missing_stamp')
    result = sources.source_preview({'type': 'postgresql'}, source['sql'], source['parameters'], source['mapping'], 'download')
    assert result['mapping_valid'] is False
    assert sorted(issue['field'] for issue in result['issues']) == ['business_key', 'file_name', 'file_url', 'updated_at']


def test_untimed_url_keyset_scan_has_a_fixed_max_key_and_starts_fresh_next_run(monkeypatch):
    database = install_database(monkeypatch, [
        (3, None, '3.pdf', 'https://files/3', 7),
        (1, None, '1.pdf', 'https://files/1', 7),
        (2, None, '2.pdf', 'https://files/2', 7),
    ])
    source = untimed_source()
    iterator = sources.iter_source_rows({'type': 'postgresql'}, source)
    first_rows, cursor, upper = next(iterator)
    assert [row['url'] for row in first_rows] == ['https://files/1', 'https://files/2']
    assert cursor == {'business_key': 'https://files/2'}
    assert upper == {'business_key': 'https://files/3'}
    database.db.execute('INSERT INTO data VALUES (?, ?, ?, ?, ?)', (4, None, '4.pdf', 'https://files/4', 7))
    assert [row['url'] for rows, _, _ in iterator for row in rows] == ['https://files/3']
    assert [row['url'] for rows, _, _ in sources.iter_source_rows({'type': 'postgresql'}, source) for row in rows] == ['https://files/1', 'https://files/2', 'https://files/3', 'https://files/4']


def test_untimed_scan_can_resume_by_explicit_large_business_key(monkeypatch):
    key = 9007199254740993
    install_database(monkeypatch, [(key, None, '1.pdf', 'https://files/1', 7), (key + 1, None, '2.pdf', 'https://files/2', 7)])
    source = untimed_source()
    source['mapping']['business_key'] = 'id'
    pages = list(sources.iter_source_rows({'type': 'postgresql'}, source, cursor={'business_key': key}))
    assert [row['id'] for rows, _, _ in pages for row in rows] == [key + 1]
    assert pages[0][1] == {'business_key': key + 1}


def test_untimed_resume_keeps_the_original_max_key_when_larger_rows_are_inserted(monkeypatch):
    database = install_database(monkeypatch, [(1, None, '1.pdf', 'https://files/1', 7), (2, None, '2.pdf', 'https://files/2', 7), (3, None, '3.pdf', 'https://files/3', 7)])
    source = untimed_source()
    iterator = sources.iter_source_rows({'type': 'postgresql'}, source)
    _, cursor, upper = next(iterator)
    iterator.close()
    database.db.execute('INSERT INTO data VALUES (?, ?, ?, ?, ?)', (4, None, '4.pdf', 'https://files/4', 7))
    resumed = list(sources.iter_source_rows({'type': 'postgresql'}, source, cursor=cursor, upper_bound=upper))
    assert [row['url'] for rows, _, _ in resumed for row in rows] == ['https://files/3']
    assert resumed[0][2] == {'business_key': 'https://files/3'}


def test_untimed_scan_rejects_duplicate_fallback_urls_before_yield(monkeypatch):
    install_database(monkeypatch, [(1, None, 'first.pdf', 'https://files/same', 7), (2, None, 'second.pdf', 'https://files/same', 7)])
    with pytest.raises(AppError) as failure:
        list(sources.iter_source_rows({'type': 'postgresql'}, untimed_source()))
    assert failure.value.code == 'DUPLICATE_SOURCE_KEY'


def test_untimed_scan_ignores_an_unused_legacy_start_at(monkeypatch):
    install_database(monkeypatch, [(1, None, 'first.pdf', 'https://files/first', 7)])
    source = untimed_source()
    source['start_at'] = 'unused legacy value'
    pages = list(sources.iter_source_rows({'type': 'postgresql'}, source))
    assert pages[0][1] == {'business_key': 'https://files/first'}


@pytest.mark.parametrize('field', ['filename', 'url'])
def test_untimed_scan_rejects_empty_required_file_values_before_yield(monkeypatch, field):
    values = {'filename': 'first.pdf', 'url': 'https://files/first'}
    values[field] = ' '
    install_database(monkeypatch, [(1, None, values['filename'], values['url'], 7)])
    with pytest.raises(AppError):
        next(sources.iter_source_rows({'type': 'postgresql'}, untimed_source()))


def test_timed_scan_can_use_url_as_its_joint_pagination_key(monkeypatch):
    install_database(monkeypatch, [(1, '2026-01-01 08:00:00.123456', 'first.pdf', 'https://files/first', 7)])
    source = time_source()
    source['mapping'].pop('business_key')
    window = {'start_at': '2026-01-01T08:00:00+08:00', 'end_at': '2026-01-01T09:00:00+08:00', 'parameter': 'last_run_time'}
    pages = list(sources.iter_source_rows({'type': 'postgresql'}, source, window=window))
    assert pages[0][1]['business_key'] == 'https://files/first'
    assert pages[0][1]['updated_at']['value'] == '2026-01-01T08:00:00.123456'


@pytest.mark.parametrize('kind', ['postgresql', 'gaussdb', 'mysql'])
def test_untimed_dynamic_parameter_binds_lower_time_without_outer_upper_filter(monkeypatch, kind):
    database = install_database(monkeypatch, [(1, '2026-01-01 10:00:00.123456', 'later.pdf', 'https://files/later', 7)], timestamp_type=7 if kind == 'mysql' else 1184)
    source = time_source()
    source['mapping'].pop('updated_at')
    window = {'start_at': '2026-01-01T08:00:00.123456+08:00', 'end_at': '2026-01-01T09:00:00+08:00', 'parameter': 'last_run_time', 'upper_bound_applied': False}
    pages = list(sources.iter_source_rows({'type': kind}, source, window=window))
    assert [row['id'] for rows, _, _ in pages for row in rows] == [1]
    queries = [(sql, params) for sql, params in database.calls if 'FROM (' in sql and not sql.rstrip().endswith('LIMIT 0')]
    assert all('_ops_window_end' not in params for _, params in queries)
    assert all(params['last_run_time'].isoformat() == ('2026-01-01T08:00:00.123456' if kind == 'mysql' else '2026-01-01T08:00:00.123456+08:00') for _, params in queries)
    if kind == 'mysql':
        assert database.calls[0] == ('SET SESSION time_zone = %s', ('+08:00',))
        assert pages[0][0][0]['updated'].isoformat() == '2026-01-01T10:00:00.123456+08:00'
