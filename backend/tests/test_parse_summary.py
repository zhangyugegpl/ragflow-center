import pytest

from app.models import Operation, Run, now
from test_worker import Remote, doc, store


@pytest.mark.parametrize(('reason', 'documents', 'threshold', 'expected_load'), [
    ('UPSTREAM_PENDING', [], 20, None),
    ('NO_CANDIDATES', [], 20, 0),
    ('THRESHOLD_REACHED', [doc('busy', status='RUNNING')], 1, 1),
    ('UNKNOWN_REMOTE_STATE', [doc('unknown', status='UNKNOWN')], 20, None),
])
def test_skipped_round_reason_and_load_are_persisted_in_new_session(store, reason, documents, threshold, expected_load):
    from app.executor import perform_round

    _, factory = store
    remote = Remote(docs={'a': documents})
    with factory() as db:
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={
            'dataset_ids': ['a'], 'running_threshold': threshold}, result={'keep': 'existing'})
        db.add(run)
        if reason == 'UPSTREAM_PENDING':
            owner = Run(kind='WORKFLOW', instance_id='rf', status='FAILED')
            db.add(owner)
            db.flush()
            db.add(Operation(run_id=owner.id, dataset_id='a', step='map', status='FAILED', sent_at=now(),
                             result={'write_uncertain': True}))
        db.commit()
        identifier = run.id

        perform_round(db, run, remote)

    with factory() as reader:
        saved = reader.get(Run, identifier)
        assert saved.status == 'SKIPPED'
        assert saved.result['keep'] == 'existing'
        summary = saved.result['round_summary']
        assert summary['blocked_reason'] == reason
        assert summary['load_count'] == expected_load
        assert summary['candidate_count'] == 0 and summary['submitted_count'] == 0
    assert remote.submissions == []


def test_successful_round_counts_are_persisted_after_submission_in_new_session(store):
    from app.executor import perform_round

    _, factory = store
    remote = Remote(docs={'a': [doc('one'), doc('two')]})
    with factory() as db:
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={
            'dataset_ids': ['a'], 'running_threshold': 20, 'round_limit': 2})
        db.add(run)
        db.commit()
        identifier = run.id

        perform_round(db, run, remote)

    with factory() as reader:
        saved = reader.get(Run, identifier)
        assert saved.status == 'SUCCEEDED'
        summary = saved.result['round_summary']
        assert summary['blocked_reason'] is None
        assert summary['load_count'] == 0
        assert summary['candidate_count'] == 2 and summary['submitted_count'] == 2
    assert remote.submissions == [('a', ['one', 'two'])]
