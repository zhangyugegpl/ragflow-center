from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models import File, Operation, ParsePolicy, Run, Workflow, now
from test_api import PREFIX, client, connection, import_workflow, login
from test_worker import store


def test_delete_workflow_hides_configuration_and_preserves_history(client):
    login(client)
    identifier = import_workflow(client)
    with client.app.state.session_factory() as db:
        workflow = db.get(Workflow, identifier)
        workflow.config = {**workflow.config, 'schedule': {'enabled': True, 'cron': '0 2 * * *', 'timezone': 'UTC'}}
        workflow.next_due_at = now() + timedelta(days=1)
        run = Run(kind='WORKFLOW', workflow_id=identifier, instance_id=workflow.instance_id, status='SUCCEEDED')
        db.add(run); db.flush()
        file = File(workflow_id=identifier, import_run_id=run.id, instance_id=workflow.instance_id,
                    original_name='kept.txt', upload_name='kept.txt')
        db.add(file); db.commit(); run_id, file_id = run.id, file.id
    response = client.delete(PREFIX + '/workflows/' + identifier)
    assert response.status_code == 200, response.text
    assert response.json() == {'id': identifier, 'deleted': True}
    assert client.get(PREFIX + '/workflows/' + identifier).status_code == 404
    assert identifier not in {item['id'] for item in client.get(PREFIX + '/workflows').json()['items']}
    assert client.patch(PREFIX + '/workflows/' + identifier, json={'name': 'revived'}).status_code == 404
    assert client.post(PREFIX + '/workflows/' + identifier + '/runs', json={},
                       headers={'Idempotency-Key': 'deleted-run'}).status_code == 404
    assert client.post(PREFIX + '/imports', json={'workflow_id': identifier, 'entries': [
        {'relative_path': 'new.txt', 'size_bytes': 1, 'last_modified_ms': 1}]},
        headers={'Idempotency-Key': 'deleted-import'}).status_code == 404
    assert client.get(PREFIX + '/runs/' + run_id).status_code == 200
    assert client.get(PREFIX + '/files/' + file_id).status_code == 200
    with client.app.state.session_factory() as db:
        saved = db.get(Workflow, identifier)
        assert saved.config['deleted_at'] and saved.next_due_at is None
        assert saved.config['schedule']['enabled'] is False
        assert db.get(Run, run_id) is not None and db.get(File, file_id) is not None


def test_deleting_an_unused_workflow_releases_its_connection(client):
    login(client)
    identifier = import_workflow(client)
    instance = client.get(PREFIX + '/workflows/' + identifier).json()['instance_id']
    assert client.delete(PREFIX + '/workflows/' + identifier).status_code == 200
    response = client.delete(PREFIX + '/connections/' + instance)
    assert response.status_code == 200, response.text


@pytest.mark.parametrize('status', ['RECEIVING', 'AWAITING_CONFIRMATION', 'QUEUED', 'RUNNING', 'NEEDS_REVIEW'])
def test_workflow_delete_rejects_active_or_unresolved_runs(client, status):
    login(client)
    identifier = import_workflow(client)
    with client.app.state.session_factory() as db:
        db.add(Run(kind='WORKFLOW', workflow_id=identifier,
                   instance_id=db.get(Workflow, identifier).instance_id, status=status))
        db.commit()
    response = client.delete(PREFIX + '/workflows/' + identifier)
    assert response.status_code == 409, response.text
    assert client.get(PREFIX + '/workflows/' + identifier).status_code == 200


def test_workflow_delete_rejects_active_reconciliation_of_its_history(client):
    login(client)
    identifier = import_workflow(client)
    with client.app.state.session_factory() as db:
        original = Run(kind='WORKFLOW', workflow_id=identifier,
                       instance_id=db.get(Workflow, identifier).instance_id, status='FAILED')
        db.add(original); db.flush()
        db.add(Run(kind='RECONCILE', instance_id=original.instance_id, status='QUEUED',
                   input_snapshot={'source_run_id': original.id}))
        db.commit()
    assert client.delete(PREFIX + '/workflows/' + identifier).status_code == 409


