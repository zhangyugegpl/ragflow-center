from copy import deepcopy
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm.attributes import flag_modified

from app.core import as_utc
from app.models import Document, File, Operation, Run, Workflow
from test_api import PREFIX, client, connection, import_workflow, login
from test_metadata_overwrite import overwrite_api


VALUES = {'title': 'Frozen title', 'count': 0, 'active': False}
FORCE = {'force_metadata_overwrite': True, 'confirm_metadata_overwrite': True}


def metadata_failure(client, count=1, *, status='UNKNOWN', automatic=True, kind='WORKFLOW', distinct_documents=False):
    workflow_id = import_workflow(client)
    with client.app.state.session_factory() as db:
        workflow = db.get(Workflow, workflow_id)
        config = {**deepcopy(workflow.config), 'steps': ['upload', 'map', 'metadata', 'parse_ready']}
        if not automatic:
            config.pop('execution_mode', None)
        workflow.config = config
        started = datetime(2026, 10, 25, 8, tzinfo=timezone.utc)
        window = {'start_at': '2026-10-24T00:00:00+00:00', 'end_at': started.isoformat(), 'parameter': 'since'}
        run = Run(kind=kind, workflow_id=workflow.id, instance_id=workflow.instance_id,
                  status='NEEDS_REVIEW', started_at=started, finished_at=started,
                  config_snapshot=config, input_snapshot={'incremental_window': window, 'kept': {'nested': ['original']}},
                  result={'download_folder': {'id': 'saved', 'name': 'original-folder', 'path': 'downloads/original-folder'}})
        file = File(instance_id=workflow.instance_id, workflow_id=workflow.id, original_name='sample.txt',
                    upload_name='stable.txt', remote_file_id='remote-file', folder_id='folder_a')
        db.add_all([run, file])
        db.flush()
        document = Document(instance_id=workflow.instance_id, file_id=file.id,
                            dataset_id='kb_a', document_id='doc_a', ready_to_parse=False)
        db.add(document)
        db.flush()
        documents = [document] * count
        if distinct_documents:
            documents = [document, *[Document(instance_id=workflow.instance_id, file_id=file.id,
                                              dataset_id='kb_a', document_id=f'doc_a_{index}', ready_to_parse=False)
                                      for index in range(1, count)]]
            db.add_all(documents[1:])
            db.flush()
        ops = [Operation(run_id=run.id, file_id=file.id, document_ref_id=document.id,
                         dataset_id=document.dataset_id, document_id=document.document_id, step='metadata',
                         status=status, attempt=3, sent_at=started,
                         error={'code': 'METADATA_UNVERIFIED', 'message': 'old result must remain'},
                         input_data={'values': deepcopy(VALUES), 'source_values': {'title': 'Frozen title'},
                                     'metadata_source': 'workflow:' + workflow.id, 'source_version': started.isoformat()},
                         result={'write_uncertain': True, 'kept': {'nested': ['old']}}) for document in documents]
        untouched = Operation(run_id=run.id, file_id=file.id, step='map', status='SUCCEEDED')
        db.add_all([*ops, untouched])
        db.commit()
        return run.id, [op.id for op in ops], document.id, untouched.id


