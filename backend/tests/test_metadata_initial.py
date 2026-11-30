from copy import deepcopy
import json

import httpx
import pytest

from app.core import AppError
from app.integrations.ragflow import Ragflow
from app.models import Operation, now
from test_metadata import MetadataRemote, preview_run
from test_metadata_overwrite import SQL_VALUES, metadata_operation
from test_worker import store


@pytest.fixture
def metadata_api():
    state = {'old': 'missing', 'puts': [], 'gets': 0, 'timeout': False, 'readback_missing': False}

    def respond(request):
        if request.method == 'PUT':
            assert request.url.path == '/api/v1/datasets/a/documents/doc'
            if state.get('reject'):
                return httpx.Response(400, json={'code': 400, 'message': 'invalid metadata'})
            values = json.loads(request.content)['meta_fields']
            state['puts'].append(values)
            state['actual'] = {**(state['old'] if isinstance(state['old'], dict) else {}), **values}
            if state['timeout']:
                raise httpx.ReadTimeout('response lost', request=request)
            return httpx.Response(200, json={'code': 0, 'data': {}})
        assert request.url.path == '/api/v1/datasets/a/documents'
        assert request.url.params['id'] == 'doc'
        state['gets'] += 1
        if state['puts'] and state.get('readback_status'):
            return httpx.Response(state['readback_status'], json={'code': 1, 'message': 'read unavailable'})
        value = state.get('actual', state['old'])
        document = {'id': 'doc', 'name': 'sample.txt', 'run': '0'}
        if value != 'missing' and not (state['puts'] and state['readback_missing']):
            document['meta_fields'] = deepcopy(value)
        return httpx.Response(200, json={'code': 0, 'data': {'total': 1, 'docs': [document]}})

    with Ragflow({'base_url': 'https://ragflow.test'}, {'api_key': 'test-key'}) as remote:
        remote.client.close()
        remote.client = httpx.Client(transport=httpx.MockTransport(respond))
        yield remote, state


def creation_evidence(db, run, file, document):
    file.remote_file_id, file.folder_id = 'uploaded', 'folder'
    upload = Operation(run_id=run.id, file_id=file.id, step='upload', status='SUCCEEDED',
                       sent_at=now(), confirmed_at=now(), result={'file_id': 'uploaded', 'folder_id': 'folder'})
    db.add(upload)
    db.flush()
    mapping = Operation(run_id=run.id, file_id=file.id, step='map', status='SUCCEEDED',
                        sent_at=now(), confirmed_at=now(), input_data={'remote_file_id': 'uploaded', 'folder_id': 'folder'},
                        result={'preflight_associations_empty': True, 'convert_receipt_confirmed': True,
                                'creation_receipts': [{'remote_file_id': 'uploaded', 'dataset_id': 'a',
                                                       'document_id': 'doc', 'upload_operation_id': upload.id}]})
    db.add(mapping)
    db.commit()
    return upload, mapping


def test_confirmed_new_document_initializes_missing_metadata_without_force(store, metadata_api):
    from app.metadata import update_operation
    _, factory = store
    remote, state = metadata_api
    with factory() as db:
        run, file, document, op = metadata_operation(db)
        creation_evidence(db, run, file, document)
        update_operation(db, op, remote)
        assert op.status == 'SUCCEEDED', op.error
        assert state['puts'] == [SQL_VALUES]
        assert op.result['metadata_mode'] == 'initial'
        assert not op.input_data.get('force_metadata_overwrite')
        assert not op.result.get('requires_metadata_overwrite')
        assert document.ready_to_parse


@pytest.mark.parametrize('empty', [{}, None])
def test_explicit_empty_existing_document_uses_initial_write(store, metadata_api, empty):
    from app.metadata import update_operation
    _, factory = store
    remote, state = metadata_api
    state['old'] = empty
    with factory() as db:
        _, _, document, op = metadata_operation(db)
        update_operation(db, op, remote)
        assert op.status == 'SUCCEEDED', op.error
        assert op.result['metadata_mode'] == 'initial'
        assert state['puts'] == [SQL_VALUES] and document.ready_to_parse


@pytest.mark.parametrize('broken', ['upload_skipped', 'upload_reconciled', 'different_document', 'different_file', 'different_run', 'no_confirmed_receipt'])
def test_incomplete_creation_evidence_never_authorizes_missing_old_values(store, metadata_api, broken):
    from app.metadata import update_operation
    _, factory = store
    remote, state = metadata_api
    with factory() as db:
        run, file, document, op = metadata_operation(db)
        upload, mapping = creation_evidence(db, run, file, document)
        if broken == 'upload_skipped':
            upload.result = {**upload.result, 'skipped': True}
        elif broken == 'upload_reconciled':
            upload.result = {**upload.result, 'reconciled': True}
        elif broken == 'different_run':
            upload.run_id = None
        elif broken == 'no_confirmed_receipt':
            mapping.result = {**mapping.result, 'convert_receipt_confirmed': False}
        else:
            receipt = {**mapping.result['creation_receipts'][0],
                       ('document_id' if broken == 'different_document' else 'remote_file_id'): 'other'}
            mapping.result = {**mapping.result, 'creation_receipts': [receipt]}
        db.commit()
        update_operation(db, op, remote)
        assert op.status == 'FAILED' and not state['puts']
        assert op.result.get('old_metadata_unconfirmed') is True
        assert not op.result.get('requires_metadata_overwrite')
        assert not document.ready_to_parse


