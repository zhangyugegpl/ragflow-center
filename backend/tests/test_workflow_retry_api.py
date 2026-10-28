from copy import deepcopy
import json

import pytest
from sqlalchemy import func, select

from app.models import File, Operation, Run, Workflow
from test_api import PREFIX, client, connection, import_workflow, login


def failed_run(client, count=2, *, automatic=True):
    workflow_id = import_workflow(client)
    with client.app.state.session_factory() as db:
        workflow = db.get(Workflow, workflow_id)
        config = deepcopy(workflow.config)
        if automatic:
            config['execution_mode'] = 'automatic'
        else:
            config.pop('execution_mode', None)
        workflow.config = config
        run = Run(kind='WORKFLOW', workflow_id=workflow_id, instance_id=workflow.instance_id,
                  status='PARTIAL_FAILED', config_snapshot=config)
        db.add(run); db.flush()
        ops = [Operation(run_id=run.id, step='upload', status='FAILED') for _ in range(count)]
        completed = Operation(run_id=run.id, step='map', status='SUCCEEDED')
        old = Operation(run_id=run.id, step='upload', status='FAILED', result={'superseded_by': 'newer'})
        db.add_all([*ops, completed, old]); db.commit()
        return run.id, [op.id for op in ops], completed.id, old.id


def test_new_workflows_are_automatic_without_upgrading_edited_historical_workflows(client):
    login(client)
    workflow_id = import_workflow(client)
    assert client.get(PREFIX + '/workflows/' + workflow_id).json()['execution_mode'] == 'automatic'
    with client.app.state.session_factory() as db:
        workflow = db.get(Workflow, workflow_id)
        workflow.config = {key: value for key, value in workflow.config.items() if key != 'execution_mode'}
        db.commit()
    response = client.patch(PREFIX + '/workflows/' + workflow_id, json={'name': 'edited legacy'})
    assert response.status_code == 200
    assert response.json().get('execution_mode', 'manual') == 'manual'


def test_retry_queues_original_record_and_idempotency_does_not_create_another_run(client):
    login(client)
    run_id, ids, completed, old = failed_run(client)
    request = {'operation_ids': [ids[0]]}
    response = client.post(PREFIX + f'/runs/{run_id}/retry', json=request,
                           headers={'Idempotency-Key': 'same-record'})
    assert response.status_code == 202, response.text
    assert response.json()['run_id'] == run_id
    repeated = client.post(PREFIX + f'/runs/{run_id}/retry', json=request,
                           headers={'Idempotency-Key': 'same-record'})
    assert repeated.status_code == 202 and repeated.json() == response.json()
    with client.app.state.session_factory() as db:
        run = db.get(Run, run_id)
        assert run.status == 'QUEUED'
        assert run.notification_cycle == 2
        assert run.input_snapshot['retry_operation_ids'] == [ids[0]]
        assert db.scalar(select(func.count()).select_from(Run)) == 1
        assert db.get(Operation, completed).status == 'SUCCEEDED'
        assert db.get(Operation, old).result['superseded_by'] == 'newer'


def test_explicit_resume_advances_notification_cycle_only_once(client):
    login(client)
    run_id, ids, _, _ = failed_run(client, automatic=False)
    body = {'operation_ids': [ids[0]]}
    first = client.post(PREFIX + f'/runs/{run_id}/resume', json=body,
                        headers={'Idempotency-Key': 'resume-notification-cycle'})
    assert first.status_code == 202, first.text
    repeated = client.post(PREFIX + f'/runs/{run_id}/resume', json=body,
                           headers={'Idempotency-Key': 'resume-notification-cycle'})
    assert repeated.status_code == 202
    with client.app.state.session_factory() as db:
        assert db.get(Run, run_id).notification_cycle == 2


def test_retry_all_filtered_items_crosses_1000_and_skips_success_and_old_attempts(client):
    login(client)
    run_id, ids, _, _ = failed_run(client, 1005)
    response = client.post(PREFIX + f'/runs/{run_id}/retry',
                           json={'all_matching': True, 'filters': {'step': 'upload'}},
                           headers={'Idempotency-Key': 'all-pages'})
    assert response.status_code == 202, response.text
    with client.app.state.session_factory() as db:
        assert set(db.get(Run, run_id).input_snapshot['retry_operation_ids']) == set(ids)
        assert db.scalar(select(func.count()).select_from(Run)) == 1


def test_operation_counts_and_filtered_pages_exclude_superseded_audit_by_default(client):
    login(client)
    run_id, failed_ids, _, old_failed_id = failed_run(client, 3)
    with client.app.state.session_factory() as db:
        unknown = [Operation(run_id=run_id, step='upload', status='UNKNOWN', result=result)
                   for result in [{}, {'superseded_by': None}]]
        old_unknown = [Operation(run_id=run_id, step='upload', status='UNKNOWN',
                                 result={'superseded_by': 'replacement'}) for _ in range(3)]
        request = Operation(run_id=run_id, step='_request', status='UNKNOWN')
        db.add_all([*unknown, *old_unknown, request])
        db.commit()
        unknown_ids = {op.id for op in unknown}
        historical_unknown_ids = {op.id for op in old_unknown}
    counts = client.get(PREFIX + f'/runs/{run_id}').json()['operation_counts']
    assert counts == {'PENDING': 0, 'RUNNING': 0, 'SUCCEEDED': 1, 'FAILED': 3, 'UNKNOWN': 2}
    for status, expected in [('FAILED', set(failed_ids)), ('UNKNOWN', unknown_ids)]:
        found = []
        for page in [1, 2, 3]:
            response = client.get(PREFIX + f'/runs/{run_id}/operations', params={
                'step': 'upload', 'status': status, 'page': page, 'page_size': 2}).json()
            assert response['total'] == len(expected)
            assert response['has_more'] is (page * 2 < len(expected))
            found.extend(op['id'] for op in response['items'])
        assert set(found) == expected and len(found) == len(expected)
    history = client.get(PREFIX + f'/runs/{run_id}/operations', params={
        'step': 'upload', 'status': 'FAILED', 'include_history': True}).json()
    assert history['total'] == 4 and {op['id'] for op in history['items']} == {*failed_ids, old_failed_id}
    history_unknown = client.get(PREFIX + f'/runs/{run_id}/operations', params={
        'status': 'UNKNOWN', 'include_history': True}).json()
    assert history_unknown['total'] == 5
    assert {op['id'] for op in history_unknown['items']} == unknown_ids | historical_unknown_ids