def test_confirmed_overwrite_creates_new_attempt_in_original_run_and_is_idempotent(client):
    login(client)
    run_id, identifiers, document_id, untouched_id = metadata_failure(client)
    with client.app.state.session_factory() as db:
        original = db.get(Operation, identifiers[0])
        old_input, old_result, old_error = deepcopy(original.input_data), deepcopy(original.result), deepcopy(original.error)
        old_sent = as_utc(original.sent_at)
        run = db.get(Run, run_id)
        old_inputs, old_run_result, old_start = deepcopy(run.input_snapshot), deepcopy(run.result), as_utc(run.started_at)
    body = {'operation_ids': identifiers, **FORCE}
    first = client.post(PREFIX + f'/runs/{run_id}/retry', json=body,
                        headers={'Idempotency-Key': 'force-one'})
    assert first.status_code == 202, first.text
    repeated = client.post(PREFIX + f'/runs/{run_id}/retry', json=body,
                           headers={'Idempotency-Key': 'force-one'})
    assert repeated.status_code == 202 and repeated.json() == first.json()
    assert first.json()['run_id'] == run_id
    with client.app.state.session_factory() as db:
        original = db.get(Operation, identifiers[0])
        replacement = db.get(Operation, original.result['superseded_by'])
        assert original.status == 'UNKNOWN' and original.error == old_error and as_utc(original.sent_at) == old_sent
        assert original.input_data == old_input and original.result == {**old_result, 'superseded_by': replacement.id}
        assert replacement.status == 'PENDING' and replacement.attempt == 4
        assert replacement.sent_at is None and replacement.error is None
        assert replacement.document_ref_id == document_id and replacement.run_id == run_id
        assert replacement.input_data == {**old_input, 'force_metadata_overwrite': True}
        assert replacement.result['force_authorized'] is True
        assert not replacement.result.get('write_uncertain')
        run = db.get(Run, run_id)
        assert run.status == 'QUEUED' and as_utc(run.started_at) == old_start and run.result == old_run_result
        assert run.input_snapshot['retry_operation_ids'] == [replacement.id]
        assert run.input_snapshot['force_metadata_operation_ids'] == [replacement.id]
        assert all(run.input_snapshot[key] == value for key, value in old_inputs.items())
        assert db.get(Operation, untouched_id).status == 'SUCCEEDED'
        assert db.scalar(select(func.count()).select_from(Run)) == 1
        assert db.scalar(select(func.count()).select_from(Operation).where(Operation.step == 'metadata')) == 2


@pytest.mark.parametrize('automatic', [True, False])
def test_eligible_metadata_exposes_force_action_in_both_execution_modes(client, automatic):
    login(client)
    run_id, identifiers, _, _ = metadata_failure(client, automatic=automatic)
    response = client.get(PREFIX + f'/runs/{run_id}/operations')
    row = next(item for item in response.json()['items'] if item['id'] == identifiers[0])
    assert 'force_metadata_overwrite' in row['allowed_actions']
    assert ('retry' if automatic else 'reconcile') in row['allowed_actions']


def test_overwrite_requires_explicit_confirmation_and_csrf(client):
    login(client)
    run_id, identifiers, _, _ = metadata_failure(client)
    body = {'operation_ids': identifiers, 'force_metadata_overwrite': True}
    response = client.post(PREFIX + f'/runs/{run_id}/retry', json=body,
                           headers={'Idempotency-Key': 'without-force-confirmation'})
    assert response.status_code == 422
    token = client.headers.pop('X-CSRF-Token')
    response = client.post(PREFIX + f'/runs/{run_id}/retry', json={**body, 'confirm_metadata_overwrite': True},
                           headers={'Idempotency-Key': 'without-force-csrf'})
    client.headers['X-CSRF-Token'] = token
    assert response.status_code == 403
    with client.app.state.session_factory() as db:
        assert db.get(Run, run_id).status == 'NEEDS_REVIEW'
        assert not db.get(Operation, identifiers[0]).result.get('superseded_by')


def test_force_all_matching_crosses_pages_and_explicit_id_limit_without_other_steps(client):
    login(client)
    run_id, identifiers, document_id, untouched_id = metadata_failure(client, 1005, distinct_documents=True)
    with client.app.state.session_factory() as db:
        target = db.get(Operation, identifiers[0])
        skipped = Operation(run_id=run_id, document_ref_id=document_id, dataset_id='kb_a', document_id='doc_a',
                            step='metadata', status='UNKNOWN', input_data=deepcopy(target.input_data),
                            result={'superseded_by': 'newer'})
        missing = Operation(run_id=run_id, step='metadata', status='UNKNOWN', input_data={'values': VALUES})
        db.add_all([skipped, missing])
        db.commit()
        skipped_id, missing_id = skipped.id, missing.id
    response = client.post(PREFIX + f'/runs/{run_id}/retry', json={
        'all_matching': True, 'filters': {'step': 'metadata', 'status': 'UNKNOWN'}, **FORCE},
        headers={'Idempotency-Key': 'force-all-pages'})
    assert response.status_code == 202, response.text
    with client.app.state.session_factory() as db:
        run = db.get(Run, run_id)
        chosen = set(run.input_snapshot['force_metadata_operation_ids'])
        assert len(chosen) == 1005 and chosen == set(run.input_snapshot['retry_operation_ids'])
        assert len({db.get(Operation, identifier).document_ref_id for identifier in chosen}) == 1005
        assert chosen == {db.get(Operation, identifier).result['superseded_by'] for identifier in identifiers}
        assert db.get(Operation, skipped_id).result['superseded_by'] == 'newer'
        assert not db.get(Operation, missing_id).result.get('superseded_by')
        assert db.get(Operation, untouched_id).status == 'SUCCEEDED'
        assert db.scalar(select(func.count()).select_from(Run)) == 1


