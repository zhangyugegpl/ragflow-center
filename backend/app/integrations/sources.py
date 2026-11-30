import importlib
import math
import os
import re
import ssl
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import sqlglot
from sqlglot import exp
from sqlglot.tokens import TokenType

from ..core import AppError
from ..settings import get_settings, get_sql_max_length, sql_length_scope
from .common import ca_path, tls_context, transport_config


_IDENTIFIER = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
_FORBIDDEN = tuple(getattr(exp, name) for name in ('DML', 'DDL', 'Command', 'Into', 'Lock', 'Copy', 'Transaction', 'Set', 'Analyze', 'LoadData', 'Execute', 'Use') if hasattr(exp, name))
_FUNCTIONS = {'TO_CHAR', 'TO_DATE', 'TO_TIMESTAMP', 'JSONB_EXTRACT_PATH_TEXT', 'JSON_EXTRACT_PATH_TEXT', 'STRING_AGG', 'REGEXP_REPLACE', 'REGEXP_MATCHES', 'STR_TO_DATE', 'DATE_FORMAT', 'IFNULL'}
_DANGEROUS = re.compile(r'^(PG_|DBLINK|LO_|NEXTVAL$|SETVAL$|SLEEP$|BENCHMARK$|LOAD_FILE$|GET_LOCK$|RELEASE_LOCK$|SYS_)', re.I)


def _dialect(kind):
    return 'mysql' if kind == 'mysql' else 'postgres'


def _parameter_tokens(sql, dialect):
    if not isinstance(sql, str) or not sql.strip():
        raise AppError('INVALID_SQL', '请输入有限长度的单条只读 SQL')
    maximum = get_sql_max_length()
    if len(sql) > maximum:
        raise AppError('INVALID_SQL', f'SQL 长度不能超过 {maximum} 个字符')
    try:
        tokens = sqlglot.Dialect.get_or_raise(dialect).tokenize(sql)
    except sqlglot.errors.SqlglotError:
        raise AppError('INVALID_SQL', 'SQL 语法无法识别') from None
    spans = []
    for index, token in enumerate(tokens):
        if token.token_type == TokenType.COLON and index + 1 < len(tokens):
            name_token = tokens[index + 1]
            name = name_token.text
            if token.end + 1 == name_token.start and _IDENTIFIER.fullmatch(name):
                if name.startswith('_ops_'):
                    raise AppError('INVALID_SQL_PARAMETER', '绑定参数不能使用系统保留前缀 _ops_')
                spans.append((token.start, name_token.end + 1, name))
    return spans


def validate_sql(sql, dialect='postgres'):
    dialect = _dialect(dialect)
    spans = _parameter_tokens(sql, dialect)
    parsed_sql = sql
    for start, end, name in reversed(spans):
        parsed_sql = parsed_sql[:start] + '?' + parsed_sql[end:]
    try:
        trees = [tree for tree in sqlglot.parse(parsed_sql, read=dialect) if tree is not None and not isinstance(tree, exp.Semicolon)]
    except (sqlglot.errors.SqlglotError, ValueError):
        raise AppError('INVALID_SQL', 'SQL 语法无法识别或不属于单条只读查询') from None
    if len(trees) != 1 or not isinstance(trees[0], (exp.Select, exp.Union, exp.Intersect, exp.Except)):
        raise AppError('READ_ONLY_SQL_REQUIRED', '只允许单条 SELECT 或只读 WITH 查询')
    for node in trees[0].walk():
        if isinstance(node, _FORBIDDEN) or isinstance(node, exp.Select) and node.args.get('locks'):
            raise AppError('READ_ONLY_SQL_REQUIRED', '禁止写入 CTE、SELECT INTO、锁定读及过程调用')
        if isinstance(node, exp.Func):
            name = node.name.upper() if isinstance(node, exp.Anonymous) else node.sql_name().upper()
            if _DANGEROUS.match(name) or isinstance(node, exp.Anonymous) and name not in _FUNCTIONS:
                raise AppError('READ_ONLY_SQL_REQUIRED', 'SQL 含未获允许或可能产生副作用的函数')
        if isinstance(node, (exp.Parameter, exp.SessionParameter)):
            raise AppError('READ_ONLY_SQL_REQUIRED', 'SQL 不允许会话变量或参数赋值')
    return trees[0]


