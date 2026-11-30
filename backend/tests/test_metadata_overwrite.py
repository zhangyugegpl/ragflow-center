from copy import deepcopy
from datetime import timedelta
import json

import httpx
import pytest
from sqlalchemy import select

from app.core import AppError, as_utc
from app.integrations.ragflow import Ragflow
from app.models import Document, File, Operation, Run, now
from test_worker import store


SQL_VALUES = {'title': 'Frozen SQL title', 'count': 0, 'active': False}


@pytest.fixture
def overwrite_api():
    state = {'metadata': {}, 'metadata_missing': False, 'run': '0', 'puts': [], 'gets': [], 'retain_extra_fields': True,
             'readback_empty': False, 'timeout_after_apply': False}

    def respond(request):
        if request.url.path == '/api/v1/datasets/a/documents':
            assert request.method == 'GET' and request.url.params['id'] == 'doc'
            state['gets'].append(deepcopy(state['metadata']))
            metadata = {} if state['puts'] and state['readback_empty'] else deepcopy(state['metadata'])
            document = {'id': 'doc', 'name': 'sample.txt', 'size': 4, 'run': state['run']}
            if not state['metadata_missing']:
                document['meta_fields'] = metadata
            return httpx.Response(200, json={'code': 0, 'data': {'total': 1, 'docs': [document]}})
        if request.url.path == '/api/v1/datasets/a/documents/doc':
            assert request.method == 'PUT'
            payload = json.loads(request.content)
            assert set(payload) == {'meta_fields'}
            state['puts'].append(deepcopy(payload['meta_fields']))
            state['metadata'] = {**(state['metadata'] if state['retain_extra_fields'] else {}), **deepcopy(payload['meta_fields'])}
            if state['timeout_after_apply']:
                raise httpx.ReadTimeout('Response lost after replacement', request=request)
            return httpx.Response(200, json={'code': 0, 'data': {}})
        pytest.fail(f'Unexpected remote request: {request.method} {request.url.path}')

    with Ragflow({'base_url': 'https://ragflow.test'}, {'api_key': 'test-key'}) as remote:
        remote.client.close()
        remote.client = httpx.Client(transport=httpx.MockTransport(respond))
        yield remote, state


def metadata_operation(db, authorized=False):
    run = Run(kind='WORKFLOW', instance_id='rf', status='RUNNING',
              config_snapshot={'execution_mode': 'automatic', 'steps': ['metadata', 'parse_ready']})
    file = File(instance_id='rf', original_name='sample.txt', upload_name='sample.txt',
                metadata_values={'title': 'Later SQL values', 'count': 999, 'active': True})
    db.add_all([run, file])
    db.flush()
    document = Document(instance_id='rf', file_id=file.id, dataset_id='a', document_id='doc',
                        parse_status='UNSTART', ready_to_parse=True)
    db.add(document)
    db.flush()
    op = Operation(run_id=run.id, file_id=file.id, document_ref_id=document.id,
                   dataset_id='a', document_id='doc', step='metadata',
                   input_data={'values': deepcopy(SQL_VALUES), 'source_values': deepcopy(SQL_VALUES),
                               'source_version': '2026-10-26T00:00:00+00:00', 'metadata_source': 'sql:source:frozen'},
                   result={})
    if authorized:
        op.input_data = {**op.input_data, 'force_metadata_overwrite': True}
        op.result = {'force_authorized': True}
    db.add(op)
    db.commit()
    return run, file, document, op


