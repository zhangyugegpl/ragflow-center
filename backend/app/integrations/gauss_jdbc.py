"""Read-only JDBC access using the operator-supplied Gauss driver jar."""

from datetime import date, datetime
from decimal import Decimal
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import threading
from urllib.parse import quote

from ..core import AppError


_JVM_LOCK = threading.Lock()
_LOADED_JAR = None
_BIND = re.compile(r'%\(([A-Za-z_][A-Za-z0-9_]*)\)s')
_DOLLAR = re.compile(r'\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$')
_LOGGER = logging.getLogger(__name__)
_OPERATIONS = {
    'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY': 'set_transaction',
    'SHOW transaction_isolation': 'read_isolation',
    'SHOW transaction_read_only': 'read_only',
    "SELECT set_config('statement_timeout', %s, true)": 'statement_timeout',
    'SELECT 1 AS connection_test': 'connection_test',
}


def _diagnostic_value(error, method):
    try:
        return getattr(error, method)()
    except Exception:
        return None


def _failure(error=None, stage='query', redactions=(), include_message=False):
    if error is None:
        return AppError('SOURCE_QUERY_FAILED', '高斯 JDBC 只读查询失败，请检查后端诊断日志', 502, retryable=False)
    pending, seen, details = [error], {}, []
    while pending and len(details) < 8:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen[id(current)] = current
        kind = _diagnostic_value(_diagnostic_value(current, 'getClass'), 'getName')
        entry = {'class': str(kind or type(current).__name__)[:200]}
        state = str(_diagnostic_value(current, 'getSQLState'))
        if re.fullmatch('[A-Z0-9]{5}', state):
            entry['sqlstate'] = state
        code = _diagnostic_value(current, 'getErrorCode')
        if code is not None:
            try:
                entry['code'] = int(code)
            except (TypeError, ValueError, OverflowError):
                pass
        if include_message:
            message = str(_diagnostic_value(current, 'getMessage') or current)
            for value in sorted((str(value) for value in redactions if value is not None and str(value)), key=len, reverse=True):
                message = message.replace(value, '<redacted>')
            message = re.sub(r'''(?i)\b(password|passwd|pwd|token|secret)\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s,;]+)''', r'\1=<redacted>', message)
            entry['message'] = re.sub(r'[\r\n\t]', ' ', message)[:700]
        details.append(entry)
        for method in ('getCause', 'getNextException'):
            cause = _diagnostic_value(current, method)
            if cause is not None:
                pending.append(cause)
        cause = getattr(current, '__cause__', None) or getattr(current, '__context__', None)
        if cause is not None:
            pending.append(cause)
    _LOGGER.warning('Gauss JDBC failure: stage=%s details=%s', stage, json.dumps(details, ensure_ascii=False))
    state = next((entry['sqlstate'] for entry in details if 'sqlstate' in entry), 'unknown')
    states = [entry['sqlstate'] for entry in details if 'sqlstate' in entry]
    retryable = (not any(value.startswith(('28', '42')) for value in states)
                 and any(value.startswith(('08', '40')) or value == '57014' for value in states))
    return AppError('SOURCE_QUERY_FAILED', f'高斯 JDBC 失败：{stage}（SQLSTATE {state}），详情见后端日志', 502,
                    retryable=retryable)