@pytest.mark.parametrize('selected', ['owner', 'duplicate'])
def test_force_coalesces_duplicate_rows_into_one_authorized_attempt(client, selected):
    login(client)
    run_id, identifiers, _, _ = metadata_failure(client)
    with client.app.state.session_factory() as db:
        owner = db.get(Operation, identifiers[0])
        duplicate = Operation(run_id=run_id, file_id=owner.file_id, document_ref_id=owner.document_ref_id,
                              dataset_id=owner.dataset_id, document_id=owner.document_id, step='metadata',
                              status='FAILED', error={'code': 'OWNER_FAILED', 'message': 'kept'},
                              input_data=deepcopy(owner.input_data), result={'duplicate_of': owner.id})
        db.add(duplicate)
        db.commit()
        duplicate_id = duplicate.id
    response = client.post(PREFIX + f'/runs/{run_id}/retry', json={
        'operation_ids': [identifiers[0] if selected == 'owner' else duplicate_id], **FORCE},
        headers={'Idempotency-Key': 'force-coalesced'})
    assert response.status_code == 202, response.text
    with client.app.state.session_factory() as db:
        run = db.get(Run, run_id)
        assert len(run.input_snapshot['retry_operation_ids']) == 1
        new_id = run.input_snapshot['retry_operation_ids'][0]
        assert db.get(Operation, identifiers[0]).result['superseded_by'] == new_id
        duplicate = db.get(Operation, duplicate_id)
        assert duplicate.status == 'FAILED' and duplicate.error['code'] == 'OWNER_FAILED'
        assert duplicate.result == {'duplicate_of': identifiers[0], 'superseded_by': new_id}
        assert db.get(Operation, new_id).result == {'force_authorized': True}
        assert db.scalar(select(func.count()).select_from(Operation).where(Operation.step == 'metadata')) == 3


@pytest.mark.parametrize('all_matching', [False, True])
def test_force_coalesces_equal_document_values_without_duplicate_marker(client, all_matching):
    login(client)
    run_id, identifiers, document_id, _ = metadata_failure(client, 2)
    with client.app.state.session_factory() as db:
        second = db.get(Operation, identifiers[1])
        second.attempt = 7
        descendant = Operation(run_id=run_id, file_id=second.file_id, document_ref_id=document_id,
                               dataset_id=second.dataset_id, document_id=second.document_id, step='metadata',
                               status='FAILED', error={'code': 'OWNER_FAILED', 'message': 'retain'},
                               input_data=deepcopy(second.input_data), result={'duplicate_of': second.id})
        db.add(descendant)
        db.commit()
        descendant_id = descendant.id
        audit = {identifier: (db.get(Operation, identifier).status, deepcopy(db.get(Operation, identifier).input_data),
                              deepcopy(db.get(Operation, identifier).error), deepcopy(db.get(Operation, identifier).result),
                              as_utc(db.get(Operation, identifier).sent_at)) for identifier in identifiers}
    selection = {'all_matching': True, 'filters': {'step': 'metadata'}} if all_matching else {'operation_ids': identifiers}
    response = client.post(PREFIX + f'/runs/{run_id}/retry', json={**selection, **FORCE},
                           headers={'Idempotency-Key': 'same-document-same-values'})
    assert response.status_code == 202, response.text
    with client.app.state.session_factory() as db:
        run = db.get(Run, run_id)
        assert len(run.input_snapshot['force_metadata_operation_ids']) == 1
        replacement_id = run.input_snapshot['force_metadata_operation_ids'][0]
        assert run.input_snapshot['retry_operation_ids'] == [replacement_id]
        replacement = db.get(Operation, replacement_id)
        assert replacement.document_ref_id == document_id and replacement.attempt == 8
        assert replacement.input_data['values'] == VALUES and replacement.result == {'force_authorized': True}
        for identifier in identifiers:
            old = db.get(Operation, identifier)
            status, values, error, result, sent = audit[identifier]
            assert (old.status, old.input_data, old.error, as_utc(old.sent_at)) == (status, values, error, sent)
            assert old.result == {**result, 'superseded_by': replacement_id}
        descendant = db.get(Operation, descendant_id)
        assert descendant.result == {'duplicate_of': identifiers[1], 'superseded_by': replacement_id}
        assert descendant.status == 'FAILED' and descendant.error['code'] == 'OWNER_FAILED'
        assert db.scalar(select(func.count()).select_from(Operation).where(Operation.step == 'metadata')) == 4