def test_unverified_old_metadata_waits_for_automatic_read_before_overwrite_decision(store, overwrite_api):
    from app.automation import recover_writes
    from app.executor import finish_run
    from app.metadata import update_operation
    _, factory = store
    remote, state = overwrite_api
    state['metadata_missing'] = True
    with factory() as db:
        run, _, document, op = metadata_operation(db)

        update_operation(db, op, remote)

        assert op.status == 'FAILED', op.error
        assert op.sent_at is None and state['puts'] == []
        assert op.result['old_metadata_unconfirmed'] is True
        assert not op.result.get('requires_metadata_overwrite')
        assert op.result['metadata_read_verified'] is False
        assert document.ready_to_parse is False
        reads = len(state['gets'])
        recover_writes(db, run, remote, [op])
        assert op.status == 'FAILED' and len(state['gets']) == reads
        finish_run(db, run)
        assert run.status == 'NEEDS_REVIEW'

@pytest.mark.parametrize('retain_extra_fields', [True, False])
def test_explicit_overwrite_confirms_mapped_fields_with_remote_merge_or_replace(overwrite_api, retain_extra_fields):
    remote, state = overwrite_api
    state['metadata'] = {'title': 'Old title', 'unmapped': {'nested': 'removed'}}
    state['run'] = '3'
    state['retain_extra_fields'] = retain_extra_fields

    result = remote.overwrite_metadata('a', 'doc', {**SQL_VALUES, 'blank': '  ', 'null': None})

    assert state['puts'] == [SQL_VALUES]
    assert all(type(state['metadata'][key]) is type(value) and state['metadata'][key] == value for key, value in SQL_VALUES.items())
    assert ('unmapped' in state['metadata']) is retain_extra_fields
    assert result['meta_fields'] == SQL_VALUES and result['verified'] is True


@pytest.mark.parametrize('readback', [
    {'title': 'Frozen SQL title', 'count': False, 'active': False},
    {'title': 'Frozen SQL title', 'count': 0},
])
def test_force_rejects_missing_or_type_changed_mapped_readback(overwrite_api, readback):
    remote, state = overwrite_api
    remote.read_metadata = lambda *_: (deepcopy(readback), True)
    with pytest.raises(AppError) as caught:
        remote.overwrite_metadata('a', 'doc', SQL_VALUES)
    assert caught.value.code == 'METADATA_READBACK_MISMATCH'
    assert state['puts'] == [SQL_VALUES]


def test_authorized_force_uses_frozen_values_and_preserves_superseded_audit(store, overwrite_api):
    from app.metadata import update_operation
    _, factory = store
    remote, state = overwrite_api
    state['metadata'] = {'title': 'Old title', 'unmapped': 'Must be replaced'}
    state['run'] = '3'
    with factory() as db:
        run, file, document, op = metadata_operation(db, authorized=True)
        prior_run = Run(kind='WORKFLOW', instance_id='rf', status='FAILED')
        db.add(prior_run)
        db.flush()
        sent = now() - timedelta(hours=1)
        error = {'code': 'EARLIER_UNCERTAIN_WRITE', 'message': 'Keep the original error'}
        prior = Operation(run_id=prior_run.id, file_id=file.id, document_ref_id=document.id,
                          dataset_id='a', document_id='doc', step='metadata', status='UNKNOWN', sent_at=sent,
                          error=deepcopy(error), result={'write_uncertain': True, 'audit_note': 'retained'},
                          input_data={'merged_metadata': {'old': 'unconfirmed'}})
        db.add(prior)
        db.commit()

        update_operation(db, op, remote)

        assert op.status == 'SUCCEEDED', op.error
        assert state['puts'] == [SQL_VALUES]
        assert state['metadata'] == {**SQL_VALUES, 'unmapped': 'Must be replaced'}
        assert op.input_data['values'] == SQL_VALUES and op.input_data['merged_metadata'] == SQL_VALUES
        assert op.result['mode'] == 'force_metadata_overwrite'
        assert op.result['force_readback_verified'] is True
        assert not op.result.get('requires_metadata_overwrite')
        assert op.sent_at is not None and op.confirmed_at is not None
        db.refresh(document)
        assert document.ready_to_parse is True
        db.refresh(prior)
        assert prior.status == 'UNKNOWN' and prior.error == error and as_utc(prior.sent_at) == as_utc(sent)
        assert prior.result['audit_note'] == 'retained' and prior.result['superseded_by'] == op.id