def _compile(sql, parameters=None):
    """Translate DB-API placeholders without putting values into SQL text."""
    named = isinstance(parameters, dict)
    parameters = {} if parameters is None else parameters
    if not isinstance(sql, str) or not isinstance(parameters, (dict, tuple, list)):
        raise AppError('INVALID_SQL_PARAMETER', 'SQL 绑定参数非法')
    output, values, used = [], [], set()
    position = index = depth = 0
    state = None
    escaped_string = False
    while index < len(sql):
        char, pair = sql[index], sql[index:index + 2]
        if pair == '%%':
            output.append('%')
            index += 2
            continue
        if char == '%' and state is None:
            match = _BIND.match(sql, index)
            if match and named and match[1] in parameters:
                used.add(match[1])
                values.append(parameters[match[1]])
                index = match.end()
            elif pair == '%s' and not named and position < len(parameters):
                values.append(parameters[position])
                position += 1
                index += 2
            else:
                raise AppError('INVALID_SQL_PARAMETER', 'SQL 绑定参数与占位符不一致')
            output.append('?')
            continue
        if state == '--':
            output.append(char)
            index += 1
            if char in '\r\n':
                state = None
            continue
        if state == '/*':
            if pair in {'/*', '*/'}:
                depth += 1 if pair == '/*' else -1
                output.append(pair)
                index += 2
                if depth == 0:
                    state = None
            else:
                output.append(char)
                index += 1
            continue
        if state in {"'", '"'}:
            output.append(char)
            index += 1
            if char == '\\' and escaped_string and index < len(sql):
                output.append(sql[index])
                index += 2 if sql.startswith('%%', index) else 1
            elif char == state:
                if index < len(sql) and sql[index] == state:
                    output.append(sql[index])
                    index += 1
                else:
                    state = None
            continue
        if state is not None:
            if sql.startswith(state, index):
                output.append(state)
                index += len(state)
                state = None
            else:
                output.append(char)
                index += 1
            continue
        if pair in {'--', '/*'}:
            state = pair
            depth = 1
            output.append(pair)
            index += 2
        elif char in {"'", '"'}:
            state = char
            escaped_string = char == "'" and index > 0 and sql[index - 1] in 'eE' and (index < 2 or not (sql[index - 2].isalnum() or sql[index - 2] == '_'))
            output.append(char)
            index += 1
        elif char == '$' and (match := _DOLLAR.match(sql, index)):
            state = match[0]
            output.append(state)
            index = match.end()
        else:
            # PostgreSQL JDBC reserves ? for bindings; ?? means a literal operator.
            output.append('??' if char == '?' else char)
            index += 1
    if (named and used != set(parameters)) or (not named and position != len(parameters)):
        raise AppError('INVALID_SQL_PARAMETER', 'SQL 绑定参数与占位符不一致')
    return ''.join(output), values


def _url(options):
    host = options.get('host', '')
    port = options.get('port', 5432)
    database = options.get('dbname', '')
    if not isinstance(host, str) or '%' in host or not isinstance(database, str) or not database or type(port) is not int or not 1 <= port <= 65535:
        raise AppError('INVALID_SOURCE_CONFIG', '源数据库地址、端口或库名非法')
    if host.startswith('[') and host.endswith(']'):
        host = host[1:-1]
    if ':' in host:
        try:
            host = '[' + str(ipaddress.IPv6Address(host)) + ']'
        except ValueError:
            raise AppError('INVALID_SOURCE_CONFIG', '源数据库主机名非法') from None
    elif not re.fullmatch(r'[A-Za-z0-9_.-]+', host):
        raise AppError('INVALID_SOURCE_CONFIG', '源数据库主机名非法')
    return f'jdbc:postgresql://{host}:{port}/{quote(database, safe="")}'


def _driver():
    global _LOADED_JAR
    import jpype
    jar = Path(os.getenv('OPS_GAUSSDB_JDBC_JAR', '/drivers/gsjdbc4-1.1.jar')).resolve()
    if not jar.is_file():
        raise AppError('GAUSSDB_DRIVER_UNAVAILABLE', '请挂载已核验的高斯 JDBC 驱动文件', 503)
    with _JVM_LOCK:
        if _LOADED_JAR is not None and _LOADED_JAR != jar:
            raise AppError('GAUSSDB_DRIVER_UNAVAILABLE', '更换 JDBC 驱动后须重启 API 和 worker', 503)
        if not jpype.isJVMStarted():
            jpype.startJVM('-Duser.timezone=UTC', classpath=[str(jar)], convertStrings=False, interrupt=False)
            _LOADED_JAR = jar
            if threading.current_thread() is not threading.main_thread():
                # JPype starts its initiating thread as non-daemon, even in a request pool.
                jpype.java.lang.Thread.detach()
                jpype.java.lang.Thread.attachAsDaemon()
        if _LOADED_JAR != jar:
            raise AppError('GAUSSDB_DRIVER_UNAVAILABLE', 'JVM 已由其他组件启动，请检查驱动配置并重启', 503)
        return jpype.JClass('org.postgresql.Driver')()


def _java(name):
    import jpype
    return jpype.JClass(name)