@pytest.mark.parametrize('invalid_target', [
    'non_metadata', 'succeeded', 'superseded', 'no_document', 'wrong_instance', 'wrong_document',
    'wrong_dataset', 'empty_values', 'no_workflow', 'active_run', 'foreign_operation', 'missing_owner',
])
def test_force_rejects_invalid_scope_and_preserves_original_attempt(client, invalid_target):
    login(client)
    run_id, identifiers, document_id, _ = metadata_failure(client)
    other_instance = connection(client, 'Other') if invalid_target == 'wrong_instance' else None
    selected = identifiers[0]
    with client.app.state.session_factory() as db:
        op, run = db.get(Operation, selected), db.get(Run, run_id)
        if invalid_target == 'non_metadata':
            op.step = 'upload'
        elif invalid_target == 'succeeded':
            op.status = 'SUCCEEDED'
        elif invalid_target == 'superseded':
            op.result = {**op.result, 'superseded_by': 'newer'}
        elif invalid_target == 'no_document':
            op.document_ref_id = None
        elif invalid_target == 'wrong_instance':
            db.get(Document, document_id).instance_id = other_instance
        elif invalid_target == 'wrong_document':
            op.document_id = 'wrong-doc'
        elif invalid_target == 'wrong_dataset':
            op.dataset_id = 'wrong-kb'
        elif invalid_target == 'empty_values':
            op.input_data = {**op.input_data, 'values': {}}
        elif invalid_target == 'no_workflow':
            run.workflow_id = None
        elif invalid_target == 'active_run':
            run.status = 'RUNNING'
        elif invalid_target == 'foreign_operation':
            other_run = Run(kind='WORKFLOW', instance_id=run.instance_id, status='FAILED')
            db.add(other_run)
            db.flush()
            foreign = Operation(run_id=other_run.id, step='metadata', status='UNKNOWN')
            db.add(foreign)
            db.flush()
            selected = foreign.id
        else:
            op.result = {'duplicate_of': 'missing-owner'}
        db.commit()
        old_status, old_result = run.status, deepcopy(op.result)
    response = client.post(PREFIX + f'/runs/{run_id}/retry', json={'operation_ids': [selected], **FORCE},
                           headers={'Idempotency-Key': 'invalid-force-target'})
    assert response.status_code in {404, 409}, response.text
    with client.app.state.session_factory() as db:
        assert db.get(Run, run_id).status == old_status
        assert db.get(Operation, identifiers[0]).result == old_result