@pytest.mark.parametrize(('input_flag', 'authorization'), [(True, False), (False, True), ('true', True)])
def test_force_requires_both_strict_flags_from_server(store, overwrite_api, input_flag, authorization):
    from app.metadata import update_operation
    _, factory = store
    remote, state = overwrite_api
    state['metadata_missing'] = True
    with factory() as db:
        _, _, _, op = metadata_operation(db)
        op.input_data = {**op.input_data, 'force_metadata_overwrite': input_flag}
        op.result = {'force_authorized': authorization}
        db.commit()

        update_operation(db, op, remote)

        assert state['puts'] == [] and op.sent_at is None
        assert op.status == 'FAILED' and op.result['old_metadata_unconfirmed'] is True
        assert not op.result.get('requires_metadata_overwrite')


def test_force_response_loss_recovers_by_readback_without_second_put(store, overwrite_api):
    from app.automation import recover_writes
    from app.metadata import update_operation
    _, factory = store
    remote, state = overwrite_api
    state['timeout_after_apply'] = True
    with factory() as db:
        run, _, document, op = metadata_operation(db, authorized=True)

        update_operation(db, op, remote)

        assert op.status == 'UNKNOWN' and op.sent_at is not None
        assert state['puts'] == [SQL_VALUES]
        assert not op.result.get('requires_metadata_overwrite')
        assert document.ready_to_parse is False
        recover_writes(db, run, remote, [op])
        assert op.status == 'SUCCEEDED', op.error
        assert op.result['mode'] == 'force_metadata_overwrite'
        assert op.result['force_readback_verified'] is True
        update_operation(db, op, remote)
        assert state['puts'] == [SQL_VALUES]
        db.refresh(document)
        assert document.ready_to_parse is True


def test_force_with_unverified_readback_fails_without_replay_or_a_new_cover_decision(store, overwrite_api):
    from app.automation import recover_writes
    from app.executor import finish_run
    from app.metadata import update_operation
    _, factory = store
    remote, state = overwrite_api
    state['readback_empty'] = True
    with factory() as db:
        run, _, document, op = metadata_operation(db, authorized=True)

        update_operation(db, op, remote)

        assert op.status == 'UNKNOWN' and op.sent_at is not None
        assert not op.result.get('requires_metadata_overwrite')
        recover_writes(db, run, remote, [op])
        assert op.status == 'FAILED' and op.result['write_uncertain'] is True
        assert not op.result.get('requires_metadata_overwrite')
        assert op.result['automatic_readback_attempts'] == 3
        assert op.result['write_uncertain'] is True
        assert document.ready_to_parse is False
        reads = len(state['gets'])
        recover_writes(db, run, remote, [op])
        update_operation(db, op, remote)
        assert len(state['gets']) == reads and state['puts'] == [SQL_VALUES]
        finish_run(db, run)
        assert run.status == 'FAILED'

        # Explicit retry can confirm the old write once the remote index becomes visible.
        from app.automation import prepare_retry
        state['readback_empty'] = False
        run.input_snapshot = {'retry_operation_ids': [op.id]}
        db.info.pop('recovered_write_ids', None)  # The explicit request starts a new worker execution.
        prepare_retry(db, run, remote)
        finish_run(db, run)
        assert op.status == 'SUCCEEDED' and run.status == 'SUCCEEDED'
        assert not op.result.get('requires_metadata_overwrite')
        assert state['puts'] == [SQL_VALUES] and document.ready_to_parse is True