def prepare_sql(sql, parameters=None, kind='postgresql'):
    validate_sql(sql, _dialect(kind))
    if parameters is None:
        parameters = {}
    if not isinstance(parameters, dict) or any(not isinstance(key, str) or not _IDENTIFIER.fullmatch(key) or key.startswith('_ops_') for key in parameters):
        raise AppError('INVALID_SQL_PARAMETER', '绑定参数必须为合法名称到标量的对象')
    for value in parameters.values():
        if value is not None and (not isinstance(value, (str, int, float, bool, Decimal, datetime, date)) or isinstance(value, float) and not math.isfinite(value) or isinstance(value, Decimal) and not value.is_finite()):
            raise AppError('INVALID_SQL_PARAMETER', '绑定参数仅接受有限标量或 null')
    spans = _parameter_tokens(sql, _dialect(kind))
    names = {name for start, end, name in spans}
    if names != set(parameters):
        raise AppError('INVALID_SQL_PARAMETER', '绑定参数与 SQL 中的 :name 不一致')
    marker = 'ops_bind_' + uuid.uuid4().hex
    prepared = sql
    tokens = sqlglot.Dialect.get_or_raise(_dialect(kind)).tokenize(sql)
    if tokens and tokens[-1].token_type == TokenType.SEMICOLON:
        prepared = sql[:tokens[-1].start] + sql[tokens[-1].end + 1:]
    for index, (start, end, name) in reversed(list(enumerate(spans))):
        prepared = prepared[:start] + marker + str(index) + '_' + prepared[end:]
    prepared = prepared.replace('%', '%%')
    for index, (start, end, name) in enumerate(spans):
        prepared = prepared.replace(marker + str(index) + '_', '%(' + name + ')s')
    return prepared.rstrip() + '\n', parameters.copy()


def parse_source_time(value, timezone_name='Asia/Shanghai'):
    try:
        zone = ZoneInfo(timezone_name)
    except (KeyError, ValueError, TypeError):
        raise AppError('INVALID_SOURCE_TIMEZONE', '源配置时区非法') from None
    if isinstance(value, str):
        fraction = re.search(r'[.,](\d+)', value)
        if not re.match(r'^\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}', value) or fraction and any(char != '0' for char in fraction[1][6:]):
            raise AppError('INVALID_SOURCE_START', '源时间必须为可保真到微秒的 ISO 8601 日期时间')
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            raise AppError('INVALID_SOURCE_START', '源时间必须为有效 ISO 8601 日期时间') from None
    if not isinstance(value, datetime):
        raise AppError('INVALID_SOURCE_START', '源时间必须为日期时间，不能使用 Unix 时间戳')
    return value.replace(tzinfo=zone) if value.tzinfo is None else value


def validate_time_parameter(source, kind):
    name = source.get('time_parameter')
    if name is None:
        return
    if not isinstance(name, str) or not _IDENTIFIER.fullmatch(name) or name.startswith('_ops_'):
        raise AppError('INVALID_SOURCE_TIME_PARAMETER', '动态时间参数名非法或使用了系统保留前缀')
    _, parameters = prepare_sql(source.get('sql'), source.get('parameters', {}), kind)
    if name not in parameters:
        raise AppError('INVALID_SOURCE_TIME_PARAMETER', '动态时间参数必须在 SQL 中绑定并配置初始日期时间')
    parse_source_time(parameters[name], source.get('timezone', 'Asia/Shanghai'))


def _native_datetime(value, zone, aware=False):
    if not isinstance(value, datetime):
        raise AppError('INVALID_SOURCE_CURSOR', '动态时间窗口要求源更新时间为日期时间')
    if aware:
        return value.replace(tzinfo=zone) if value.tzinfo is None else value.astimezone(zone)
    return value.astimezone(zone).replace(tzinfo=None) if value.tzinfo else value