def test_force_can_execute_resolved_rejected_legacy_preview_without_rescanning(client):
    login(client)
    run_id, identifiers, _, _ = metadata_failure(client, automatic=False, kind='METADATA', status='FAILED')
    with client.app.state.session_factory() as db:
        run, op = db.get(Run, run_id), db.get(Operation, identifiers[0])
        run.status = 'FAILED'
        run.input_snapshot = {**run.input_snapshot, 'phase': 'preview', 'rows': [{'title': 'Frozen title'}]}
        op.sent_at = None
        op.input_data = {**op.input_data, 'preview': True}
        op.result = {'valid': False}
        db.commit()
    row = next(item for item in client.get(PREFIX + f'/runs/{run_id}/operations').json()['items'] if item['id'] == identifiers[0])
    assert row['allowed_actions'] == ['force_metadata_overwrite']
    response = client.post(PREFIX + f'/runs/{run_id}/retry', json={'operation_ids': identifiers, **FORCE},
                           headers={'Idempotency-Key': 'force-resolved-preview'})
    assert response.status_code == 202, response.text
    with client.app.state.session_factory() as db:
        run = db.get(Run, run_id)
        assert run.input_snapshot['phase'] == 'execute' and run.input_snapshot['rows'] == [{'title': 'Frozen title'}]
        op = db.get(Operation, run.input_snapshot['retry_operation_ids'][0])
        assert op.input_data['values'] == VALUES and op.input_data['preview'] is True


def test_normal_retry_keeps_existing_attempt_and_does_not_authorize_force(client):
    login(client)
    run_id, identifiers, _, _ = metadata_failure(client)
    response = client.post(PREFIX + f'/runs/{run_id}/retry', json={'operation_ids': identifiers},
                           headers={'Idempotency-Key': 'ordinary-retry'})
    assert response.status_code == 202, response.text
    with client.app.state.session_factory() as db:
        run, op = db.get(Run, run_id), db.get(Operation, identifiers[0])
        assert run.input_snapshot['retry_operation_ids'] == identifiers
        assert 'force_metadata_operation_ids' not in run.input_snapshot
        assert 'force_metadata_overwrite' not in op.input_data and not op.result.get('force_authorized')
        assert not op.result.get('superseded_by') and op.attempt == 3


@pytest.mark.parametrize('invalid_body', [
    {'operation_ids': ['x'] * 1001},
    {'operation_ids': ['x'], 'all_matching': True},
    {'operation_ids': ['x'], 'filters': {'step': 'metadata'}},
    {'operation_ids': ['x'], 'force_authorized': True},
    {'operation_ids': ['x'], 'force_metadata_overwrite': 'true'},
])
def test_force_keeps_request_validation_limits_and_server_only_authorization(client, invalid_body):
    login(client)
    run_id, identifiers, _, _ = metadata_failure(client)
    response = client.post(PREFIX + f'/runs/{run_id}/retry', json={**FORCE, **invalid_body},
                           headers={'Idempotency-Key': 'invalid-force-body'})
    assert response.status_code == 422, response.text
    with client.app.state.session_factory() as db:
        assert not db.get(Operation, identifiers[0]).result.get('superseded_by')


def test_force_empty_filter_does_not_authorize_other_operation_types(client):
    login(client)
    run_id, identifiers, _, _ = metadata_failure(client)
    response = client.post(PREFIX + f'/runs/{run_id}/retry', json={
        'all_matching': True, 'filters': {'step': 'upload'}, **FORCE},
        headers={'Idempotency-Key': 'no-force-targets'})
    assert response.status_code == 409 and response.json()['error']['code'] == 'NOTHING_TO_RETRY'
    with client.app.state.session_factory() as db:
        assert db.get(Run, run_id).status == 'NEEDS_REVIEW'
        assert not db.get(Operation, identifiers[0]).result.get('superseded_by')


def test_force_rejects_another_active_run_in_the_same_workflow(client):
    login(client)
    run_id, identifiers, _, _ = metadata_failure(client)
    with client.app.state.session_factory() as db:
        original = db.get(Run, run_id)
        original.status = 'FAILED'
        db.flush()
        db.add(Run(workflow_id=original.workflow_id, instance_id=original.instance_id,
                   kind='WORKFLOW', status='QUEUED'))
        db.commit()
    response = client.post(PREFIX + f'/runs/{run_id}/retry', json={'operation_ids': identifiers, **FORCE},
                           headers={'Idempotency-Key': 'force-busy-workflow'})
    assert response.status_code == 409 and response.json()['error']['code'] == 'WORKFLOW_BUSY'
    with client.app.state.session_factory() as db:
        assert db.get(Run, run_id).status == 'FAILED'
        assert not db.get(Operation, identifiers[0]).result.get('superseded_by')