def test_confirmed_new_document_with_business_metadata_uses_existing_merge(store, metadata_api):
    from app.metadata import update_operation
    _, factory = store
    remote, state = metadata_api
    state['old'] = {'keep': 'original', 'title': 'old'}
    with factory() as db:
        run, file, document, op = metadata_operation(db)
        creation_evidence(db, run, file, document)
        update_operation(db, op, remote)
        assert op.status == 'SUCCEEDED', op.error
        assert op.result['metadata_mode'] == 'merge'
        assert state['actual'] == {'keep': 'original', **SQL_VALUES}


@pytest.mark.parametrize('failure', ['timeout', 'readback_missing'])
def test_initial_write_uncertainty_is_failed_and_retains_write_reservation(store, metadata_api, failure):
    from app.metadata import update_operation
    _, factory = store
    remote, state = metadata_api
    state[failure] = True
    with factory() as db:
        run, file, document, op = metadata_operation(db)
        creation_evidence(db, run, file, document)
        update_operation(db, op, remote)
        assert op.status == 'FAILED', op.error
        assert op.sent_at is not None and op.result['write_uncertain'] is True
        assert op.result['metadata_mode'] == 'initial'
        assert not op.result.get('requires_metadata_overwrite') and not document.ready_to_parse
        update_operation(db, op, remote)
        assert state['puts'] == [SQL_VALUES]


def test_unconfirmed_existing_old_values_wait_for_automatic_read_retry(store, metadata_api):
    from app.metadata import update_operation
    _, factory = store
    remote, state = metadata_api
    with factory() as db:
        _, _, document, op = metadata_operation(db)
        update_operation(db, op, remote)
        assert op.status == 'FAILED' and not state['puts']
        assert op.sent_at is None and op.result['old_metadata_unconfirmed'] is True
        assert not op.result.get('requires_metadata_overwrite') and not document.ready_to_parse
        state['old'] = {}
        op.status = 'PENDING'
        db.commit()
        update_operation(db, op, remote)
        assert op.status == 'SUCCEEDED' and state['puts'] == [SQL_VALUES]
        assert not op.result.get('old_metadata_unconfirmed')


def test_unsafe_nonempty_metadata_requires_a_real_overwrite_decision(store, metadata_api):
    from app.metadata import update_operation
    _, factory = store
    remote, state = metadata_api
    state['old'] = {'nested': {'value': 'cannot round trip'}}
    with factory() as db:
        _, _, _, op = metadata_operation(db)
        update_operation(db, op, remote)
        assert op.status == 'FAILED' and op.error['code'] == 'UNSAFE_OLD_METADATA'
        assert op.result.get('requires_metadata_overwrite') is True
        assert not op.result.get('old_metadata_unconfirmed') and not state['puts']


def test_existing_document_read_failure_is_unconfirmed_old_values_not_a_conflict(store, metadata_api):
    from app.metadata import update_operation
    _, factory = store
    remote, state = metadata_api
    def timeout(*_):
        raise AppError('RAGFLOW_TIMEOUT', 'read timed out', 504)
    remote.get_document = timeout
    with factory() as db:
        _, _, _, op = metadata_operation(db)
        update_operation(db, op, remote)
        assert op.status == 'FAILED' and op.error['code'] == 'RAGFLOW_TIMEOUT'
        assert op.result.get('old_metadata_unconfirmed') is True
        assert not op.result.get('requires_metadata_overwrite') and not state['puts']


def test_metadata_stage_can_finish_actions_without_finalizing_the_run(store, metadata_api):
    from app.metadata import execute_metadata
    settings, factory = store
    remote, state = metadata_api
    state['old'] = {}
    with factory() as db:
        run, _, _, op = metadata_operation(db)
        execute_metadata(db, run, remote, settings, finalize=False)
        assert op.status == 'SUCCEEDED' and state['puts'] == [SQL_VALUES]
        assert run.status == 'RUNNING' and run.finished_at is None


def test_explicit_initial_write_rejection_does_not_become_an_uncertain_write(store, metadata_api):
    from app.metadata import update_operation
    _, factory = store
    remote, state = metadata_api
    state['old'], state['reject'] = {}, True
    with factory() as db:
        _, _, document, op = metadata_operation(db)
        update_operation(db, op, remote)
        assert op.status == 'FAILED' and op.error['http_status'] == 400
        assert op.error['request_rejected'] is True
        assert not op.result.get('write_uncertain') and not op.result.get('requires_metadata_overwrite')
        assert not document.ready_to_parse