def _prepare_time_binding(db, source, kind, prepared, bound, value):
    zone = ZoneInfo(source.get('timezone', 'Asia/Shanghai'))
    value = parse_source_time(value, source.get('timezone', 'Asia/Shanghai'))
    updated_column = source.get('mapping', {}).get('updated_at')
    timestamp_columns = {}
    if kind == 'mysql':
        session_zone = timezone.utc if updated_column else timezone(value.astimezone(zone).utcoffset())
        offset = int(session_zone.utcoffset(None).total_seconds())
        if offset % 60:
            raise AppError('INVALID_SOURCE_TIMEZONE', 'MySQL 时间参数时区偏移必须精确到分钟')
        offset_text = f'{"+" if offset >= 0 else "-"}{abs(offset) // 3600:02d}:{abs(offset) % 3600 // 60:02d}'
        db.execute('SET SESSION time_zone = %s', (offset_text,))
        if not updated_column:
            zone = session_zone
    else:
        db.execute("SELECT set_config('TimeZone', %s, true)", (str(zone),))
        db.fetchall()
    db.execute(f'SELECT * FROM ({prepared}) AS ops_source LIMIT 0', bound)
    db.fetchall()
    description = db.description or []
    type_names = {name: str(type_name).lower() for name, _, type_name in getattr(db, '_columns', [])}
    aware_columns = {entry[0] for entry in description if len(entry) > 1 and entry[1] in {1184, 2014}}
    aware_columns.update(name for name, type_name in type_names.items() if type_name in {'timestamptz', 'timestamp with time zone'})
    aware = kind != 'mysql' and (not updated_column or updated_column in aware_columns)
    if kind == 'mysql':
        timestamp_columns = {entry[0]: session_zone for entry in db.description or [] if len(entry) > 1 and entry[1] == 7}
        if updated_column in timestamp_columns:
            zone = timezone.utc
    bound[source['time_parameter']] = _native_datetime(value, zone, aware)
    return zone, timestamp_columns, aware


def _normalize_timestamp_rows(rows, timestamp_columns):
    for row in rows:
        for column, zone in timestamp_columns.items():
            if isinstance(row.get(column), datetime) and row[column].tzinfo is None:
                row[column] = row[column].replace(tzinfo=zone)


@contextmanager
def _source_root_cert(config, settings):
    configured = ca_path(config, settings)
    if configured:
        yield configured
        return
    system_file = ssl.get_default_verify_paths().cafile
    if system_file and Path(system_file).is_file():
        with Path(system_file).open('rb') as trusted:
            trusted.read(1)
        yield system_file
        return
    certificates = tls_context({}, settings).get_ca_certs(binary_form=True)
    if not certificates:
        raise AppError('SOURCE_TLS_UNAVAILABLE', '系统没有可导出的受信任根证书，请挂载 CA', 503)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.source-ca-', dir=settings.data_dir) as directory:
        bundle = Path(directory) / 'system-roots.pem'
        bundle.write_text(''.join(ssl.DER_cert_to_PEM_cert(value) for value in certificates), encoding='ascii')
        yield str(bundle)


def _retryable_source_error(error, kind):
    state = getattr(error, 'sqlstate', None) or getattr(error, 'pgcode', None)
    state = state if isinstance(state, str) and re.fullmatch('[A-Z0-9]{5}', state) else ''
    code = error.args[0] if kind == 'mysql' and error.args and type(error.args[0]) is int else None
    if state.startswith(('28', '42')) or code in {1044, 1045, 1064, 1146, 2026, 2059, 2061}:
        return False
    return (state.startswith(('08', '40')) or state == '57014'
            or code in {1205, 1213, 2002, 2003, 2006, 2013, 2055, 3024})