@pytest.mark.parametrize('original_status', ['UNKNOWN', 'FAILED'])
def test_api_force_all_matching_continues_original_workflow_without_replaying_upstream(client, overwrite_api, monkeypatch, original_status):
    from app.executor import process_run
    from app.local_storage import ensure_download_folder
    login(client)
    run_id, identifiers, document_id, mapping_id = metadata_failure(client, status=original_status)
    remote, state = overwrite_api
    state['metadata'] = {'unmapped': 'Remote may retain or replace unmapped fields'}
    settings = client.app.state.settings
    with client.app.state.session_factory() as db:
        run, document = db.get(Run, run_id), db.get(Document, document_id)
        file = db.get(File, document.file_id)
        document.dataset_id, document.document_id = 'a', 'doc'
        old = db.get(Operation, identifiers[0])
        old.dataset_id, old.document_id = 'a', 'doc'
        file.metadata_values = {'title': 'Later file values', 'count': 999, 'active': True}
        run.config_snapshot = {**run.config_snapshot, 'steps': ['download', 'upload', 'map', 'metadata', 'parse_ready'],
                               'dataset_ids': ['a'], 'source': {'type': 'sql'}}
        run.folder_id = 'folder_a'
        run.result = {'source_scan_complete': True}
        ensure_download_folder(db, run, settings)
        db.add_all([Operation(run_id=run_id, file_id=file.id, step=step, status='SUCCEEDED')
                    for step in ['download', 'upload']])
        db.commit()
        old_error, old_result, old_input = deepcopy(old.error), deepcopy(old.result), deepcopy(old.input_data)
        old_sent = as_utc(old.sent_at)
        frozen_result, window, started = deepcopy(run.result), deepcopy(run.input_snapshot['incremental_window']), as_utc(run.started_at)

    def upstream_forbidden(*_, **__):
        pytest.fail('Metadata-only overwrite must not rescan, download, upload or convert')

    monkeypatch.setattr('app.executor.client_for', lambda *_: remote)
    monkeypatch.setattr('app.integrations.sources.iter_source_rows', upstream_forbidden)
    monkeypatch.setattr('app.executor.download_file', upstream_forbidden)
    monkeypatch.setattr(remote, 'upload', upstream_forbidden)
    monkeypatch.setattr(remote, 'convert', upstream_forbidden)
    response = client.post(PREFIX + f'/runs/{run_id}/retry', json={
        'all_matching': True, 'filters': {'step': 'metadata', 'status': original_status}, **FORCE},
        headers={'Idempotency-Key': 'force-original-workflow'})
    assert response.status_code == 202, response.text
    with client.app.state.session_factory() as db:
        run = db.get(Run, run_id)
        replacement_id = run.input_snapshot['force_metadata_operation_ids'][0]

        process_run(db, run, settings)

        assert run.status == 'SUCCEEDED', run.error
        replacement, old = db.get(Operation, replacement_id), db.get(Operation, identifiers[0])
        assert replacement.status == 'SUCCEEDED' and replacement.attempt == 4
        assert state['puts'] == [VALUES]
        assert {key: state['metadata'][key] for key in VALUES} == VALUES
        assert replacement.input_data['values'] == VALUES
        assert old.status == original_status and old.error == old_error and old.input_data == old_input
        assert as_utc(old.sent_at) == old_sent and old.result == {**old_result, 'superseded_by': replacement_id}
        assert {key: run.result[key] for key in frozen_result} == frozen_result
        assert run.input_snapshot['incremental_window'] == window
        assert as_utc(run.started_at) == started and run.folder_id == 'folder_a'
        document = db.get(Document, document_id)
        ready = db.scalar(select(Operation).where(Operation.run_id == run_id, Operation.step == 'parse_ready',
                                                 Operation.document_ref_id == document_id))
        assert document.ready_to_parse is True and ready.status == 'SUCCEEDED'
        assert as_utc(replacement.confirmed_at) <= as_utc(ready.confirmed_at)
        assert db.get(Operation, mapping_id).status == 'SUCCEEDED'
        assert db.scalar(select(func.count()).select_from(Run).where(Run.kind != 'PARSE_ROUND')) == 1
        parsing = db.scalars(select(Run).where(Run.kind == 'PARSE_ROUND')).one()
        assert parsing.config_snapshot['dataset_ids'] == ['a'] and parsing.status == 'QUEUED'
    detail = client.get(PREFIX + f'/runs/{run_id}').json()
    assert detail['status'] == 'SUCCEEDED'
    assert detail['operation_counts']['UNKNOWN'] == detail['operation_counts']['FAILED'] == 0
    current = client.get(PREFIX + f'/runs/{run_id}/operations', params={'step': 'metadata'}).json()
    assert current['total'] == 1 and current['items'][0]['id'] == replacement_id
    assert current['items'][0]['status'] == 'SUCCEEDED'
    for status in ['UNKNOWN', 'FAILED']:
        filtered = client.get(PREFIX + f'/runs/{run_id}/operations', params={
            'step': 'metadata', 'status': status, 'page': 2, 'page_size': 1}).json()
        assert filtered['total'] == 0 and filtered['items'] == [] and filtered['has_more'] is False
    history = client.get(PREFIX + f'/runs/{run_id}/operations', params={
        'step': 'metadata', 'status': original_status, 'include_history': True}).json()
    assert history['total'] == 1 and history['items'][0]['id'] == identifiers[0]
    assert history['items'][0]['error'] == old_error
    assert history['items'][0]['result']['superseded_by'] == replacement_id


