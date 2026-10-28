from sqlalchemy import create_engine, inspect, text


def test_notification_upgrade_is_explicit_repeatable_and_preserves_legacy_rows():
    from app.notification_migration import migrate_notifications
    engine = create_engine('sqlite://')
    with engine.begin() as db:
        db.execute(text('CREATE TABLE runs (id VARCHAR(64) PRIMARY KEY, status TEXT, retained TEXT)'))
        db.execute(text("INSERT INTO runs VALUES ('legacy', 'SUCCEEDED', 'keep me')"))
    plan = migrate_notifications(engine)
    assert plan['run_cycle_column'] is True
    assert len(plan['tables']) == 3
    assert 'notification_cycle' not in {column['name'] for column in inspect(engine).get_columns('runs')}
    result = migrate_notifications(engine, apply=True)
    assert result['applied'] is True
    with engine.connect() as db:
        assert db.execute(text('SELECT id,status,retained,notification_cycle FROM runs')).one() == ('legacy', 'SUCCEEDED', 'keep me', 1)
        assert db.scalar(text('SELECT COUNT(*) FROM notification_deliveries')) == 0
    again = migrate_notifications(engine, apply=True)
    assert again['tables'] == [] and again['run_cycle_column'] is False
    engine.dispose()


def test_notification_upgrade_can_initialize_a_fresh_test_database():
    from app.notification_migration import migrate_notifications
    engine = create_engine('sqlite://')
    assert migrate_notifications(engine)['initialize_database'] is True
    assert inspect(engine).get_table_names() == []
    migrate_notifications(engine, apply=True)
    assert {'runs', 'notification_channels', 'notification_tasks', 'notification_deliveries'} <= set(inspect(engine).get_table_names())
    engine.dispose()