@pytest.mark.parametrize('selector', ['success', 'superseded', 'foreign'])
def test_retry_rejects_invalid_selection_without_mutating_run(client, selector):
    login(client)
    run_id, ids, completed, old = failed_run(client)
    identifier = {'success': completed, 'superseded': old, 'foreign': 'outside-run'}[selector]
    response = client.post(PREFIX + f'/runs/{run_id}/retry', json={'operation_ids': [identifier]},
                           headers={'Idempotency-Key': 'invalid-selection'})
    assert response.status_code in {404, 409}, response.text
    with client.app.state.session_factory() as db:
        assert db.get(Run, run_id).status == 'PARTIAL_FAILED'


def test_retry_rejects_active_runs_and_ambiguous_selection(client):
    login(client)
    run_id, ids, _, _ = failed_run(client)
    with client.app.state.session_factory() as db:
        db.get(Run, run_id).status = 'RUNNING'
        db.commit()
    response = client.post(PREFIX + f'/runs/{run_id}/retry', json={'operation_ids': ids},
                           headers={'Idempotency-Key': 'active-run'})
    assert response.status_code == 409, response.text
    invalid = client.post(PREFIX + f'/runs/{run_id}/retry',
                          json={'operation_ids': ids, 'all_matching': True},
                          headers={'Idempotency-Key': 'ambiguous'})
    assert invalid.status_code == 422


def test_automatic_operation_exposes_retry_instead_of_manual_reconciliation(client):
    login(client)
    run_id, ids, _, _ = failed_run(client)
    with client.app.state.session_factory() as db:
        db.get(Operation, ids[0]).status = 'UNKNOWN'
        db.commit()
    rows = client.get(PREFIX + f'/runs/{run_id}/operations').json()['items']
    item = next(row for row in rows if row['id'] == ids[0])
    assert item['allowed_actions'] == ['retry']
    assert item['retry_allowed'] is True
    assert client.get(PREFIX + f'/runs/{run_id}').json()['execution_mode'] == 'automatic'


@pytest.mark.parametrize('relative,size', [('../outside.bin', 3), ('inside.bin', 4)])
def test_local_file_id_cannot_bypass_folder_inventory_validation(client, relative, size):
    login(client)
    instance = connection(client)
    root = client.app.state.settings.data_dir
    (root / relative).write_bytes(b'abc')
    with client.app.state.session_factory() as db:
        file = File(instance_id=instance, original_name='inside.bin', upload_name='inside.bin',
                    local_path=relative, size_bytes=size, receive_status='RECEIVED')
        db.add(file); db.commit(); identifier = file.id
    response = client.post(PREFIX + '/workflows', json={
        'name': 'invalid local input', 'instance_id': instance, 'steps': ['upload'],
        'source': {'type': 'local_files', 'file_ids': [identifier]},
        'folder': {'mode': 'existing', 'folder_id': 'folder_a'}, 'dataset_ids': []})
    assert response.status_code == 422, response.text


def test_retrying_duplicate_metadata_row_includes_its_failed_owner(client):
    login(client)
    run_id, ids, _, _ = failed_run(client)
    with client.app.state.session_factory() as db:
        owner, duplicate = [db.get(Operation, identifier) for identifier in ids]
        owner.step = duplicate.step = 'metadata'
        duplicate.result = {'duplicate_of': owner.id, 'valid': True}
        db.commit()
    response = client.post(PREFIX + f'/runs/{run_id}/retry', json={'operation_ids': [ids[1]]},
                           headers={'Idempotency-Key': 'retry-duplicate'})
    assert response.status_code == 202, response.text
    with client.app.state.session_factory() as db:
        assert set(db.get(Run, run_id).input_snapshot['retry_operation_ids']) == set(ids)


def test_csv_input_inherits_automatic_mode_from_saved_workflow(client):
    login(client)
    instance = connection(client)
    mapping = {'locator': {'document_id': 'doc_id'}, 'metadata': {'title': 'title'}}
    response = client.post(PREFIX + '/workflows', json={
        'name': 'automatic CSV', 'instance_id': instance, 'steps': ['metadata'],
        'source': {'type': 'metadata_csv', 'mapping': mapping, 'timezone': 'Asia/Shanghai'},
        'dataset_ids': ['kb_a']})
    assert response.status_code == 201, response.text
    config = {'workflow_id': response.json()['id'], 'instance_id': instance,
              'dataset_ids': ['kb_a'], 'mapping': mapping, 'timezone': 'Asia/Shanghai'}
    preview = client.post(PREFIX + '/metadata/previews/csv', data={'config': json.dumps(config)},
                          files={'file': ('metadata.csv', b'doc_id,title\ndoc,new\n', 'text/csv')},
                          headers={'Idempotency-Key': 'automatic-csv-input'})
    assert preview.status_code == 202, preview.text
    with client.app.state.session_factory() as db:
        assert db.get(Run, preview.json()['run_id']).config_snapshot['execution_mode'] == 'automatic'
