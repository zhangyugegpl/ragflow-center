"""Regression checks for controls crossing legacy routes and worker boundaries."""
from copy import deepcopy

import pytest
from sqlalchemy import func, select

from app.models import Document, Operation, Run, Workflow
from app.run_control import RunControlInterrupt, change, describe, state
from test_api import PREFIX, client, import_workflow, login
from test_worker import store


def failed_metadata_run(client, status):
    workflow_id = import_workflow(client)
    with client.app.state.session_factory() as db:
        workflow = db.get(Workflow, workflow_id)
        run = Run(kind='WORKFLOW', instance_id=workflow.instance_id, workflow_id=workflow.id,
                  status=status, config_snapshot=deepcopy(workflow.config))
        document = Document(instance_id=workflow.instance_id, dataset_id='kb_a', document_id='doc')
        db.add_all([run, document])
        db.flush()
        op = Operation(run_id=run.id, step='metadata', status='PENDING',
                       document_ref_id=document.id, dataset_id='kb_a', document_id='doc',
                       input_data={'values': {'tag': 'frozen'}})
        db.add(op)
        db.commit()
        return run.id, op.id


@pytest.mark.parametrize('controlled', ['STOPPED', 'DELETED'])
@pytest.mark.parametrize('legacy_action', ['resume', 'retry', 'force_metadata_overwrite'])
def test_legacy_write_routes_cannot_restart_stopped_or_deleted_run(client, controlled, legacy_action):
    login(client)
    run_id, op_id = failed_metadata_run(client, 'QUEUED' if controlled == 'STOPPED' else 'FAILED')
    if controlled == 'STOPPED':
        response = client.post(PREFIX + f'/runs/{run_id}/control', json={'action': 'stop'})
    else:
        response = client.delete(PREFIX + f'/runs/{run_id}')
    assert response.status_code == 200, response.text
    assert response.json()['status'] == controlled
    endpoint = 'resume' if legacy_action == 'resume' else 'retry'
    payload = {'operation_ids': [op_id]}
    if legacy_action == 'force_metadata_overwrite':
        payload.update(force_metadata_overwrite=True, confirm_metadata_overwrite=True)
    response = client.post(PREFIX + f'/runs/{run_id}/{endpoint}', json=payload,
                           headers={'Idempotency-Key': legacy_action + '-' + controlled})
    assert response.status_code == 409, response.text
    with client.app.state.session_factory() as db:
        run = db.get(Run, run_id)
        assert run.status == ('STOPPED' if controlled == 'STOPPED' else 'FAILED')
        assert describe(db, run)['status'] == controlled
        assert db.scalar(select(func.count()).select_from(Operation).where(
            Operation.run_id == run_id, Operation.step == 'metadata')) == 1
        assert db.get(Operation, op_id).result.get('superseded_by') is None


@pytest.mark.parametrize('action,expected', [('pause', 'PAUSED'), ('stop', 'STOPPED')])
def test_request_between_candidate_read_and_worker_claim_is_settled(store, monkeypatch, action, expected):
    from app import worker
    settings, factory = store
    with factory() as db:
        run = Run(kind='WORKFLOW', instance_id='rf')
        db.add(run)
        db.commit()
        run_id = run.id
    ready = worker._run_ready
    calls = []

    def publish_before_claim(run):
        calls.append(run.id)
        if len(calls) == 2:
            with factory() as api:
                change(api, api.get(Run, run_id), action, idle=False)
        return ready(run)

    monkeypatch.setattr(worker, '_run_ready', publish_before_claim)
    monkeypatch.setattr(worker, 'process_run', lambda *_: pytest.fail('controlled run was executed'))
    assert worker.execute_queued_run(settings, run_id) is False
    with factory() as db:
        run = db.get(Run, run_id)
        assert state(db, run_id)['state'] == expected
        assert run.status == ('QUEUED' if action == 'pause' else 'STOPPED')


@pytest.mark.parametrize('action,expected', [('pause', 'PAUSED'), ('stop', 'STOPPED')])
def test_restart_settles_control_requested_while_still_queued(store, action, expected):
    from app.worker import recover_interrupted
    _, factory = store
    with factory() as db:
        run = Run(kind='WORKFLOW', instance_id='rf', notification_cycle=6,
                  result={'stage_retry': {'round': 1, 'limit': 2}})
        db.add(run)
        db.commit()
        change(db, run, action, idle=False)
        assert run.status == 'QUEUED'
        run_id = run.id
    with factory() as db:
        recover_interrupted(db)
    with factory() as db:
        run = db.get(Run, run_id)
        assert state(db, run_id)['state'] == expected
        assert run.status == ('QUEUED' if action == 'pause' else 'STOPPED')
        assert run.notification_cycle == 6
        assert run.result['stage_retry'] == {'round': 1, 'limit': 2}


def watermark_run(factory):
    previous = {'last_run_at': '2026-10-01T00:00:00+00:00'}
    with factory() as db:
        workflow = Workflow(name='incremental', instance_id='rf', config={}, cursor=previous)
        db.add(workflow)
        db.flush()
        run = Run(kind='WORKFLOW', instance_id='rf', workflow_id=workflow.id, status='RUNNING',
                  config_snapshot={'source': {'time_parameter': 'updated_after'}},
                  input_snapshot={'incremental_window': {'end_at': '2026-11-01T00:00:00+00:00'}},
                  result={'source_scan_complete': True})
        db.add(run)
        db.flush()
        db.add(Operation(run_id=run.id, step='download', status='SUCCEEDED'))
        db.commit()
        return run.id, workflow.id, previous


@pytest.mark.parametrize('action', ['pause', 'stop'])
def test_finish_run_cannot_publish_watermark_after_accepted_control(store, action):
    from app.executor import finish_run
    _, factory = store
    run_id, workflow_id, previous = watermark_run(factory)
    with factory() as api:
        change(api, api.get(Run, run_id), action, idle=False)
    with factory() as db:
        db.info['control_run_id'] = run_id
        with pytest.raises(RunControlInterrupt):
            finish_run(db, db.get(Run, run_id))
        db.rollback()
    with factory() as db:
        assert db.get(Run, run_id).status == 'RUNNING'
        assert db.get(Workflow, workflow_id).cursor == previous


@pytest.mark.parametrize('action', ['pause', 'stop'])
def test_terminal_commit_rolls_back_watermark_if_control_arrives_after_calculation(store, action):
    _, factory = store
    run_id, workflow_id, previous = watermark_run(factory)
    with factory() as db:
        run = db.get(Run, run_id)
        workflow = db.get(Workflow, workflow_id)
        db.info['control_run_id'] = run_id
        run.status = 'SUCCEEDED'
        workflow.cursor = {'last_run_at': '2026-11-01T00:00:00+00:00'}
        with factory() as api:
            change(api, api.get(Run, run_id), action, idle=False)
        with pytest.raises(RunControlInterrupt):
            db.commit()
        db.rollback()
    with factory() as db:
        assert db.get(Run, run_id).status == 'RUNNING'
        assert db.get(Workflow, workflow_id).cursor == previous
