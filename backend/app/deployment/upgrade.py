"""Apply the additive schema changes required before the new API starts."""

import json

from sqlalchemy import inspect
from sqlalchemy.engine import make_url

from .probe import schema_probe
from ..db import _ensure_parse_retry_column, advisory_lock, engine_for
from ..settings import get_settings


def upgrade_database(settings=None):
    try:
        settings = settings or get_settings()
        if make_url(settings.database_url).get_backend_name() not in {'postgresql', 'sqlite'}:
            return {'ok': False, 'code': 'DATABASE_UNAVAILABLE'}
        engine = engine_for(settings.database_url)
        with advisory_lock(engine, 'deployment-upgrade') as (acquired, _):
            if not acquired:
                return {'ok': False, 'code': 'UPGRADE_BUSY'}
            if 'parse_policies' in inspect(engine).get_table_names():
                _ensure_parse_retry_column(engine)
        result = schema_probe(settings)
        if result.get('ok'):
            return {'ok': True, 'code': 'OK', 'schema_version': result['schema_version']}
        return {'ok': False, 'code': result.get('code', 'UPGRADE_FAILED')}
    except Exception:
        return {'ok': False, 'code': 'UPGRADE_FAILED'}


def main():
    result = upgrade_database()
    print(json.dumps(result, ensure_ascii=True, separators=(',', ':')))
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
