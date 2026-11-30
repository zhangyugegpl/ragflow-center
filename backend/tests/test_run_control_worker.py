from copy import deepcopy

import pytest
from sqlalchemy import select

from app.models import File, Operation, Run
from app.run_control import change, describe, state
from test_worker import Remote, bind_remote, store


def local_run(settings, factory):
    with factory() as db:
        for identifier in ['first', 'second']:
            (settings.data_dir / (identifier + '.txt')).write_text(identifier)
            db.add(File(id=identifier, instance_id='rf', original_name=identifier + '.txt',
                        upload_name=identifier + '.txt', local_path=identifier + '.txt',
                        receive_status='RECEIVED', size_bytes=len(identifier)))
        run = Run(kind='WORKFLOW', instance_id='rf', notification_cycle=5, config_snapshot={
            'source': {'type': 'local_files'}, 'steps': ['upload'], 'execution_mode': 'automatic',
            'stage_retry_limit': 2, 'folder': {'mode': 'existing', 'folder_id': 'folder'}},
            input_snapshot={'file_ids': ['first', 'second']})
        db.add(run); db.commit()
        return run.id


@pytest.mark.parametrize('action,expected', [('pause', 'PAUSED'), ('stop', 'STOPPED')])
def test_control_requested_during_upload_keeps_receipt_and_stops_next_file(store, monkeypatch, action, expected):
    from app.executor import process_run
    settings, factory = store
    run_id = local_run(settings, factory)
    remote = Remote()
    original = remote.upload
    def upload(folder, files):
        result = original(folder, files)
        if len(remote.uploads) == 1:
            with factory() as db:
                change(db, db.get(Run, run_id), action, idle=False)
        return result
    remote.upload = upload
    bind_remote(monkeypatch, remote)
    with factory() as db:
        process_run(db, db.get(Run, run_id), settings)
        assert describe(db, db.get(Run, run_id))['status'] == expected
        assert len(remote.uploads) == 1
        first = db.scalar(select(Operation).where(Operation.run_id == run_id, Operation.file_id == 'first'))
        assert first.status == 'SUCCEEDED'
        assert db.get(Run, run_id).notification_cycle == 5
        if action == 'pause':
            frozen = deepcopy(db.get(Run, run_id).result)
            change(db, db.get(Run, run_id), 'start', idle=True)
            assert db.get(Run, run_id).result == frozen
            process_run(db, db.get(Run, run_id), settings)
            assert db.get(Run, run_id).status == 'SUCCEEDED'
            assert len(remote.uploads) == 2


def test_worker_restart_cannot_unpause_or_reset_budget(store, monkeypatch):
    from app.worker import execute_queued_run, recover_interrupted
    settings, factory = store
    with factory() as db:
        run = Run(id='paused', kind='WORKFLOW', instance_id='rf', status='RUNNING', notification_cycle=8,
                  result={'stage_retry': {'round': 1, 'limit': 2}})
        db.add(run); db.commit()
        change(db, run, 'pause', idle=False)
        recover_interrupted(db)
        assert describe(db, run)['status'] == 'PAUSED'
        assert run.result['stage_retry']['round'] == 1
    monkeypatch.setattr('app.worker.process_run', lambda *_: pytest.fail('paused run was dispatched'))
    assert execute_queued_run(settings, 'paused') is False


def test_pause_between_intent_and_request_keeps_uncertain_write_protection(store):
    from app.executor import check_guard
    from app.run_control import RunControlInterrupt, settle
    settings, factory = store
    with factory() as db:
        run = Run(kind='WORKFLOW', instance_id='rf', status='RUNNING')
        db.add(run); db.flush()
        op = Operation(run_id=run.id, step='metadata', status='RUNNING')
        from app.models import now
        op.sent_at = now()
        db.add(op); db.commit()
        stamp = op.sent_at
        change(db, run, 'stop', idle=False)
        db.info['control_run_id'] = run.id
        with pytest.raises(RunControlInterrupt):
            check_guard(db)
        settle(db, run)
        assert op.status == 'UNKNOWN' and op.sent_at == stamp
        assert op.result['write_uncertain'] is True