def test_new_document_with_no_effective_values_does_not_claim_unverified_metadata_success(store, metadata_api):
    from app.metadata import update_operation
    _, factory = store
    remote, state = metadata_api
    with factory() as db:
        run, file, document, op = metadata_operation(db)
        creation_evidence(db, run, file, document)
        op.input_data = {**op.input_data, 'values': {'blank': ' ', 'nothing': None}}
        db.commit()
        update_operation(db, op, remote)
        assert op.status == 'FAILED' and not state['puts'] and not document.ready_to_parse
        assert op.error['code'] == 'INVALID_METADATA'


def test_preview_retry_keeps_original_document_and_frozen_values_when_filename_moves(store):
    from app.metadata import preview_metadata, revalidate_preview_operation
    from app.models import Document
    from sqlalchemy import select
    settings, factory = store
    remote = MetadataRemote()
    with factory() as db:
        run = preview_run(db, [{'name': 'one.txt', 'value': 0}],
                          {'locator': {'file_name': 'name'}, 'metadata': {'number': 'value'}})
        preview_metadata(db, run, remote, settings)
        op = db.scalars(select(Operation).where(Operation.run_id == run.id)).one()
        original = db.get(Document, op.document_ref_id)
        remote.docs['a'][0]['name'] = 'renamed.txt'
        remote.docs['a'].append({'document_id': 'two', 'dataset_id': 'a', 'name': 'one.txt'})
        remote.metadata['two'] = {'number': 99}
        op.input_data = {**op.input_data, 'source_values': {'name': 'one.txt', 'value': 99}}
        op.status = 'FAILED'
        db.commit()
        assert revalidate_preview_operation(db, run, op, remote) is True
        assert op.document_ref_id == original.id and op.document_id == 'one'
        assert op.input_data['values'] == {'number': 0}


def test_preview_retry_does_not_replace_a_missing_original_document_by_name(store):
    from app.metadata import preview_metadata, revalidate_preview_operation
    from sqlalchemy import select
    settings, factory = store
    remote = MetadataRemote()
    with factory() as db:
        run = preview_run(db, [{'name': 'one.txt', 'value': 0}],
                          {'locator': {'file_name': 'name'}, 'metadata': {'number': 'value'}})
        preview_metadata(db, run, remote, settings)
        op = db.scalars(select(Operation).where(Operation.run_id == run.id)).one()
        remote.docs['a'] = [{'document_id': 'two', 'dataset_id': 'a', 'name': 'one.txt'}]
        remote.metadata['two'] = {'number': 99}
        op.status = 'FAILED'
        db.commit()
        assert revalidate_preview_operation(db, run, op, remote) is False
        assert op.document_id == 'one' and op.error['code'] == 'TARGET_NOT_FOUND'


@pytest.mark.parametrize('status', [401, 429])
def test_rejected_readback_keeps_initial_write_uncertainty(store, metadata_api, status):
    from app.metadata import update_operation
    _, factory = store
    remote, state = metadata_api
    state['old'], state['readback_status'] = {}, status
    with factory() as db:
        _, _, document, op = metadata_operation(db)
        update_operation(db, op, remote)
        assert op.status == 'FAILED' and op.result.get('write_uncertain') is True
        assert op.sent_at is not None and state['puts'] == [SQL_VALUES]
        assert not document.ready_to_parse and not op.result.get('requires_metadata_overwrite')


def test_failed_preview_old_value_read_exposes_retry_signal_without_inventing_a_conflict(store):
    from app.metadata import preview_metadata
    from sqlalchemy import select
    settings, factory = store
    remote = MetadataRemote(metadata={}, verified=False)
    with factory() as db:
        run = preview_run(db, [{'id': 'one', 'value': 0}])
        preview_metadata(db, run, remote, settings)
        op = db.scalars(select(Operation).where(Operation.run_id == run.id)).one()
        assert op.status == 'FAILED' and op.document_id == 'one'
        assert op.result.get('old_metadata_unconfirmed') is True
        assert not op.result.get('requires_metadata_overwrite')


def test_invalid_frozen_new_values_fail_as_input_without_an_old_value_cover_decision(store, metadata_api):
    from app.metadata import update_operation
    _, factory = store
    remote, state = metadata_api
    state['old'] = {}
    with factory() as db:
        _, _, _, op = metadata_operation(db)
        op.input_data = {**op.input_data, 'values': {'nested': {'unsupported': True}}}
        db.commit()
        update_operation(db, op, remote)
        assert op.status == 'FAILED' and op.error['code'] == 'INVALID_METADATA'
        assert not op.result.get('requires_metadata_overwrite') and not state['puts']