@pytest.mark.parametrize('authorized', [False, True])
def test_only_authorized_force_can_apply_older_frozen_source_version(store, overwrite_api, authorized):
    from app.metadata import update_operation
    _, factory = store
    remote, state = overwrite_api
    state['metadata'] = {'keep': 'A newer previous value'}
    with factory() as db:
        _, _, document, op = metadata_operation(db, authorized=authorized)
        document.metadata_source = op.input_data['metadata_source']
        document.metadata_version = '2026-10-27T00:00:00+00:00'
        db.commit()

        update_operation(db, op, remote)

        if authorized:
            assert op.status == 'SUCCEEDED', op.error
            assert state['puts'] == [SQL_VALUES]
            assert document.ready_to_parse is True
        else:
            assert op.status == 'FAILED' and op.error['code'] == 'STALE_SOURCE_VERSION'
            assert state['puts'] == [] and op.sent_at is None


def test_prepare_retry_keeps_new_authorized_attempt_and_original_audit(store, overwrite_api):
    from app.automation import prepare_retry
    _, factory = store
    remote, state = overwrite_api
    with factory() as db:
        run, file, document, old = metadata_operation(db)
        old.status = 'UNKNOWN'
        old.error = {'code': 'METADATA_UNVERIFIED', 'message': 'Requires explicit overwrite'}
        old.result = {'requires_metadata_overwrite': True, 'metadata_read_verified': False}
        fresh = Operation(run_id=run.id, file_id=file.id, document_ref_id=document.id,
                          dataset_id='a', document_id='doc', step='metadata', attempt=old.attempt + 1,
                          input_data={**deepcopy(old.input_data), 'force_metadata_overwrite': True},
                          result={'force_authorized': True})
        db.add(fresh)
        db.flush()
        run.input_snapshot = {'retry_operation_ids': [fresh.id], 'force_metadata_operation_ids': [fresh.id]}
        db.commit()

        prepare_retry(db, run, remote)
        prepare_retry(db, run, remote)

        assert fresh.status == 'PENDING' and fresh.attempt == 2
        assert fresh.input_data['force_metadata_overwrite'] is True and fresh.result['force_authorized'] is True
        assert old.status == 'UNKNOWN' and old.error['code'] == 'METADATA_UNVERIFIED'
        assert len(list(db.scalars(select(Operation).where(Operation.run_id == run.id)))) == 2
        assert state['puts'] == []


@pytest.mark.parametrize('status', ['PENDING', 'RUNNING', 'UNKNOWN', 'FAILED'])
def test_authorized_overwrite_of_rejected_preview_blocks_old_parse_readiness(store, status):
    from app.executor import metadata_blocks_readiness
    _, factory = store
    with factory() as db:
        _, _, document, op = metadata_operation(db, authorized=True)
        op.input_data = {**op.input_data, 'preview': True}
        op.status = status
        db.commit()
        assert document.ready_to_parse is True
        assert metadata_blocks_readiness(db, document) is True


def test_force_clears_earlier_write_sent_after_confirmation_but_keeps_newer_pending_intent(store, overwrite_api):
    from app.metadata import update_operation
    _, factory = store
    remote, state = overwrite_api
    with factory() as db:
        run, _, document, op = metadata_operation(db, authorized=True)
        op.created_at = now() - timedelta(hours=2)
        earlier = Operation(run_id=run.id, document_ref_id=document.id, step='metadata', status='UNKNOWN',
                            created_at=now() - timedelta(hours=3), sent_at=now() - timedelta(seconds=1),
                            error={'code': 'EARLIER_UNCERTAIN_WRITE'}, result={'write_uncertain': True})
        newer = Operation(run_id=run.id, document_ref_id=document.id, step='metadata', status='PENDING',
                          created_at=now() - timedelta(hours=1), input_data={'values': {'title': 'Newer intent'}})
        db.add_all([earlier, newer]); db.commit()
        update_operation(db, op, remote)
        assert op.status == 'SUCCEEDED', op.error
        assert earlier.status == 'UNKNOWN' and earlier.error['code'] == 'EARLIER_UNCERTAIN_WRITE'
        assert earlier.result['superseded_by'] == op.id
        assert newer.status == 'PENDING' and not newer.result.get('superseded_by')
