from cryptography.fernet import Fernet
import pytest
from sqlalchemy import inspect, text

from app.db import engine_for, init_db
from app.settings import Settings


@pytest.fixture
def settings(tmp_path):
    return Settings(database_url='sqlite:///' + (tmp_path / 'migration.sqlite').as_posix(),
                    data_dir=tmp_path / 'data', master_key=Fernet.generate_key().decode(),
                    master_key_file='', operator_username='test-admin',
                    operator_password='test-password-12345')


def test_init_db_adds_parse_retry_limit_to_existing_policy_table(settings):
    from app.models import Base

    engine = engine_for(settings.database_url)
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text('ALTER TABLE parse_policies DROP COLUMN parse_retry_limit'))
        connection.execute(text("INSERT INTO connections "
                                "(id, name, type, config, secrets_encrypted, updated_at) "
                                "VALUES ('legacy', 'Legacy', 'ragflow', '{}', '', '2026-01-01')"))
        connection.execute(text("INSERT INTO parse_policies (instance_id, dataset_ids, enabled, "
                                "interval_minutes, running_threshold, round_limit) "
                                "VALUES ('legacy', '[]', 0, 30, 20, 60)"))
    init_db(settings)
    columns = {item['name'] for item in inspect(engine).get_columns('parse_policies')}
    with engine.connect() as connection:
        value = connection.scalar(text(
            "SELECT parse_retry_limit FROM parse_policies WHERE instance_id = 'legacy'"))
    assert 'parse_retry_limit' in columns and value == 0


def test_deployment_upgrade_applies_policy_column_before_schema_probe(settings):
    from app.deployment.upgrade import upgrade_database
    from app.models import Base

    engine = engine_for(settings.database_url)
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text('ALTER TABLE parse_policies DROP COLUMN parse_retry_limit'))
        connection.execute(text("INSERT INTO connections "
                                "(id, name, type, config, secrets_encrypted, updated_at) "
                                "VALUES ('legacy', 'Legacy', 'ragflow', '{}', '', '2026-01-01')"))
        connection.execute(text("INSERT INTO parse_policies (instance_id, dataset_ids, enabled, "
                                "interval_minutes, running_threshold, round_limit) "
                                "VALUES ('legacy', '[]', 0, 30, 20, 60)"))
    result = upgrade_database(settings)
    columns = {item['name'] for item in inspect(engine).get_columns('parse_policies')}
    with engine.connect() as connection:
        value = connection.scalar(text(
            "SELECT parse_retry_limit FROM parse_policies WHERE instance_id = 'legacy'"))
    assert result == {'ok': True, 'code': 'OK', 'schema_version': '288685b-14'}
    assert 'parse_retry_limit' in columns and value == 0
