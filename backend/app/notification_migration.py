"""Explicit, additive upgrade for existing installations."""
from sqlalchemy import inspect, text

from .models import Base, NotificationChannel, NotificationDelivery, NotificationTask


def migrate_notifications(engine, apply=False):
    with engine.begin() as connection:
        if apply and connection.dialect.name == 'postgresql':
            connection.execute(text("SELECT pg_advisory_xact_lock(1876374283)"))
        inspector = inspect(connection)
        existing = set(inspector.get_table_names())
        tables = [item.__table__ for item in (NotificationChannel, NotificationTask, NotificationDelivery)]
        fresh = 'runs' not in existing
        add_cycle = not fresh and 'notification_cycle' not in {item['name'] for item in inspector.get_columns('runs')}
        result = {'initialize_database': fresh, 'run_cycle_column': add_cycle,
                  'tables': [table.name for table in tables if table.name not in existing], 'applied': apply}
        if apply:
            if fresh:
                Base.metadata.create_all(connection)
            else:
                if add_cycle:
                    connection.execute(text('ALTER TABLE runs ADD COLUMN notification_cycle INTEGER NOT NULL DEFAULT 1'))
                for table in tables:
                    table.create(connection, checkfirst=True)
        return result
