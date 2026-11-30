"""Read-only installer probes. Stdout contains one safe JSON object."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
import hashlib
import importlib.util
import io
import json
import logging
import os
from pathlib import Path
import shutil
import sys

from cryptography.fernet import Fernet
from sqlalchemy import UniqueConstraint, func, inspect, select
from sqlalchemy.engine import make_url

from . import SCHEMA_VERSION
from ..core import ACTIVE_RUNS, AppError, decrypt_secrets
from ..db import engine_for
from ..metadata_isolation import isolated_metadata_predicate, uncertain_predicate
from ..models import Base, Connection, NotificationChannel, NotificationDelivery, Operation, ParseSession, Run
from ..settings import get_settings


def _hash(value):
    return hashlib.sha256(value).hexdigest()


def runtime_probe(settings=None):
    settings = settings or get_settings()
    import sqlglot
    try:
        Fernet(settings.encryption_key())
        key_readable = True
    except Exception:
        key_readable = False
    jar = Path(os.getenv('OPS_GAUSSDB_JDBC_JAR', '/drivers/gsjdbc4-1.1.jar'))
    vendor_driver = os.getenv('OPS_GAUSSDB_VENDOR_DRIVER', '')
    driver_valid = vendor_driver in {'', 'psycopg2', 'jdbc'}
    # Never echo arbitrary environment values, filenames or subprocess output.
    result = {'ok': True, 'code': 'OK', 'python': '.'.join(map(str, sys.version_info[:3])),
              'sqlglot': sqlglot.__version__,
              'sources_sha256': _hash((Path(__file__).parents[1] / 'integrations' / 'sources.py').read_bytes()),
              'java_available': shutil.which('java') is not None,
              'jpype_available': importlib.util.find_spec('jpype') is not None,
              'jar_exists': jar.is_file(), 'vendor_driver': vendor_driver if driver_valid else 'invalid',
              'key_readable': key_readable}
    result['ok'] = (sys.version_info >= (3, 11) and key_readable and driver_valid
                    and result['java_available'] and result['jpype_available']
                    and (vendor_driver != 'jdbc' or result['jar_exists']))
    if not result['ok']:
        result['code'] = 'RUNTIME_UNAVAILABLE'
    return result


def _location(error):
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        details = getattr(error, 'errors', None)
        if isinstance(details, list) and details and isinstance(details[0], dict):
            line, column = details[0].get('line'), details[0].get('col')
            return (line if isinstance(line, int) and line > 0 else None,
                    column if isinstance(column, int) and column > 0 else None)
        error = error.__cause__ or error.__context__
    return None, None


def sql_probe(sql):
    from ..integrations.sources import _parameter_tokens, prepare_sql
    result = {'ok': False, 'code': 'INVALID_SQL', 'valid': False, 'length': len(sql),
              'sha256': _hash(sql.encode('utf-8')), 'line': None, 'column': None}
    logger = logging.getLogger('sqlglot')
    was_disabled = logger.disabled
    logger.disabled = True
    try:
        # Bind neutral placeholders only; no source connection or caller values are needed.
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            parameters = {name: None for _, _, name in _parameter_tokens(sql, 'postgres')}
            prepare_sql(sql, parameters)
        result.update(ok=True, code='OK', valid=True)
    except Exception as error:
        if isinstance(error, AppError) and error.code in {'INVALID_SQL', 'INVALID_SQL_PARAMETER', 'READ_ONLY_SQL_REQUIRED'}:
            result['code'] = error.code
        result['line'], result['column'] = _location(error)
    finally:
        logger.disabled = was_disabled
    return result


@contextmanager
def _read_connection(settings):
    url = make_url(settings.database_url)
    if url.get_backend_name() not in {'postgresql', 'sqlite'}:
        raise ValueError('unsupported system database')
    if url.get_backend_name() == 'sqlite' and url.database not in {None, '', ':memory:'}:
        # sqlite's default connection would create a missing file even during inspection.
        if not Path(url.database).is_file():
            raise FileNotFoundError
    with engine_for(settings.database_url).connect() as connection:
        if connection.dialect.name == 'postgresql':
            connection.exec_driver_sql('SET TRANSACTION READ ONLY')
        yield connection


def _type(type_, dialect):
    generic = type_.as_generic()
    result = [type(generic).__name__, getattr(generic, 'length', None)]
    if dialect != 'sqlite' and hasattr(generic, 'timezone'):
        result.append(generic.timezone)
    return result


def _predicate(value):
    if value is None:
        return None
    import sqlglot
    from sqlglot import exp
    tree = sqlglot.parse_one(str(value), read='postgres')
    # pg_get_expr adds casts and renders IN as = ANY(ARRAY[...]).
    def strip(node):
        for key, value in list(node.args.items()):
            if isinstance(value, exp.Expression):
                node.set(key, strip(value))
            elif isinstance(value, list):
                node.set(key, [strip(item) if isinstance(item, exp.Expression) else item for item in value])
        return node.this if isinstance(node, (exp.Cast, exp.Paren)) else node
    tree = strip(tree)
    def normalize(node):
        if isinstance(node, exp.EQ) and isinstance(node.expression, exp.Any):
            array = node.expression.this
            while isinstance(array, (exp.Paren, exp.Cast)):
                array = array.this
            if isinstance(array, exp.Array):
                return exp.In(this=node.this, expressions=array.expressions)
        return node
    return tree.transform(normalize).sql(dialect='postgres')


def _expected_schema(dialect):
    result = {}
    for name, table in sorted(Base.metadata.tables.items()):
        result[name] = {
            'columns': {column.name: [_type(column.type, dialect), column.nullable] for column in table.columns},
            'pk': [column.name for column in table.primary_key.columns],
            'unique': sorted([list(constraint.columns.keys()) for constraint in table.constraints
                              if isinstance(constraint, UniqueConstraint)]),
            'foreign_keys': sorted([[element.parent.name, element.column.table.name, element.column.name]
                                    for element in table.foreign_keys]),
            'indexes': {index.name: [list(index.columns.keys()), bool(index.unique),
                                    _predicate(index.dialect_options[dialect].get('where'))] for index in table.indexes}}
    return result


def _actual_schema(connection, inspector, names):
    result = {}
    dialect = connection.dialect.name
    for name in names:
        result[name] = {
            'columns': {column['name']: [_type(column['type'], dialect), column['nullable']]
                        for column in inspector.get_columns(name)},
            'pk': inspector.get_pk_constraint(name)['constrained_columns'],
            'unique': sorted([constraint['column_names'] for constraint in inspector.get_unique_constraints(name)]),
            'foreign_keys': sorted([[parent, constraint['referred_table'], target]
                                    for constraint in inspector.get_foreign_keys(name)
                                    for parent, target in zip(constraint['constrained_columns'], constraint['referred_columns'])]),
            'indexes': {index['name']: [index['column_names'], bool(index['unique']),
                                       _predicate(index.get('dialect_options', {}).get(dialect + '_where'))]
                        for index in inspector.get_indexes(name) if not index.get('duplicates_constraint')}}
    return result


def _other_relations(inspector):
    relations = []
    for schema in inspector.get_schema_names():
        if schema == inspector.default_schema_name or schema == 'information_schema' or schema.startswith('pg_'):
            continue
        relations.extend(schema + '.' + name for name in
                         inspector.get_table_names(schema=schema) + inspector.get_view_names(schema=schema))
    return sorted(relations)


def schema_probe(settings=None, check_secrets=True):
    settings = settings or get_settings()
    try:
        with _read_connection(settings) as connection:
            inspector = inspect(connection)
            names = sorted(inspector.get_table_names())
            actual = _actual_schema(connection, inspector, names)
            other_relations = _other_relations(inspector)
            views = sorted(inspector.get_view_names())
            fingerprint = _hash(json.dumps({'tables': actual, 'other_relations': other_relations, 'views': views},
                                           sort_keys=True, separators=(',', ':')).encode())
            result = {'ok': True, 'code': 'OK', 'schema_version': 'empty', 'tables': names,
                      'fingerprint': fingerprint, 'credentials_decryptable': None}
            if not names and not other_relations and not views:
                return result
            if other_relations or views or actual != _expected_schema(connection.dialect.name):
                result.update(ok=False, code='SCHEMA_UNKNOWN', schema_version='unknown')
                return result
            result['schema_version'] = SCHEMA_VERSION
            if check_secrets:
                try:
                    for model in (Connection, NotificationChannel):
                        for encrypted in connection.scalars(select(model.secrets_encrypted)):
                            decrypt_secrets(encrypted, settings)
                except Exception:
                    result.update(ok=False, code='CREDENTIAL_DECRYPTION_FAILED', credentials_decryptable=False)
                    return result
                result['credentials_decryptable'] = True
            return result
    except Exception:
        return {'ok': False, 'code': 'DATABASE_UNAVAILABLE'}


def queues_probe(settings=None):
    settings = settings or get_settings()
    try:
        with _read_connection(settings) as connection:
            def count(model, predicate):
                return connection.scalar(select(func.count()).select_from(model).where(predicate))
            unknown, isolated, parsing = connection.execute(select(
                func.count(), func.count().filter(isolated_metadata_predicate()),
                func.count().filter(Operation.step == 'parse'))
                .select_from(Operation).where(uncertain_predicate())).one()
            return {'ok': True, 'code': 'OK',
                    'active_runs': count(Run, Run.status.in_(ACTIVE_RUNS)),
                    'queued_runs': count(Run, Run.status == 'QUEUED'),
                    'unknown_operations': unknown,
                    'isolated_metadata_operations': isolated,
                    'activation_blockers': unknown - isolated - parsing,
                    'metadata_isolation_policy': 'stopped-metadata-v1',
                    'active_parse_sessions': count(ParseSession, ParseSession.status.in_(['ACTIVE', 'DRAINING', 'PAUSED', 'BLOCKED'])),
                    'pending_notifications': count(NotificationDelivery, NotificationDelivery.status.in_(['PENDING', 'SENDING']))}
    except Exception:
        return {'ok': False, 'code': 'DATABASE_UNAVAILABLE'}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or argv[0] not in {'runtime', 'schema', 'queues', 'sql'}:
        print(json.dumps({'ok': False, 'code': 'INVALID_ARGUMENTS'}))
        return 2
    try:
        if argv[0] == 'sql':
            source = getattr(sys.stdin, 'buffer', sys.stdin).read()
            result = sql_probe(source.decode('utf-8') if isinstance(source, bytes) else source)
        else:
            result = {'runtime': runtime_probe, 'schema': schema_probe, 'queues': queues_probe}[argv[0]]()
    except Exception:
        result = {'ok': False, 'code': 'PROBE_FAILED'}
    print(json.dumps(result, ensure_ascii=True, separators=(',', ':')))
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