@contextmanager
def source_session(connection):
    kind = connection.get('type')
    config, secrets = connection.get('config', {}), connection.get('secrets', {})
    settings = connection.get('_settings') or get_settings()
    config = transport_config(kind, config, settings)
    mode = config['sslmode']
    timeout = settings.sql_timeout_seconds
    db = cursor = None
    trust = ExitStack()
    try:
        options = {'host': config.get('host'), 'port': config.get('port', 3306 if kind == 'mysql' else 5432), 'database': config.get('database'), 'user': config.get('username'), 'password': secrets.get('password'), 'connect_timeout': min(10, timeout)}
        if kind == 'mysql':
            import pymysql
            transport = {'ssl_disabled': True} if mode == 'disable' else {'ssl': tls_context(config, settings)}
            db = pymysql.connect(**options, charset='utf8mb4', autocommit=False, cursorclass=pymysql.cursors.SSDictCursor, local_infile=False, read_timeout=timeout, write_timeout=timeout, **transport)
            if mode != 'disable' and not db._secure:
                raise AppError('SOURCE_TLS_REQUIRED', '源数据库未建立所配置的 TLS 加密连接')
            cursor = db.cursor()
            cursor.execute('SET SESSION MAX_EXECUTION_TIME = %s', (timeout * 1000,))
            cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            cursor.execute('START TRANSACTION READ ONLY')
        elif kind in {'postgresql', 'gaussdb'}:
            vendor_driver = os.getenv('OPS_GAUSSDB_VENDOR_DRIVER')
            if kind == 'gaussdb' and vendor_driver not in {'psycopg2', 'jdbc'}:
                raise AppError('GAUSSDB_DRIVER_UNAVAILABLE', '高斯驱动未启用；请按启动说明配置已核验的 JDBC 驱动或厂商 psycopg2 驱动', 503)
            options['dbname'] = options.pop('database')
            options['sslmode'] = mode
            if mode in {'verify-ca', 'verify-full'}:
                options['sslrootcert'] = trust.enter_context(_source_root_cert(config, settings))
            elif mode == 'require' and not (kind == 'gaussdb' and vendor_driver == 'jdbc'):
                # libpq otherwise silently treats require as verify-ca if a default root.crt exists.
                directory = trust.enter_context(tempfile.TemporaryDirectory(prefix='source-no-ca-'))
                options['sslrootcert'] = str(Path(directory) / 'unused.pem')
            if kind == 'gaussdb' and vendor_driver == 'jdbc':
                from .gauss_jdbc import connect
                db = connect(options, timeout)
                cursor = db.cursor()
            elif kind == 'gaussdb':
                driver = importlib.import_module('psycopg2')
                extras = importlib.import_module('psycopg2.extras')
                db = driver.connect(**options)
                db.set_session(readonly=True, isolation_level='REPEATABLE READ')
                cursor = db.cursor(cursor_factory=extras.RealDictCursor)
            else:
                import psycopg
                from psycopg.rows import dict_row
                db = psycopg.connect(**options, row_factory=dict_row)
                db.read_only = True
                db.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
                cursor = db.cursor()
            cursor.execute("SELECT set_config('statement_timeout', %s, true)", (str(timeout * 1000),))
        else:
            raise AppError('INVALID_SOURCE_TYPE', '源连接仅支持 MySQL、PostgreSQL 与 GaussDB')
        yield cursor
    except AppError:
        raise
    except (ImportError, OSError):
        raise AppError('SOURCE_DRIVER_UNAVAILABLE', '源数据库驱动或 TLS 组件不可用', 503, retryable=False) from None
    except Exception as error:
        raise AppError('SOURCE_QUERY_FAILED', '源数据库只读查询失败，请核对 SQL、账号权限、驱动、超时和 TLS', 502,
                       retryable=_retryable_source_error(error, kind)) from None
    finally:
        error_pending = sys.exc_info()[0] is not None
        try:
            try:
                if cursor is not None:
                    cursor.close()
            finally:
                if db is not None:
                    try:
                        db.rollback()
                    except Exception:
                        if not error_pending:
                            raise
                    finally:
                        db.close()
        finally:
            trust.close()


def test_source(connection):
    with source_session(connection) as cursor:
        cursor.execute('SELECT 1 AS connection_test')
        cursor.fetchall()
    mode = transport_config(connection.get('type'), connection.get('config', {}), connection.get('_settings'))['sslmode']
    transport = 'unencrypted_connection' if mode == 'disable' else 'tls'
    return {'ok': True, 'checks': ['readonly_connection', 'query', transport], 'error': None, 'checked_at': datetime.now(timezone.utc).isoformat()}


