from contextlib import contextmanager
import ssl
import sys
from types import SimpleNamespace

import pytest

from test_api import PREFIX, client, connection, login


def create_source(client, kind='mysql', **options):
    return client.post(PREFIX + '/connections', json={
        'name': 'source', 'type': kind,
        'config': {'host': 'source.test', 'port': 3306 if kind == 'mysql' else 5432,
                   'database': 'app', 'username': 'reader', **options},
        'secrets': {'password': 'private-test-password'},
    })


@pytest.mark.parametrize('kind', ['mysql', 'postgresql', 'gaussdb'])
def test_new_database_connections_default_to_explicit_plaintext(client, kind):
    login(client)
    response = create_source(client, kind)
    assert response.status_code == 201, response.text
    assert response.json()['config']['sslmode'] == 'disable'


@pytest.mark.parametrize('mode', ['disable', 'require', 'verify-ca', 'verify-full'])
def test_transport_can_change_without_replacing_connection_identity(client, mode):
    login(client)
    response = create_source(client, sslmode=mode)
    assert response.status_code == 201, response.text
    identifier = response.json()['id']
    assert response.json()['config']['sslmode'] == mode
    changed = client.patch(PREFIX + f'/connections/{identifier}', json={'config': {'sslmode': 'disable'}})
    assert changed.status_code == 200, changed.text
    assert changed.json()['config']['sslmode'] == 'disable'


@pytest.mark.parametrize('kind', ['ragflow', 'model'])
def test_http_certificate_verification_is_independently_configurable(client, kind):
    login(client)
    config = {'base_url': 'https://service.test', 'verify_tls': False}
    if kind == 'model':
        config['model'] = 'test-model'
    response = client.post(PREFIX + '/connections', json={
        'name': 'service', 'type': kind, 'config': config, 'secrets': {'api_key': 'private-test-key'},
    })
    assert response.status_code == 201, response.text
    assert response.json()['config']['verify_tls'] is False
    changed = client.patch(PREFIX + '/connections/' + response.json()['id'], json={'config': {'verify_tls': True}})
    assert changed.status_code == 200
    assert changed.json()['config']['verify_tls'] is True


@pytest.mark.parametrize('config', [{'sslmode': 'prefer'}, {'sslmode': False}, {'sslmode': []}, {'sslmode': {}}, {'verify_tls': False}])
def test_invalid_database_transport_configuration_is_rejected(client, config):
    login(client)
    assert create_source(client, **config).status_code == 422


def test_legacy_connections_report_and_preserve_their_effective_transport(client, monkeypatch):
    from app.models import Connection
    login(client)
    monkeypatch.setenv('OPS_GAUSSDB_VENDOR_DRIVER', 'jdbc')
    client.app.state.settings.gaussdb_sslmode = 'disable'
    with client.app.state.session_factory() as db:
        for kind in ['mysql', 'postgresql', 'gaussdb', 'ragflow']:
            db.add(Connection(id='old-' + kind, name=kind, type=kind, config={}))
        db.commit()
    for kind in ['mysql', 'postgresql', 'gaussdb', 'ragflow']:
        response = client.get(PREFIX + '/connections/old-' + kind)
        config = response.json()['config']
        if kind == 'ragflow':
            assert config['verify_tls'] is True
        else:
            assert config['sslmode'] == ('disable' if kind == 'gaussdb' else 'verify-full')


def test_unused_connection_can_be_deleted_but_requires_csrf(client):
    login(client)
    identifier = connection(client)
    token = client.headers.pop('X-CSRF-Token')
    assert client.delete(PREFIX + '/connections/' + identifier).status_code == 403
    client.headers['X-CSRF-Token'] = token
    response = client.delete(PREFIX + '/connections/' + identifier)
    assert response.status_code == 200, response.text
    assert response.json() == {'id': identifier, 'deleted': True}
    assert client.get(PREFIX + '/connections/' + identifier).status_code == 404
    assert client.delete(PREFIX + '/connections/' + identifier).status_code == 404


def test_transport_can_be_updated_when_source_identity_is_locked(client):
    from app.models import Run
    login(client)
    identifier = create_source(client, sslmode='verify-full').json()['id']
    with client.app.state.session_factory() as db:
        db.add(Run(kind='METADATA', status='SUCCEEDED', input_snapshot={'connection_id': identifier}))
        db.commit()
    response = client.patch(PREFIX + '/connections/' + identifier, json={'config': {'sslmode': 'disable'}})
    assert response.status_code == 200, response.text
    assert response.json()['config']['sslmode'] == 'disable'
    assert client.patch(PREFIX + '/connections/' + identifier,
                        json={'config': {'host': 'another.test'}}).status_code == 409


@pytest.mark.parametrize('reference', ['workflow', 'run', 'file', 'document', 'policy',
    'source_workflow', 'source_run', 'source_preview', 'model_run', 'operation', 'document_metadata'])
