from types import SimpleNamespace

from sqlalchemy import select

from app.models import Document, Operation, Run, Workflow, now
from test_api import PREFIX, client, import_workflow, login


def test_stopped_automatic_run_can_only_read_back_uncertain_metadata_and_stays_stopped(client, monkeypatch):
    login(client)
    workflow_id = import_workflow(client)
    with client.app.state.session_factory() as db:
        workflow = db.get(Workflow, workflow_id)
        run = Run(kind='WORKFLOW', workflow_id=workflow_id, instance_id=workflow.instance_id,
                  status='QUEUED', config_snapshot=workflow.config)
        doc = Document(instance_id=workflow.instance_id, dataset_id='kb_a', document_id='doc')
        db.add_all([run, doc]); db.flush()
        op = Operation(run_id=run.id, document_ref_id=doc.id, dataset_id='kb_a', document_id='doc',
                       step='metadata', status='UNKNOWN', sent_at=now(),
                       input_data={'values': {'tag': 'frozen'}, 'merged_metadata': {'tag': 'frozen'}},
                       result={'metadata_mode': 'initial', 'write_uncertain': True})
        db.add(op); db.commit()
        run_id, op_id = run.id, op.id
    assert client.post(PREFIX + f'/runs/{run_id}/control', json={'action': 'stop'}).status_code == 200
    assert client.delete(PREFIX + f'/runs/{run_id}').status_code == 409
    ops = client.get(PREFIX + f'/runs/{run_id}/operations').json()['items']
    assert ops[0]['allowed_actions'] == ['reconcile']
    result = client.post(PREFIX + f'/runs/{run_id}/reconcile', json={'operation_ids': [op_id]},
                         headers={'Idempotency-Key': 'stopped-read-only'})
    assert result.status_code == 202, result.text
    calls = []
    def read_metadata(dataset, document):
        calls.append((dataset, document))
        return {'tag': 'frozen'}, True
    # Deliberately expose no remote write methods: this path must remain read-only.
    monkeypatch.setattr('app.executor.client_for', lambda *_: SimpleNamespace(read_metadata=read_metadata))
    from app.executor import process_run
    with client.app.state.session_factory() as db:
        process_run(db, db.get(Run, result.json()['run_id']), client.app.state.settings)
        assert db.get(Run, run_id).status == 'STOPPED'
        assert db.get(Operation, op_id).status == 'SUCCEEDED'
        assert db.get(Operation, op_id).result['write_uncertain'] is False
        assert calls == [('kb_a', 'doc')]
    assert client.delete(PREFIX + f'/runs/{run_id}').status_code == 200
