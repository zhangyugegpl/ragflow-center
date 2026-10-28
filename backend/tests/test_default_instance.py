"""Default RAGFlow instance is a persisted, exclusive preference."""
from concurrent.futures import ThreadPoolExecutor
import threading
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.db import session_factory
from app.models import Connection
from test_api import PREFIX, client, connection, login
from test_postgresql import pg_settings


def test_default_instance_create_switch_and_clear_preserve_connections(client):
    login(client)
    first = connection(client, 'first')
    second = connection(client, 'second')
    first_before = client.get(PREFIX + '/connections/' + first).json()
    response = client.patch(PREFIX + '/connections/' + first, json={'config': {'is_default': True}})
    assert response.status_code == 200, response.text
    assert response.json()['config']['is_default'] is True
    response = client.patch(PREFIX + '/connections/' + second, json={'config': {'is_default': True}})
    assert response.status_code == 200, response.text
    first_after = client.get(PREFIX + '/connections/' + first).json()
    assert first_after['config']['is_default'] is False
    assert first_after['config']['base_url'] == first_before['config']['base_url']
    assert first_after['secret_configured'] == first_before['secret_configured']
    response = client.patch(PREFIX + '/connections/' + second, json={'name': 'renamed'})
    assert response.status_code == 200 and response.json()['config']['is_default'] is True
    response = client.patch(PREFIX + '/connections/' + second, json={'config': {'is_default': False}})
    assert response.status_code == 200
    rows = client.get(PREFIX + '/connections').json()['items']
    assert not any(row['config'].get('is_default') for row in rows)


def test_new_default_connection_clears_previous_default(client):
    login(client)
    first = connection(client)
    response = client.patch(PREFIX + '/connections/' + first, json={'config': {'is_default': True}})
    assert response.status_code == 200, response.text
    response = client.post(PREFIX + '/connections', json={
        'name': 'new default', 'type': 'ragflow',
        'config': {'base_url': 'https://new.example', 'is_default': True},
        'secrets': {'api_key': 'test-key'},
    })
    assert response.status_code == 201, response.text
    assert response.json()['config']['is_default'] is True
    assert client.get(PREFIX + '/connections/' + first).json()['config']['is_default'] is False


@pytest.mark.parametrize('value', ['true', 1, None, []])
def test_default_instance_rejects_non_boolean_values(client, value):
    login(client)
    identifier = connection(client)
    response = client.patch(PREFIX + '/connections/' + identifier, json={'config': {'is_default': value}})
    assert response.status_code == 422
    assert client.get(PREFIX + '/connections/' + identifier).json()['config'].get('is_default', False) is False


def test_default_instance_is_not_accepted_on_database_connections(client):
    login(client)
    response = client.post(PREFIX + '/connections', json={
        'name': 'source', 'type': 'mysql',
        'config': {'host': 'localhost', 'port': 3306, 'database': 'db', 'username': 'reader', 'is_default': True},
        'secrets': {'password': 'test-password'},
    })
    assert response.status_code == 422


def test_postgres_simultaneous_default_changes_leave_one_default(pg_settings):
    from app.routes.configurations import lock_default_instance, set_default_connection
    factory = session_factory(pg_settings)
    identifiers = [uuid4().hex, uuid4().hex]
    with factory() as db:
        db.add_all([Connection(id=identifier, type='ragflow', name=identifier,
                               config={'base_url': 'https://example.test'}) for identifier in identifiers])
        db.commit()
    barrier = threading.Barrier(2)
    def choose(identifier):
        with factory() as db:
            barrier.wait(timeout=5)
            lock_default_instance(db)
            item = db.get(Connection, identifier)
            item.config = {**item.config, 'is_default': True}
            set_default_connection(db, item)
            db.commit()
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(choose, identifiers))
    with factory() as db:
        assert sum(bool(item.config.get('is_default')) for item in db.scalars(
            select(Connection).where(Connection.id.in_(identifiers)))) == 1