def test_deleted_workflow_history_cannot_be_resumed(client):
    login(client)
    identifier = import_workflow(client)
    with client.app.state.session_factory() as db:
        run = Run(kind='WORKFLOW', workflow_id=identifier,
                  instance_id=db.get(Workflow, identifier).instance_id, status='FAILED')
        db.add(run); db.flush()
        op = Operation(run_id=run.id, step='download', status='FAILED')
        db.add(op); db.commit(); run_id, operation_id = run.id, op.id
    assert client.delete(PREFIX + '/workflows/' + identifier).status_code == 200
    operations = client.get(PREFIX + '/runs/' + run_id + '/operations').json()['items']
    assert operations[0]['allowed_actions'] == []
    response = client.post(PREFIX + '/runs/' + run_id + '/resume',
                           json={'operation_ids': [operation_id]}, headers={'Idempotency-Key': 'deleted-resume'})
    assert response.status_code == 409, response.text


def test_scheduler_does_not_revive_a_deleted_workflow_from_its_identity_map(store):
    from app.worker import schedule_due
    settings, factory = store
    with factory() as db:
        workflow = Workflow(id='deleted', name='deleted', instance_id='rf',
                            config={'schedule': {'enabled': True, 'cron': '* * * * *', 'timezone': 'UTC'}})
        db.add(workflow); db.commit()
        with factory() as independent:
            saved = independent.get(Workflow, workflow.id)
            saved.config = {**saved.config, 'deleted_at': now().isoformat()}
            independent.commit()
        schedule_due(db)
        assert db.scalar(select(Run.id).where(Run.workflow_id == workflow.id)) is None


def test_queue_rejects_a_deleted_workflow(store):
    from app.core import AppError
    from app.routes.common import queue
    settings, factory = store
    with factory() as db:
        db.add(Workflow(id='deleted', name='deleted', instance_id='rf', config={'deleted_at': now().isoformat()}))
        db.commit()
        with pytest.raises(AppError) as failure:
            queue(db, 'WORKFLOW', 'rf', 'deleted')
        assert failure.value.status == 404


def test_delete_parse_policy_preserves_completed_rounds_and_can_be_configured_again(client):
    login(client)
    identifier = connection(client)
    with client.app.state.session_factory() as db:
        run = Run(kind='PARSE_ROUND', instance_id=identifier, status='SUCCEEDED')
        db.add(run); db.flush()
        db.add(ParsePolicy(instance_id=identifier, enabled=True, last_run_id=run.id))
        db.commit(); run_id = run.id
    response = client.delete(PREFIX + '/connections/' + identifier + '/parse-policy')
    assert response.status_code == 200, response.text
    assert response.json() == {'id': identifier, 'deleted': True}
    assert client.get(PREFIX + '/connections/' + identifier + '/parse-policy').json()['configured'] is False
    assert client.post(PREFIX + '/connections/' + identifier + '/parse-policy/run',
                       headers={'Idempotency-Key': 'deleted-policy'}).status_code == 404
    assert client.get(PREFIX + '/runs/' + run_id).status_code == 200
    response = client.put(PREFIX + '/connections/' + identifier + '/parse-policy', json={
        'dataset_ids': ['kb_a'], 'enabled': False, 'interval_minutes': 30, 'running_threshold': 20, 'round_limit': 60})
    assert response.status_code == 200, response.text
    assert response.json()['configured'] is True


@pytest.mark.parametrize('status', ['QUEUED', 'RUNNING', 'NEEDS_REVIEW'])
def test_parse_policy_delete_rejects_active_rounds(client, status):
    login(client)
    identifier = connection(client)
    with client.app.state.session_factory() as db:
        db.add(ParsePolicy(instance_id=identifier))
        db.add(Run(kind='PARSE_ROUND', instance_id=identifier, status=status))
        db.commit()
    assert client.delete(PREFIX + '/connections/' + identifier + '/parse-policy').status_code == 409
    assert client.get(PREFIX + '/connections/' + identifier + '/parse-policy').json()['configured'] is True


def test_task_deletions_require_csrf_and_allow_cross_origin_delete_preflight(client):
    login(client)
    identifier = import_workflow(client)
    client.headers.pop('X-CSRF-Token')
    assert client.delete(PREFIX + '/workflows/' + identifier).status_code == 403
    response = client.options(PREFIX + '/workflows/' + identifier, headers={
        'Origin': 'http://localhost', 'Access-Control-Request-Method': 'DELETE',
        'Access-Control-Request-Headers': 'X-CSRF-Token'})
    assert response.status_code == 200, response.text
    assert 'DELETE' in response.headers['access-control-allow-methods']