def serialize_source_value(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise AppError('INVALID_SOURCE_VALUE', '源数值必须有限')
        return str(value)
    if isinstance(value, dict):
        return {key: serialize_source_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [serialize_source_value(item) for item in value]
    if value is None or isinstance(value, (str, int, bool)) or type(value) is float and math.isfinite(value):
        return value
    raise AppError('INVALID_SOURCE_VALUE', '源结果包含无法保存的非标量值')


def metadata_values(row, mapping, timezone_name='Asia/Shanghai'):
    output = {}
    for field, column in mapping.items():
        value = row.get(column)
        if value is None or isinstance(value, str) and not value.strip():
            continue
        if isinstance(value, datetime):
            zone = ZoneInfo(timezone_name)
            value = (value.replace(tzinfo=zone) if value.tzinfo is None else value.astimezone(zone)).isoformat()
        elif isinstance(value, date):
            value = value.isoformat()
        elif isinstance(value, Decimal):
            if not value.is_finite():
                raise AppError('INVALID_METADATA', '元数据数值必须有限')
            if value == value.to_integral_value():
                value = int(value)
            else:
                converted = float(value)
                if not math.isfinite(converted) or Decimal.from_float(converted) != value:
                    raise AppError('INVALID_METADATA', '元数据数值无法保真表示，拒绝转换')
                value = converted
        if not isinstance(field, str) or not field.strip() or isinstance(value, (dict, list)) or type(value) not in {str, int, bool, float} or type(value) is float and not math.isfinite(value) or type(value) is int and not -(2 ** 63) <= value < 2 ** 63:
            raise AppError('INVALID_METADATA', '元数据仅接受可保真的平铺标量')
        output[field] = value
    return output


def source_preview(connection, sql, parameters, mapping, purpose, limit=100, time_parameter=None, timezone_name='Asia/Shanghai'):
    if type(limit) is not int or not 1 <= limit <= 100 or purpose not in {'download', 'metadata'}:
        raise AppError('INVALID_INPUT', '预览目的和行数非法')
    source = {'sql': sql, 'parameters': parameters, 'mapping': mapping, 'time_parameter': time_parameter, 'timezone': timezone_name}
    with sql_length_scope(connection.get('_settings')):
        prepared, bound = prepare_sql(sql, parameters, connection['type'])
        validate_time_parameter(source, connection['type'])
    with source_session(connection) as cursor:
        timestamp_columns = {}
        if time_parameter is not None:
            _, timestamp_columns, _ = _prepare_time_binding(cursor, source, connection['type'], prepared, bound, bound[time_parameter])
        cursor.execute(f'SELECT * FROM ({prepared}) AS ops_source LIMIT {limit + 1}', bound)
        rows = cursor.fetchall()
        _normalize_timestamp_rows(rows, timestamp_columns)
        description = cursor.description or []
    columns = [{'name': entry[0], 'type': str(entry[1]) if len(entry) > 1 else 'unknown'} for entry in description]
    names = {entry['name'] for entry in columns}
    issues = []
    required = ('file_name', 'file_url') if purpose == 'download' else ()
    for field in required:
        if mapping.get(field) not in names:
            issues.append({'field': field, 'message': '必需映射列不存在'})
    for field in ('business_key', 'updated_at') if purpose == 'download' else ():
        if mapping.get(field) and mapping[field] not in names:
            issues.append({'field': field, 'message': '已配置映射列不存在'})
    mappings = mapping.get('metadata', {})
    if purpose == 'metadata':
        locator = mapping.get('locator', {})
        if not any(locator.get(field) for field in ('document_id', 'local_file_id', 'file_name')):
            issues.append({'field': 'locator', 'message': '缺少文档定位列'})
        for field, column in locator.items():
            if column not in names:
                issues.append({'field': 'locator.' + field, 'message': '定位列不存在'})
    for field, column in mappings.items():
        if column not in names:
            issues.append({'field': 'metadata.' + field, 'message': '元数据列不存在'})
    for row in rows[:limit]:
        for field in required:
            value = row.get(mapping.get(field))
            if value is None or isinstance(value, str) and not value.strip():
                issues.append({'field': field, 'message': '必需映射列的样例包含空值'})
    unique_issues = {}
    for issue in issues:
        unique_issues.setdefault(issue['field'], issue)
    issues = list(unique_issues.values())
    return {'columns': columns, 'rows': [{key: str(value) if isinstance(value, Decimal) or type(value) is int and abs(value) > 2 ** 53 - 1 else serialize_source_value(value) for key, value in row.items()} for row in rows[:limit]], 'mapping_valid': not issues, 'issues': issues, 'truncated': len(rows) > limit}


def _encode_cursor(value):
    if isinstance(value, datetime):
        return {'type': 'datetime', 'value': value.isoformat()}
    if isinstance(value, date):
        return {'type': 'date', 'value': value.isoformat()}
    if isinstance(value, Decimal):
        return {'type': 'decimal', 'value': str(value)}
    if type(value) in {str, int, bool}:
        return value
    raise AppError('INVALID_SOURCE_CURSOR', '主键或时间类型不能可靠分页')


def _decode_cursor(value):
    if isinstance(value, dict):
        kind = value.get('type')
        try:
            return {'datetime': datetime.fromisoformat, 'date': date.fromisoformat, 'decimal': Decimal}[kind](value['value'])
        except (KeyError, ValueError, TypeError):
            raise AppError('INVALID_SOURCE_CURSOR', '源游标非法') from None
    return value


def _column(value, kind):
    if not isinstance(value, str) or not value or len(value) > 128 or any(ord(char) < 32 for char in value):
        raise AppError('INVALID_SOURCE_MAPPING', '分页映射列名非法')
    quote = '`' if kind == 'mysql' else '"'
    return quote + value.replace(quote, quote + quote) + quote


def iter_source_rows(connection, source, cursor=None, start_at_override=None, window=None, upper_bound=None):
    kind = connection['type']
    with sql_length_scope(connection.get('_settings')):
        validate_time_parameter(source, kind)
        prepared, bound = prepare_sql(source.get('sql'), source.get('parameters', {}), kind)
    mapping = source.get('mapping', {})
    for field in ('file_name', 'file_url'):
        if not mapping.get(field):
            raise AppError('INVALID_SOURCE_MAPPING', '源查询需要文件名与 URL 映射')
    key_column = mapping.get('business_key') or mapping['file_url']
    key = _column(key_column, kind)
    stamp = _column(mapping['updated_at'], kind) if mapping.get('updated_at') else None
    page_size = source.get('page_size', 500)
    if type(page_size) is not int or not 1 <= page_size <= 500:
        raise AppError('INVALID_SOURCE_PAGE_SIZE', '源查询每页 1 至 500 行')
    if window is not None:
        if not isinstance(window, dict) or not source.get('time_parameter') or window.get('parameter') != source['time_parameter']:
            raise AppError('INVALID_SOURCE_WINDOW', '运行时间窗口与动态参数不一致')
        zone = ZoneInfo(source.get('timezone', 'Asia/Shanghai'))
        start = parse_source_time(window.get('start_at'), source.get('timezone', 'Asia/Shanghai'))
        end = parse_source_time(window.get('end_at'), source.get('timezone', 'Asia/Shanghai'))
        if start.astimezone(timezone.utc) > end.astimezone(timezone.utc):
            raise AppError('INVALID_SOURCE_WINDOW', '运行时间窗口结束时间不能早于开始时间')
    else:
        start = (start_at_override or source.get('start_at')) if stamp else None
    try:
        start = datetime.fromisoformat(start) if isinstance(start, str) else start
    except ValueError:
        raise AppError('INVALID_SOURCE_START', '增量初始时间必须为 ISO 8601') from None
    if stamp and not isinstance(start, datetime):
        raise AppError('INVALID_SOURCE_START', '增量需要明确初始时间')
    cursor = None if window is None and start_at_override is not None and upper_bound is None else cursor
    lower_stamp = _decode_cursor(cursor['updated_at']) if cursor and stamp else start
    lower_key = _decode_cursor(cursor['business_key']) if cursor else None
    started = time.monotonic()
    timeout = (connection.get('_settings') or get_settings()).sql_timeout_seconds
    def check_deadline():
        if time.monotonic() - started > timeout:
            raise AppError('SOURCE_TIMEOUT', '本轮源查询超过总时限', 504)
    with source_session(connection) as db:
        from_sql = f'FROM ({prepared}) AS ops_source'
        timestamp_columns = {}
        window_filter = ''
        if window is not None:
            native_zone, timestamp_columns, aware_timestamp = _prepare_time_binding(db, source, kind, prepared, bound, start)
            if stamp:
                local_start, local_end = start.astimezone(native_zone), end.astimezone(native_zone)
                ambiguous_boundary = any(value.replace(fold=0).utcoffset() != value.replace(fold=1).utcoffset() for value in (local_start, local_end))
                if not aware_timestamp and (local_start.utcoffset() != local_end.utcoffset() or ambiguous_boundary):
                    raise AppError('INVALID_SOURCE_WINDOW', '无时区日期时间列不能跨越夏令时时差变化或使用重复时段边界，请使用带时区时间列或固定时区')
                start, end = bound[source['time_parameter']], _native_datetime(end, native_zone, aware_timestamp)
                bound.update(_ops_window_start=start, _ops_window_end=end)
                window_filter = f'{stamp} >= %(_ops_window_start)s AND {stamp} < %(_ops_window_end)s'
                lower_stamp = _native_datetime(lower_stamp, native_zone, aware_timestamp)
        validation_filter = f'({window_filter}) AND ' if window_filter else ''
        selected = f'{key}, {stamp}' if stamp else key
        nulls = f'{key} IS NULL OR {stamp} IS NULL' if stamp else f'{key} IS NULL'
        db.execute(f'SELECT {selected} {from_sql} WHERE {validation_filter}({nulls}) LIMIT 1', bound)
        if db.fetchall():
            raise AppError('INVALID_SOURCE_CURSOR', '源 SQL 返回空主键或空更新时间，游标未推进')
        db.execute(f'SELECT {key} {from_sql}' + (f' WHERE {window_filter}' if window_filter else '') + f' GROUP BY {key} HAVING COUNT(*) > 1 LIMIT 1', bound)
        if db.fetchall():
            raise AppError('DUPLICATE_SOURCE_KEY', '源 SQL 返回重复业务主键，游标未推进')
        if window is not None and stamp:
            upper_bound = {'updated_at': _encode_cursor(parse_source_time(window['end_at'], str(zone))), 'business_key': None}
        elif upper_bound is not None:
            if not isinstance(upper_bound, dict) or 'business_key' not in upper_bound:
                raise AppError('INVALID_SOURCE_CURSOR', '本轮源查询上界非法')
            upper_key = _decode_cursor(upper_bound['business_key'])
            if upper_key is None or type(upper_key) is bool:
                raise AppError('INVALID_SOURCE_CURSOR', '本轮源查询上界非法')
            _encode_cursor(upper_key)
            if stamp:
                upper_stamp = _decode_cursor(upper_bound.get('updated_at'))
                if not isinstance(upper_stamp, (datetime, date)) or not isinstance(lower_stamp, (datetime, date)):
                    raise AppError('INVALID_SOURCE_CURSOR', '本轮源查询时间上界非法')
                try:
                    zone = ZoneInfo(source.get('timezone', 'Asia/Shanghai'))
                except (KeyError, ValueError):
                    raise AppError('INVALID_SOURCE_TIMEZONE', '源配置时区非法') from None
                if isinstance(upper_stamp, datetime):
                    if upper_stamp.tzinfo is None and isinstance(lower_stamp, datetime) and lower_stamp.tzinfo is not None:
                        lower_stamp = lower_stamp.astimezone(zone).replace(tzinfo=None)
                    elif upper_stamp.tzinfo is not None and isinstance(lower_stamp, datetime) and lower_stamp.tzinfo is None:
                        lower_stamp = lower_stamp.replace(tzinfo=zone)
                elif isinstance(lower_stamp, datetime):
                    lower_stamp = lower_stamp.astimezone(zone).date() if lower_stamp.tzinfo else lower_stamp.date()
        else:
            descending = f'{stamp} DESC, {key} DESC' if stamp else f'{key} DESC'
            db.execute(f'SELECT {selected} {from_sql} ORDER BY {descending} LIMIT 1', bound)
            highest = db.fetchall()
            if not highest:
                return
            upper_stamp = highest[0][mapping['updated_at']] if stamp else None
            upper_key = highest[0][key_column]
            if stamp and not isinstance(upper_stamp, (datetime, date)) or type(upper_key) is bool:
                raise AppError('INVALID_SOURCE_CURSOR', '源更新时间须为日期时间、主键须为稳定标量')
            try:
                zone = ZoneInfo(source.get('timezone', 'Asia/Shanghai'))
            except (KeyError, ValueError):
                raise AppError('INVALID_SOURCE_TIMEZONE', '源配置时区非法') from None
            if isinstance(upper_stamp, datetime):
                if upper_stamp.tzinfo is None and isinstance(lower_stamp, datetime) and lower_stamp.tzinfo is not None:
                    lower_stamp = lower_stamp.astimezone(zone).replace(tzinfo=None)
                elif upper_stamp.tzinfo is not None and isinstance(lower_stamp, datetime) and lower_stamp.tzinfo is None:
                    lower_stamp = lower_stamp.replace(tzinfo=zone)
            elif isinstance(lower_stamp, datetime):
                lower_stamp = lower_stamp.astimezone(zone).date() if lower_stamp.tzinfo else lower_stamp.date()
            upper_bound = {'business_key': _encode_cursor(upper_key)}
            if stamp:
                upper_bound['updated_at'] = _encode_cursor(upper_stamp)
        while True:
            check_deadline()
            params = bound.copy()
            if stamp:
                params['_ops_stamp'] = lower_stamp
                lower = f'{stamp} >= %(_ops_stamp)s'
                if lower_key is not None:
                    params['_ops_key'] = lower_key
                    lower = f'({stamp} > %(_ops_stamp)s OR ({stamp} = %(_ops_stamp)s AND {key} > %(_ops_key)s))'
                if window is not None:
                    upper = f'({window_filter})'
                else:
                    params.update(_ops_upper_stamp=upper_stamp, _ops_upper_key=upper_key)
                    upper = f'({stamp} < %(_ops_upper_stamp)s OR ({stamp} = %(_ops_upper_stamp)s AND {key} <= %(_ops_upper_key)s))'
            else:
                lower = '1 = 1'
                if lower_key is not None:
                    params['_ops_key'] = lower_key
                    lower = f'{key} > %(_ops_key)s'
                params['_ops_upper_key'] = upper_key
                upper = f'{key} <= %(_ops_upper_key)s'
            ascending = f'{stamp} ASC, {key} ASC' if stamp else f'{key} ASC'
            db.execute(f'SELECT * {from_sql} WHERE {lower} AND {upper} ORDER BY {ascending} LIMIT {page_size}', params)
            rows = db.fetchall()
            check_deadline()
            if not rows:
                return
            if window is not None:
                _normalize_timestamp_rows(rows, timestamp_columns)
            last = rows[-1]
            new_stamp, new_key = last[mapping['updated_at']] if stamp else None, last[key_column]
            comparison_stamp = _native_datetime(new_stamp, native_zone, aware_timestamp) if window is not None and stamp else new_stamp
            if new_key is None or stamp and new_stamp is None or new_key == lower_key and (not stamp or comparison_stamp == lower_stamp):
                raise AppError('INVALID_SOURCE_CURSOR', '源分页游标未前进')
            for row in rows:
                if row.get(key_column) is None or isinstance(row.get(key_column), str) and not row[key_column].strip() or stamp and row.get(mapping['updated_at']) is None:
                    raise AppError('INVALID_SOURCE_CURSOR', '源结果包含空主键或时间')
                if type(row[key_column]) is bool or window is not None and stamp and not isinstance(row[mapping['updated_at']], datetime):
                    raise AppError('INVALID_SOURCE_CURSOR', '源更新时间须为日期时间、主键须为稳定标量')
                for field in ('file_name', 'file_url'):
                    value = row.get(mapping[field])
                    if value is None or isinstance(value, str) and not value.strip():
                        raise AppError('INVALID_SOURCE_MAPPING', '源结果包含空文件名或 URL')
                _encode_cursor(row[key_column])
                if stamp:
                    _encode_cursor(row[mapping['updated_at']])
            lower_stamp, lower_key = new_stamp, new_key
            page_cursor = {'business_key': _encode_cursor(new_key)}
            if stamp:
                page_cursor['updated_at'] = _encode_cursor(new_stamp)
            yield rows, page_cursor, upper_bound
            if window is not None and stamp:
                lower_stamp = _native_datetime(lower_stamp, native_zone, aware_timestamp)
            if len(rows) < page_size:
                return


def iter_metadata_rows(connection, sql, parameters):
    with sql_length_scope(connection.get('_settings')):
        prepared, bound = prepare_sql(sql, parameters, connection['type'])
    started = time.monotonic()
    timeout = (connection.get('_settings') or get_settings()).sql_timeout_seconds
    with source_session(connection) as session_cursor:
        cursor = session_cursor
        if connection['type'] in {'postgresql', 'gaussdb'}:
            options = {'name': 'ops_metadata_' + uuid.uuid4().hex}
            if connection['type'] == 'gaussdb':
                options['cursor_factory'] = type(session_cursor)
            cursor = session_cursor.connection.cursor(**options)
        try:
            cursor.execute(prepared, bound)
            while True:
                rows = cursor.fetchmany(500)
                if time.monotonic() - started > timeout:
                    raise AppError('SOURCE_TIMEOUT', '元数据源查询超过总时限', 504)
                if not rows:
                    return
                yield from rows
        finally:
            if cursor is not session_cursor:
                cursor.close()
