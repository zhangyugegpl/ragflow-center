from app.models import Operation, Run
from test_api import PREFIX, client, import_workflow, login


def test_rejected_preview_rows_cannot_be_resumed_after_other_rows_succeed(client):
    login(client)
    workflow = import_workflow(client)
    with client.app.state.session_factory() as db:
        from app.models import Workflow
        instance = db.get(Workflow, workflow).instance_id
        run = Run(kind='METADATA', instance_id=instance, status='PARTIAL_FAILED',
                  input_snapshot={'phase': 'execute'})
        db.add(run)
        db.flush()
        op = Operation(run_id=run.id, step='metadata', status='FAILED',
                       input_data={'preview': True, 'values': {'value': 1}},
                       result={'valid': False},
                       error={'code': 'DUPLICATE_TARGET_CONFLICT', 'message': '冲突目标'})
        db.add(op)
        db.commit()
        run_id, op_id = run.id, op.id
    listed = client.get(PREFIX + f'/runs/{run_id}/operations').json()['items']
    assert listed[0]['allowed_actions'] == []
    response = client.post(PREFIX + f'/runs/{run_id}/resume', json={'operation_ids': [op_id]},
                           headers={'Idempotency-Key': 'invalid-preview-resume'})
    assert response.status_code == 409
    assert response.json()['error']['code'] == 'UNSAFE_RESUME'
