import hashlib

import pytest

from app.models import File, Operation, Run
from app.routes.common import operation_json
from test_worker import store


def rows(factory, *, key_column=None, business_key=None, url=None, frozen=None, step='download'):
    with factory() as db:
        run = Run(kind='WORKFLOW', instance_id='rf', status='FAILED', config_snapshot={
            'source': {'type': 'sql', 'mapping': {'business_key': key_column, 'file_url': 'url'}}})
        file = File(instance_id='rf', business_key=business_key, source_url=url, source_version='new',
                    original_name='report.pdf', upload_name='report.pdf')
        db.add_all([run, file]); db.flush()
        op = Operation(run_id=run.id, file_id=file.id, step=step, status='FAILED',
                       input_data={'source_version': 'old', **({'_source_identity': frozen} if frozen else {})})
        db.add(op); db.commit()
        return operation_json(db, op)


@pytest.mark.parametrize('key', ['0', '9007199254740993123456789', 'url:a-real-business-key'])
def test_download_shows_configured_primary_key_as_exact_text(store, key):
    _, factory = store
    result = rows(factory, key_column='id', business_key=key, url='https://files.test/new.pdf')
    assert result['source_identity'] == {'kind': 'primary_key', 'value': key}


def test_unconfigured_key_shows_original_url_instead_of_internal_hash_with_existing_redaction(store):
    _, factory = store
    url = 'https://user:password@files.test/report.pdf?token=secret#fragment'
    key = 'url:' + hashlib.sha256(url.encode()).hexdigest()
    result = rows(factory, business_key=key, url=url)
    assert result['source_identity'] == {'kind': 'url', 'value': 'https://files.test/report.pdf'}
    assert 'secret' not in str(result) and 'password' not in str(result)


def test_frozen_identity_wins_over_later_file_url(store):
    _, factory = store
    result = rows(factory, business_key='url:new', url='https://files.test/new.pdf',
                  frozen={'kind': 'url', 'value': 'https://files.test/original.pdf'})
    assert result['source_identity']['value'] == 'https://files.test/original.pdf'


@pytest.mark.parametrize('url,expected', [
    ('HTTPS://user:password@files.test/report.pdf?token=secret#fragment', 'https://files.test/report.pdf'),
    (' \u3000HTTPS://user:password@files.test/report.pdf?token=secret#fragment', 'https://files.test/report.pdf'),
    ('https://[broken/report.pdf?token=secret', '[无效 URL]'),
])
def test_invalid_download_urls_never_break_result_listing_or_expose_credentials(store, url, expected):
    _, factory = store
    result = rows(factory, frozen={'kind': 'url', 'value': url})
    assert result['source_identity']['value'] == expected


def test_legacy_unverifiable_url_and_non_download_steps_do_not_invent_an_identity(store):
    _, factory = store
    assert rows(factory, business_key='unknown', url='https://files.test/new.pdf')['source_identity'] is None
    assert rows(factory, key_column='id', business_key='42', step='upload')['source_identity'] is None


def test_new_download_freezes_identity_once_and_scan_without_file_has_no_identity(store):
    from app.executor import operation
    _, factory = store
    with factory() as db:
        run = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={'source': {
            'type': 'sql', 'mapping': {'file_url': 'url'}}})
        file = File(instance_id='rf', source_url='https://files.test/original.pdf',
                    original_name='report.pdf', upload_name='report.pdf')
        db.add_all([run, file]); db.flush()
        op = operation(db, run, 'download', file=file)
        db.commit()
        assert op.input_data['_source_identity'] == {'kind': 'url', 'value': 'https://files.test/original.pdf'}
        file.source_url = 'https://files.test/new.pdf'
        assert operation(db, run, 'download', file=file).input_data['_source_identity']['value'].endswith('/original.pdf')
        scan = operation(db, run, 'download', input_data={'source_scan': True})
        db.commit()
        assert operation_json(db, scan)['source_identity'] is None