@pytest.mark.parametrize('all_matching', [False, True])
def test_force_does_not_override_conflicting_source_rows(client, all_matching):
    login(client)
    run_id, identifiers, _, _ = metadata_failure(client, 2)
    with client.app.state.session_factory() as db:
        for identifier, title in zip(identifiers, ['first', 'second']):
            op = db.get(Operation, identifier)
            op.error = {'code': 'DUPLICATE_TARGET_CONFLICT', 'message': 'Frozen source rows disagree'}
            op.input_data = {**op.input_data, 'values': {'title': title}}
        db.commit()
    rows = client.get(PREFIX + f'/runs/{run_id}/operations').json()['items']
    assert all('force_metadata_overwrite' not in row['allowed_actions'] for row in rows if row['id'] in identifiers)
    selection = {'all_matching': True, 'filters': {'step': 'metadata'}} if all_matching else {'operation_ids': identifiers}
    response = client.post(PREFIX + f'/runs/{run_id}/retry', json={**selection, **FORCE},
                           headers={'Idempotency-Key': 'conflicting-source'})
    assert response.status_code == 409, response.text
    with client.app.state.session_factory() as db:
        assert db.get(Run, run_id).status == 'NEEDS_REVIEW'
        assert all(not db.get(Operation, identifier).result.get('superseded_by') for identifier in identifiers)


@pytest.mark.parametrize('all_matching', [False, True])
def test_force_rejects_selected_different_values_for_one_document_before_creating_attempts(client, all_matching):
    login(client)
    run_id, identifiers, _, _ = metadata_failure(client, 2)
    with client.app.state.session_factory() as db:
        second = db.get(Operation, identifiers[1])
        second.input_data = {**second.input_data, 'values': {**VALUES, 'count': False}}
        # JSON change detection treats False == 0; persist this deliberate type conflict.
        flag_modified(second, 'input_data')
        db.commit()
        db.refresh(second)
        assert second.input_data['values']['count'] is False
    selection = {'all_matching': True, 'filters': {'step': 'metadata'}} if all_matching else {'operation_ids': identifiers}
    response = client.post(PREFIX + f'/runs/{run_id}/retry', json={**selection, **FORCE},
                           headers={'Idempotency-Key': 'different-frozen-values'})
    assert response.status_code == 409, response.text
    with client.app.state.session_factory() as db:
        assert db.get(Run, run_id).status == 'NEEDS_REVIEW'
        assert all(not db.get(Operation, identifier).result.get('superseded_by') for identifier in identifiers)
        assert db.scalar(select(func.count()).select_from(Operation).where(Operation.step == 'metadata')) == 2
