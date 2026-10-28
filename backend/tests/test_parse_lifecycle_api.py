"""HTTP contracts for a finite parsing cycle, using the real application and database."""
from datetime import timedelta

from sqlalchemy import func, select

from app.models import Operation, ParsePolicy, Run, now
from test_api import PREFIX, client, connection, login


def configure(client, instance, *, enabled):
    response = client.put(PREFIX + f'/connections/{instance}/parse-policy', json={
        'dataset_ids': ['kb_a'], 'enabled': enabled, 'interval_minutes': 10,
        'running_threshold': 20, 'round_limit': 60,
    })
    assert response.status_code == 200, response.text
    return response.json()


def test_saving_automatic_trigger_does_not_create_periodic_empty_rounds(client):
    from app.worker import schedule_due
    login(client)
    instance = connection(client)
    configure(client, instance, enabled=True)
    with client.app.state.session_factory() as db:
        schedule_due(db, now() + timedelta(days=1))
        assert db.scalar(select(func.count()).select_from(Run).where(
            Run.instance_id == instance, Run.kind == 'PARSE_ROUND')) == 0
    body = client.get(PREFIX + f'/connections/{instance}/parse-policy').json()
    assert body['enabled'] is True
    assert body['next_due_at'] is None
    assert body['sessions'] == []


def test_manual_start_while_automatic_trigger_disabled_creates_a_finite_cycle(client):
    login(client)
    instance = connection(client)
    configure(client, instance, enabled=False)
    started = client.post(PREFIX + f'/connections/{instance}/parse-policy/run', json={},
                          headers={'Idempotency-Key': 'finite-manual-cycle'})
    assert started.status_code == 202, started.text
    run_id = started.json()['run_id']
    body = client.get(PREFIX + f'/connections/{instance}/parse-policy').json()
    sessions = body.get('sessions', [])
    assert len(sessions) == 1, 'manual start must persist a cycle that can continue beyond one round'
    assert sessions[0]['status'] == 'ACTIVE'
    assert sessions[0]['dataset_ids'] == ['kb_a']
    assert sessions[0]['last_run_id'] == run_id
    assert body['enabled'] is False
    repeated = client.post(PREFIX + f'/connections/{instance}/parse-policy/run', json={},
                           headers={'Idempotency-Key': 'finite-manual-cycle'})
    assert repeated.status_code == 202
    assert repeated.json()['run_id'] == run_id
    assert len(client.get(PREFIX + f'/connections/{instance}/parse-policy').json()['sessions']) == 1


def test_stop_preserves_automatic_trigger_and_already_accepted_parse(client):
    login(client)
    instance = connection(client)
    configure(client, instance, enabled=True)
    started = client.post(PREFIX + f'/connections/{instance}/parse-policy/run', json={},
                          headers={'Idempotency-Key': 'cycle-before-stop'})
    assert started.status_code == 202, started.text
    run_id = started.json()['run_id']
    with client.app.state.session_factory() as db:
        run = db.get(Run, run_id)
        run.status = 'SUCCEEDED'
        op = Operation(run_id=run_id, step='parse', status='RUNNING',
                       dataset_id='kb_a', document_id='already-accepted', sent_at=now(), accepted_at=now())
        db.add(op)
        db.commit()
        operation_id, accepted_at = op.id, op.accepted_at
    stopped = client.post(PREFIX + f'/connections/{instance}/parse-policy/stop', json={})
    assert stopped.status_code == 200, stopped.text
    body = client.get(PREFIX + f'/connections/{instance}/parse-policy').json()
    assert body['enabled'] is True, 'stopping this cycle must not disable the next workflow wakeup'
    assert body['next_due_at'] is None
    assert body['sessions'][0]['status'] == 'PAUSED'
    with client.app.state.session_factory() as db:
        saved = db.get(Operation, operation_id)
        assert saved.status == 'RUNNING'
        assert saved.accepted_at.replace(tzinfo=None) == accepted_at.replace(tzinfo=None)
        assert db.get(ParsePolicy, instance).enabled is True
