"""Initialize only a completely empty system database; never upgrade existing data."""

import json
import sys

from sqlalchemy import inspect
from sqlalchemy.engine import make_url

from . import SCHEMA_VERSION
from .probe import _other_relations, schema_probe
from ..db import advisory_lock, engine_for, init_db
from ..settings import get_settings


def initialize_database(settings=None):
    try:
        settings = settings or get_settings()
        if make_url(settings.database_url).get_backend_name() not in {'postgresql', 'sqlite'}:
            return {'ok': False, 'code': 'DATABASE_UNAVAILABLE'}
        engine = engine_for(settings.database_url)
        with advisory_lock(engine, 'deployment-initialize') as (acquired, _):
            if not acquired:
                return {'ok': False, 'code': 'INITIALIZATION_BUSY'}
            with engine.connect() as connection:
                inspector = inspect(connection)
                if inspector.get_table_names() or inspector.get_view_names() or _other_relations(inspector):
                    return {'ok': False, 'code': 'DATABASE_NOT_EMPTY'}
            init_db(settings)
            result = schema_probe(settings)
            if result.get('ok') and result.get('schema_version') == SCHEMA_VERSION:
                return {'ok': True, 'code': 'OK', 'schema_version': SCHEMA_VERSION,
                        'table_count': len(result['tables'])}
            return {'ok': False, 'code': 'INITIALIZATION_FAILED'}
    except Exception:
        return {'ok': False, 'code': 'INITIALIZATION_FAILED'}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    result = {'ok': False, 'code': 'INVALID_ARGUMENTS'} if argv else initialize_database()
    print(json.dumps(result, ensure_ascii=True, separators=(',', ':')))
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
