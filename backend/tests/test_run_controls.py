from copy import deepcopy

from sqlalchemy import select

from app.models import Operation, Run, Workflow
from test_api import PREFIX, client, import_workflow, login


def make_run(client, status='QUEUED'):
    workflow_id = import_workflow(client)
    with client.app.state.session_factory() as db:
        workflow = db.get(Workflow, workflow_id)
        run = Run(kind='WORKFLOW', instance_id=workflow.instance_id, workflow_id=workflow.id,
                  status=status, config_snapshot=deepcopy(workflow.config), notification_cycle=4,
                  input_snapshot={'file_ids': ['original'], 'incremental_window': {'end_at': 'frozen'}},
                  result={'stage_retry': {'round': 1, 'limit': 2}, 'stage_inputs': {'upload': ['original']}})
        db.add(run); db.flush()
        db.add(Operation(run_id=run.id, step='upload', status='SUCCEEDED'))
        db.commit()
        return run.id


def control(client, run_id, action):
    return client.post(PREFIX + f'/runs/{run_id}/control', json={'action': action})


def test_pause_continue_preserves_original_run_budget_and_workflow_occupancy(client):
    login(client)
    run_id = make_run(client)
    response = control(client, run_id, 'pause')
    assert response.status_code == 200, response.text
    assert response.json()['status'] == 'PAUSED'
    assert response.json()['control_actions'] == ['start', 'stop']
    assert control(client, run_id, 'pause').json()['status'] == 'PAUSED'
    with client.app.state.session_factory() as db:
        run = db.get(Run, run_id)
        assert run.status == 'QUEUED'  # The existing unique active-workflow index still applies.
        assert run.notification_cycle == 4
        assert run.input_snapshot['file_ids'] == ['original']
        assert run.result['stage_retry'] == {'round': 1, 'limit': 2}
    response = control(client, run_id, 'start')
    assert response.status_code == 200 and response.json()['status'] == 'QUEUED'
    assert client.get(PREFIX + '/runs', params={'status': 'PAUSED'}).json()['total'] == 0
    with client.app.state.session_factory() as db:
        assert db.get(Run, run_id).notification_cycle == 4
        assert db.scalars(select(Run)).all()[0].id == run_id
    counts = client.get(PREFIX + f'/runs/{run_id}').json()['operation_counts']
    assert counts['SUCCEEDED'] == 1  # Internal control records are never business operations.


def test_stop_then_soft_delete_retains_history_and_excludes_default_list(client):
    login(client)
    run_id = make_run(client)
    response = control(client, run_id, 'stop')
    assert response.status_code == 200 and response.json()['status'] == 'STOPPED'
    assert control(client, run_id, 'start').status_code == 409
    response = client.delete(PREFIX + f'/runs/{run_id}')
    assert response.status_code == 200 and response.json()['status'] == 'DELETED'
    assert client.delete(PREFIX + f'/runs/{run_id}').status_code == 200
    assert client.get(PREFIX + '/runs').json()['total'] == 0
    assert client.get(PREFIX + '/runs', params={'status': 'DELETED'}).json()['items'][0]['id'] == run_id
    assert client.get(PREFIX + f'/runs/{run_id}').json()['control_actions'] == []
    with client.app.state.session_factory() as db:
        assert db.get(Run, run_id).status == 'STOPPED'
        assert db.scalar(select(Operation.id).where(Operation.run_id == run_id, Operation.step == 'upload'))


def test_active_and_uncertain_runs_cannot_be_deleted(client):
    login(client)
    run_id = make_run(client)
    assert client.delete(PREFIX + f'/runs/{run_id}').status_code == 409
    control(client, run_id, 'stop')
    with client.app.state.session_factory() as db:
        db.add(Operation(run_id=run_id, step='metadata', status='FAILED', result={'write_uncertain': True}))
        db.commit()
    assert client.delete(PREFIX + f'/runs/{run_id}').status_code == 409
    assert 'delete' not in client.get(PREFIX + f'/runs/{run_id}').json()['control_actions']


def test_paused_status_filter_does_not_include_queued_or_other_instances(client):
    login(client)
    run_id = make_run(client)
    control(client, run_id, 'pause')
    assert client.get(PREFIX + '/runs', params={'status': 'PAUSED'}).json()['total'] == 1
    assert client.get(PREFIX + '/runs', params={'status': 'QUEUED'}).json()['total'] == 0
    assert client.get(PREFIX + '/runs', params={'status': 'PAUSED', 'instance_id': 'other'}).json()['total'] == 0


def test_invalid_controls_and_unconfirmed_inputs_cannot_bypass_confirmation(client):
    login(client)
    run_id = make_run(client, 'AWAITING_CONFIRMATION')
    assert control(client, run_id, 'start').status_code == 409
    assert control(client, run_id, 'invalid').status_code == 422


def test_a_replayed_pause_request_does_not_pause_a_resumed_run_again(client):
    login(client)
    run_id = make_run(client)
    url = PREFIX + f'/runs/{run_id}/control'
    headers = {'Idempotency-Key': 'pause-once'}
    assert client.post(url, json={'action': 'pause'}, headers=headers).json()['status'] == 'PAUSED'
    assert control(client, run_id, 'start').json()['status'] == 'QUEUED'
    assert client.post(url, json={'action': 'pause'}, headers=headers).json()['status'] == 'PAUSED'
    assert client.get(PREFIX + f'/runs/{run_id}').json()['status'] == 'QUEUED'