def connect(options, timeout):
    mode = options.get('sslmode')
    if mode not in {'disable', 'require', 'verify-ca', 'verify-full'} or mode in {'verify-ca', 'verify-full'} and not options.get('sslrootcert'):
        raise AppError('SOURCE_TLS_REQUIRED', '高斯连接必须明确配置传输方式，验证证书的 TLS 模式需提供 CA 证书')
    url = _url(options)
    raw = connection = None
    stage = 'driver_load'
    try:
        driver = _driver()
        properties = _java('java.util.Properties')()
        values = {'user': options.get('user', ''), 'password': options.get('password', ''),
                  'sslmode': mode, 'connectTimeout': min(10, timeout, options.get('connect_timeout', 10)),
                  'socketTimeout': timeout}
        if mode == 'disable':
            values['ssl'] = 'false'
        elif mode in {'verify-ca', 'verify-full'}:
            values['sslrootcert'] = options['sslrootcert']
        for name, value in values.items():
            properties.setProperty(name, str(value))
        stage = 'connect'
        raw = driver.connect(url, properties)
        if raw is None:
            raise _failure()
        stage = 'set_autocommit'
        raw.setAutoCommit(False)
        # Gauss 505 may forbid changing session defaults; enforce read-only on this transaction.
        connection = _Connection(raw, timeout, tuple(options.values()))
        cursor = connection.cursor()
        try:
            cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            cursor.execute('SHOW transaction_isolation')
            isolation = cursor.fetchall()
            cursor.execute('SHOW transaction_read_only')
            readonly = cursor.fetchall()
            if not isolation or str(next(iter(isolation[0].values()))).lower() != 'repeatable read' or not readonly or str(next(iter(readonly[0].values()))).lower() not in {'on', 'true'}:
                raise AppError('SOURCE_READ_ONLY_REQUIRED', '源数据库未建立可重复读的只读事务', 502)
        finally:
            cursor.close()
        return connection
    except Exception as error:
        failure = error if isinstance(error, AppError) else _failure(error, stage, tuple(options.values()), include_message=True)
        if connection is not None:
            connection.close()
        elif raw is not None:
            try:
                raw.close()
            except Exception:
                pass
        if isinstance(error, AppError):
            raise
        if isinstance(error, (ImportError, OSError)):
            raise AppError('SOURCE_DRIVER_UNAVAILABLE', '高斯 JDBC 驱动或 Java 运行环境不可用', 503) from None
        raise failure from None


def _bind(statement, index, value):
    if value is None:
        statement.setNull(index, 0)
    elif type(value) is bool:
        statement.setBoolean(index, value)
    elif isinstance(value, Decimal) or type(value) is int and not -(2 ** 63) <= value < 2 ** 63:
        if not Decimal(value).is_finite():
            raise AppError('INVALID_SQL_PARAMETER', '绑定数值必须有限')
        statement.setBigDecimal(index, _java('java.math.BigDecimal')(str(value)))
    elif type(value) is int:
        statement.setLong(index, value)
    elif type(value) is float and math.isfinite(value):
        statement.setDouble(index, value)
    elif isinstance(value, datetime):
        if value.utcoffset() is not None:
            statement.setObject(index, _java('java.time.OffsetDateTime').parse(value.isoformat()))
        else:
            statement.setObject(index, _java('java.time.LocalDateTime').parse(value.isoformat()))
    elif isinstance(value, date):
        statement.setDate(index, _java('java.sql.Date').valueOf(value.isoformat()))
    elif isinstance(value, str):
        statement.setString(index, value)
    else:
        raise AppError('INVALID_SQL_PARAMETER', '绑定参数仅接受有限标量或 null')


def _timestamp(text, aware=False):
    fraction = re.search(r'\d{2}:\d{2}:\d{2}\.(\d+)', text)
    if fraction and any(char != '0' for char in fraction[1][6:]):
        raise AppError('INVALID_SOURCE_VALUE', '源时间精度超过可保真保存的微秒')
    try:
        value = datetime.fromisoformat(text.replace(' ', 'T', 1))
    except ValueError:
        raise AppError('INVALID_SOURCE_VALUE', '源时间超出可保真保存的范围') from None
    if aware and value.utcoffset() is None:
        raise AppError('INVALID_SOURCE_VALUE', '源时间缺少时区')
    return value