def test_connection_deletion_preserves_all_existing_references(client, reference):
    from app.models import Document, File, Operation, ParsePolicy, Run, Workflow
    login(client)
    identifier = connection(client, 'target')
    other = connection(client, 'other')
    with client.app.state.session_factory() as db:
        if reference == 'workflow':
            db.add(Workflow(name='used', instance_id=identifier, config={}))
        elif reference == 'run':
            db.add(Run(kind='WORKFLOW', instance_id=identifier, status='SUCCEEDED'))
        elif reference == 'file':
            db.add(File(instance_id=identifier, original_name='a.txt', upload_name='a.txt'))
        elif reference in {'document', 'document_metadata'}:
            db.add(Document(instance_id=identifier if reference == 'document' else other,
                            dataset_id='kb', document_id='doc', metadata_source='sql:' + identifier + ':hash'))
        elif reference == 'policy':
            db.add(ParsePolicy(instance_id=identifier, enabled=False))
        elif reference == 'source_workflow':
            db.add(Workflow(name='used', instance_id=other, config={'source': {'connection_id': identifier}}))
        elif reference in {'source_run', 'source_preview', 'model_run'}:
            db.add(Run(kind='METADATA', instance_id=other, status='SUCCEEDED',
                       config_snapshot={'source': {'connection_id': identifier}} if reference == 'source_run' else {},
                       input_snapshot={('model_connection_id' if reference == 'model_run' else 'connection_id'): identifier}
                       if reference != 'source_run' else {}))
        else:
            db.add(Operation(step='metadata', status='SUCCEEDED', input_data={
                'nested': [{'metadata_source': 'sql:' + identifier + ':hash'}]}))
        db.commit()
    response = client.delete(PREFIX + '/connections/' + identifier)
    assert response.status_code == 409, response.text
    assert response.json()['error']['code'] == 'CONNECTION_IN_USE'
    assert client.get(PREFIX + '/connections/' + identifier).status_code == 200


@pytest.mark.parametrize('kind', ['mysql', 'postgresql', 'gaussdb'])
@pytest.mark.parametrize('mode', ['disable', 'require', 'verify-ca', 'verify-full'])
def test_database_drivers_honor_each_explicit_transport_mode(monkeypatch, kind, mode):
    import psycopg
    import pymysql
    from app.integrations import sources
    from app.settings import Settings
    received, statements = [], []

    class Cursor:
        def execute(self, statement, *args):
            statements.append(statement)
        def close(self):
            pass

    class Database:
        _secure = mode != 'disable'
        def cursor(self):
            return Cursor()
        def rollback(self):
            pass
        def close(self):
            pass

    def connect(**options):
        received.append(options)
        return Database()

    @contextmanager
    def root_cert(config, settings):
        yield '/certificates/source.pem'

    monkeypatch.setattr(pymysql, 'connect', connect)
    monkeypatch.setattr(psycopg, 'connect', connect)
    monkeypatch.setattr(sources, '_source_root_cert', root_cert)
    monkeypatch.setenv('OPS_GAUSSDB_VENDOR_DRIVER', 'jdbc')
    monkeypatch.setitem(sys.modules, 'app.integrations.gauss_jdbc', SimpleNamespace(connect=lambda options, timeout: connect(**options)))
    settings = Settings(gaussdb_sslmode='disable')
    with sources.source_session({'type': kind, '_settings': settings, 'config': {
        'host': 'source.test', 'database': 'app', 'username': 'reader', 'sslmode': mode},
        'secrets': {'password': 'private-test-password'}}):
        pass
    options = received[0]
    if kind == 'mysql':
        if mode == 'disable':
            assert options['ssl_disabled'] is True
            assert not options.get('ssl')
        else:
            context = options['ssl']
            assert context.verify_mode == (ssl.CERT_NONE if mode == 'require' else ssl.CERT_REQUIRED)
            assert context.check_hostname is (mode == 'verify-full')
        assert 'START TRANSACTION READ ONLY' in statements
    else:
        assert options['sslmode'] == mode
        if mode in {'verify-ca', 'verify-full'}:
            assert options['sslrootcert'] == '/certificates/source.pem'
        else:
            assert options.get('sslrootcert') != '/certificates/source.pem'


def test_http_skip_verification_does_not_load_ca_or_change_other_connections():
    from app.integrations.common import tls_context
    skipped = tls_context({'verify_tls': False, 'ca_bundle_name': 'not-mounted.pem'})
    assert skipped.verify_mode == ssl.CERT_NONE and not skipped.check_hostname
    strict = tls_context({})
    assert strict.verify_mode == ssl.CERT_REQUIRED and strict.check_hostname


@pytest.mark.parametrize('mode', ['require', 'verify-ca', 'verify-full'])
def test_mysql_encrypted_modes_never_accept_a_plaintext_connection(monkeypatch, mode):
    import pymysql
    from app.core import AppError
    from app.integrations.sources import source_session
    closed = []
    database = SimpleNamespace(_secure=False, rollback=lambda: None, close=lambda: closed.append(True))
    monkeypatch.setattr(pymysql, 'connect', lambda **options: database)
    with pytest.raises(AppError) as failure:
        with source_session({'type': 'mysql', 'config': {'sslmode': mode}, 'secrets': {}}):
            pytest.fail('plaintext connection must not reach the query')
    assert failure.value.code == 'SOURCE_TLS_REQUIRED'
    assert closed == [True]
