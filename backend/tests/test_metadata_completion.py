import pytest

from app.models import Operation, Run
from test_metadata_overwrite import SQL_VALUES, metadata_operation, overwrite_api
from test_worker import store


def test_empty_metadata_initializes_without_force_and_completes_run(store, overwrite_api):
    from app.executor import finish_run
    from app.metadata import update_operation
    _, factory = store
    remote, state = overwrite_api
    with factory() as db:
        run, _, document, op = metadata_operation(db)
        update_operation(db, op, remote)
        finish_run(db, run)
        db.expire_all()
        assert db.get(Operation, op.id).status == 'SUCCEEDED'
        assert db.get(Run, run.id).status == 'SUCCEEDED'
        assert state['puts'] == [SQL_VALUES] and document.ready_to_parse is True
        assert not op.input_data.get('force_metadata_overwrite')
        assert not op.result.get('requires_metadata_overwrite')


@pytest.mark.parametrize('old_status', ['FAILED', 'UNKNOWN'])
def test_metadata_retry_success_clears_current_uncertainty_markers(store, old_status):
    from app.executor import finish_run, succeeded
    _, factory = store
    with factory() as db:
        run, _, _, op = metadata_operation(db)
        op.status = old_status
        op.error = {'code': 'METADATA_UNVERIFIED', 'message': 'old attempt'}
        op.result = {'requires_metadata_overwrite': True, 'write_uncertain': True,
                     'metadata_read_verified': False, 'audit_context': 'keep'}
        succeeded(op, {'verified': True})
        finish_run(db, run)
        db.expire_all()
        current = db.get(Operation, op.id)
        assert current.status == 'SUCCEEDED' and current.error is None
        assert current.result.get('requires_metadata_overwrite') is False
        assert current.result.get('write_uncertain') is False
        assert current.result['audit_context'] == 'keep'
        assert db.get(Run, run.id).status == 'SUCCEEDED'


def test_successful_legacy_metadata_flag_cannot_reopen_completed_run(store):
    from app.executor import finish_run
    _, factory = store
    with factory() as db:
        run, _, _, op = metadata_operation(db)
        op.status = 'SUCCEEDED'
        op.result = {'requires_metadata_overwrite': True, 'verified': True}
        db.commit()
        finish_run(db, run)
        db.expire_all()
        assert db.get(Run, run.id).status == 'SUCCEEDED'