def _value(result, column, kind, name):
    value = result.getObject(column)
    if value is None:
        return None
    name = name.lower()
    if name in {'json', 'jsonb'}:
        return json.loads(str(result.getString(column)))
    if kind in {2, 3}:
        value = Decimal(str(value))
        if value.is_finite():
            return value
    elif kind in {-6, -5, 4, 5}:
        return int(value)
    elif kind in {-7, 16}:
        return bool(value)
    elif kind in {6, 7, 8}:
        value = float(value)
        if math.isfinite(value):
            return value
    elif kind in {1, 12, -1, -15, -9, -16}:
        return str(value)
    elif kind == 91:
        try:
            return date.fromisoformat(str(result.getString(column)))
        except ValueError:
            raise AppError('INVALID_SOURCE_VALUE', '源日期超出可保真保存的范围') from None
    elif kind == 2014 or name in {'timestamptz', 'timestamp with time zone'}:
        return _timestamp(str(result.getString(column)), aware=True)
    elif kind == 93:
        return _timestamp(str(result.getString(column)))
    raise AppError('INVALID_SOURCE_VALUE', '源结果包含无法保真保存的类型或数值')


class _Connection:
    def __init__(self, raw, timeout, redactions=()):
        self._raw, self._timeout, self._closed = raw, timeout, False
        self._redactions = redactions
        self._cursors = set()
        self._rolled_back = False

    def cursor(self, name=None, cursor_factory=None):
        if self._closed:
            raise _failure()
        cursor = _Cursor(self)
        self._cursors.add(cursor)
        return cursor

    def rollback(self):
        if not self._closed and not self._rolled_back:
            self._rolled_back = True
            try:
                self._raw.rollback()
            except Exception as error:
                raise _failure(error, 'rollback') from None

    def close(self):
        if self._closed:
            return
        self._closed = True
        for cursor in tuple(self._cursors):
            cursor.close()
        try:
            self._raw.close()
        except Exception:
            pass


class _Cursor:
    def __init__(self, connection):
        self.connection = connection
        self.description = None
        self._statement = self._result = None
        self._columns = []
        self._closed = False
        self._operation = 'query'

    def _release(self):
        for resource in (self._result, self._statement):
            if resource is not None:
                try:
                    resource.close()
                except Exception:
                    pass
        self._result = self._statement = None
        self.description = None
        self._columns = []

    def execute(self, sql, parameters=None):
        if self._closed or self.connection._closed:
            raise _failure()
        prepared, values = _compile(sql, parameters)
        self._release()
        self._operation = _OPERATIONS.get(sql.strip(), 'query')
        stage = self._operation + '.prepare_statement'
        try:
            self._statement = self.connection._raw.prepareStatement(prepared, 1003, 1007)
            stage = self._operation + '.query_timeout'
            self._statement.setQueryTimeout(self.connection._timeout)
            stage = self._operation + '.fetch_size'
            self._statement.setFetchSize(500)
            stage = self._operation + '.bind'
            for index, value in enumerate(values, 1):
                _bind(self._statement, index, value)
            self.connection._rolled_back = False
            stage = self._operation + '.execute'
            if self._statement.execute():
                stage = self._operation + '.metadata'
                self._result = self._statement.getResultSet()
                meta = self._result.getMetaData()
                self._columns = [(str(meta.getColumnLabel(index)), int(meta.getColumnType(index)), str(meta.getColumnTypeName(index))) for index in range(1, meta.getColumnCount() + 1)]
                self.description = [(name, kind) for name, kind, type_name in self._columns]
            return self
        except Exception as error:
            self._release()
            if isinstance(error, AppError):
                raise
            raise _failure(error, stage, self.connection._redactions, include_message=self._operation != 'query') from None

    def fetchmany(self, size=500):
        if self._closed or self.connection._closed:
            raise _failure()
        rows = []
        try:
            while self._result is not None and len(rows) < size and self._result.next():
                rows.append({name: _value(self._result, index, kind, type_name) for index, (name, kind, type_name) in enumerate(self._columns, 1)})
            return rows
        except Exception as error:
            self._release()
            if isinstance(error, AppError):
                raise
            raise _failure(error, self._operation + '.read_rows', self.connection._redactions, include_message=self._operation != 'query') from None

    def fetchall(self):
        rows = []
        while batch := self.fetchmany():
            rows.extend(batch)
        return rows

    def close(self):
        if not self._closed:
            self._closed = True
            self._release()
            self.connection._cursors.discard(self)
