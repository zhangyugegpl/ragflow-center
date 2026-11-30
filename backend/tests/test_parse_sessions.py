from datetime import timedelta

import pytest
from sqlalchemy import select

from app.executor import process_run
from app.models import Operation, ParsePolicy, Run, now
from app.worker import schedule_due
from test_worker import Remote, bind_remote, doc, store


def workflow(db, datasets=None):
    run = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={
        'steps': ['parse_ready'], 'source': {'type': 'datasets'}, 'dataset_ids': datasets or ['a']})
    db.add(run)
    db.commit()
    return run


def test_new_ready_workflow_wakes_default_policy_once_and_survives_restart(store, monkeypatch):
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    with factory() as db:
        run = workflow(db)
        process_run(db, run, settings)
        policy = db.get(ParsePolicy, 'rf')
        assert policy is not None, 'new successful readiness must wake demand parsing without a saved policy'
        assert policy.enabled and policy.interval_minutes == 30
        rounds = list(db.scalars(select(Run).where(Run.kind == 'PARSE_ROUND')))
        assert len(rounds) == 1 and rounds[0].config_snapshot['dataset_ids'] == ['a']
        run.status = 'QUEUED'
        db.commit()
        process_run(db, run, settings)
        assert len(list(db.scalars(select(Run).where(Run.kind == 'PARSE_ROUND')))) == 1
    with factory() as db:
        schedule_due(db, now() + timedelta(days=1))
        assert len(list(db.scalars(select(Run).where(Run.kind == 'PARSE_ROUND')))) == 1


def test_saved_enabled_policy_alone_never_polls_or_replays_old_readiness(store):
    _, factory = store
    with factory() as db:
        db.add(ParsePolicy(instance_id='rf', dataset_ids=['a'], enabled=True))
        owner = workflow(db)
        owner.status = 'SUCCEEDED'
        db.add(Operation(run_id=owner.id, step='parse_ready', status='SUCCEEDED'))
        db.commit()
        schedule_due(db, now() + timedelta(days=1))
        assert list(db.scalars(select(Run).where(Run.kind == 'PARSE_ROUND'))) == []


def test_explicit_disable_does_not_auto_wake(store, monkeypatch):
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    with factory() as db:
        db.add(ParsePolicy(instance_id='rf', dataset_ids=['b'], enabled=False))
        run = workflow(db)
        process_run(db, run, settings)
        assert list(db.scalars(select(Run).where(Run.kind == 'PARSE_ROUND'))) == []


def test_manual_session_empty_completes_and_does_not_build_more_rounds(store, monkeypatch):
    from app.parsing import start_sessions
    from app.models import ParseSession
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    with factory() as db:
        policy = ParsePolicy(instance_id='rf', dataset_ids=['a'], enabled=False)
        db.add(policy); db.commit()
        run, sessions = start_sessions(db, policy, ['a'], 'MANUAL')
        db.commit()
        process_run(db, run, settings)
        assert sessions[0].status == 'COMPLETED'
        schedule_due(db, now() + timedelta(days=1))
        assert len(list(db.scalars(select(Run).where(Run.kind == 'PARSE_ROUND')))) == 1
        assert db.get(ParseSession, sessions[0].id).next_due_at is None


def test_drain_is_read_only_and_finishes_without_empty_rounds(store, monkeypatch):
    from app.parsing import poll_sessions, start_sessions
    settings, factory = store
    remote = Remote(docs={'a': [doc('busy', status='RUNNING')]})
    bind_remote(monkeypatch, remote)
    with factory() as db:
        policy = ParsePolicy(instance_id='rf', dataset_ids=['a'], enabled=True)
        db.add(policy); db.commit()
        run, sessions = start_sessions(db, policy, ['a'], 'MANUAL'); db.commit()
        process_run(db, run, settings)
        assert sessions[0].status == 'DRAINING'
        remote.docs['a'] = [doc('busy', status='DONE')]
        poll_sessions(db, settings, now() + timedelta(hours=1))
        assert sessions[0].status == 'COMPLETED'
        assert len(list(db.scalars(select(Run).where(Run.kind == 'PARSE_ROUND')))) == 1
        assert remote.submissions == []


@pytest.mark.parametrize('status', ['UNKNOWN', 'read_error'])
def test_uncertain_session_blocks_after_bounded_reads_and_can_be_restarted(store, monkeypatch, status):
    from app.parsing import poll_sessions, start_sessions
    settings, factory = store
    remote = Remote(docs={'a': [doc('uncertain', status='UNKNOWN')]})
    if status == 'read_error':
        def broken(_):
            raise TimeoutError('offline')
        remote.iter_documents = broken
    bind_remote(monkeypatch, remote)
    with factory() as db:
        policy = ParsePolicy(instance_id='rf', dataset_ids=['a'], enabled=True)
        db.add(policy); db.commit()
        run, sessions = start_sessions(db, policy, ['a'], 'MANUAL'); db.commit()
        process_run(db, run, settings)
        for hours in range(1, 5):
            poll_sessions(db, settings, now() + timedelta(hours=hours))
            schedule_due(db, now() + timedelta(hours=hours))
        if status == 'UNKNOWN':
            assert sessions[0].status == 'COMPLETED' and remote.submissions == []
            return
        assert sessions[0].status == 'BLOCKED'
        assert sessions[0].error and remote.submissions == []
        _, restarted = start_sessions(db, policy, ['a'], 'MANUAL')
        assert restarted[0].id == sessions[0].id and restarted[0].status == 'ACTIVE'


def test_different_library_manual_start_opens_its_own_first_round(store):
    from app.parsing import start_sessions
    _, factory = store
    with factory() as db:
        policy = ParsePolicy(instance_id='rf', dataset_ids=['a', 'b'])
        db.add(policy); db.commit()
        first, _ = start_sessions(db, policy, ['a'])
        second, sessions = start_sessions(db, policy, ['b'])
        assert second.id != first.id
        assert second.config_snapshot['dataset_ids'] == ['b'] and sessions[0].last_run_id == second.id


def test_stop_between_batches_prevents_remaining_submissions(store, monkeypatch):
    from app.parsing import start_sessions, stop_sessions
    from app.models import ParseSession
    from concurrent.futures import ThreadPoolExecutor
    import time
    settings, factory = store
    remote = Remote(docs={'a': [doc(str(index)) for index in range(23)]})
    original = remote.submit_parse
    pool = ThreadPoolExecutor(max_workers=1)
    stopping = []
    def stop():
        with factory() as another:
            stop_sessions(another, 'rf')
    def submit(dataset, identifiers):
        result = original(dataset, identifiers)
        stopping.append(pool.submit(stop))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with factory() as reader:
                if reader.scalar(select(ParseSession.status)) == 'PAUSED':
                    break
            time.sleep(0.005)
        else:
            pytest.fail('stop must publish PAUSED before waiting for the in-flight send')
        return result
    remote.submit_parse = submit
    bind_remote(monkeypatch, remote)
    with factory() as db:
        policy = ParsePolicy(instance_id='rf', dataset_ids=['a'])
        db.add(policy); db.commit()
        run, sessions = start_sessions(db, policy, ['a']); db.commit()
        process_run(db, run, settings)
        assert sum(len(batch) for _, batch in remote.submissions) == 10
        db.refresh(sessions[0])
        assert sessions[0].status == 'PAUSED'
    for future in stopping:
        future.result(timeout=5)
    pool.shutdown()


def test_unready_local_document_does_not_block_independent_remote_parse(store, monkeypatch):
    from app.models import Document
    from app.parsing import start_sessions
    settings, factory = store
    remote = Remote(docs={'a': [doc('not-ready')]})
    bind_remote(monkeypatch, remote)
    with factory() as db:
        db.add(Document(instance_id='rf', dataset_id='a', document_id='not-ready', ready_to_parse=False))
        policy = ParsePolicy(instance_id='rf', dataset_ids=['a'])
        db.add(policy); db.commit()
        run, sessions = start_sessions(db, policy, ['a']); db.commit()
        process_run(db, run, settings)
        assert sessions[0].status == 'DRAINING' and sessions[0].error is None
        assert remote.submissions == [('a', ['not-ready'])]


def test_unknown_unrelated_library_does_not_interrupt_good_library(store, monkeypatch):
    from app.parsing import start_sessions
    settings, factory = store
    remote = Remote(docs={'a': [doc('good')], 'b': [doc('unknown', 'b', 'UNKNOWN')]})
    bind_remote(monkeypatch, remote)
    with factory() as db:
        policy = ParsePolicy(instance_id='rf', dataset_ids=['a', 'b'])
        db.add(policy); db.commit()
        _, sessions = start_sessions(db, policy, ['a', 'b']); db.commit()
        rounds = list(db.scalars(select(Run).where(Run.kind == 'PARSE_ROUND')))
        assert len(rounds) == 2
        for run in rounds:
            process_run(db, run, settings)
        assert remote.submissions == [('a', ['good'])]
        assert sessions[0].status == 'DRAINING' and sessions[1].status == 'COMPLETED'
        assert sessions[1].error is None


def test_running_session_keeps_original_limits_after_template_edit(store, monkeypatch):
    from app.parsing import poll_sessions, start_sessions
    settings, factory = store
    remote = Remote(docs={'a': [doc(str(index)) for index in range(5)]})
    bind_remote(monkeypatch, remote)
    with factory() as db:
        policy = ParsePolicy(instance_id='rf', dataset_ids=['a'], interval_minutes=7, running_threshold=20, round_limit=1)
        db.add(policy); db.commit()
        first, sessions = start_sessions(db, policy, ['a']); db.commit()
        process_run(db, first, settings)
        policy.interval_minutes, policy.round_limit = 60, 5
        db.commit()
        schedule_due(db, now() + timedelta(minutes=8))
        second = db.get(Run, sessions[0].last_run_id)
        assert second.id != first.id
        assert second.config_snapshot['round_limit'] == 1
        assert second.config_snapshot['interval_minutes'] == 7


def test_upstream_metadata_uncertainty_does_not_block_parse_session(store, monkeypatch):
    from app.parsing import start_sessions
    settings, factory = store
    remote = Remote(docs={'a': [doc('waiting')]})
    bind_remote(monkeypatch, remote)
    with factory() as db:
        upstream = Run(kind='WORKFLOW', instance_id='rf', status='NEEDS_REVIEW')
        db.add(upstream); db.flush()
        db.add(Operation(run_id=upstream.id, step='metadata', dataset_id='a', status='UNKNOWN', sent_at=now()))
        policy = ParsePolicy(instance_id='rf', dataset_ids=['a'])
        db.add(policy); db.commit()
        run, sessions = start_sessions(db, policy, ['a']); db.commit()
        process_run(db, run, settings)
        assert sessions[0].status == 'DRAINING' and sessions[0].error is None
        assert remote.submissions == [('a', ['waiting'])]


def test_new_generation_survives_old_empty_round_completion(store):
    from app.parsing import finish_round, start_sessions
    _, factory = store
    with factory() as db:
        policy = ParsePolicy(instance_id='rf', dataset_ids=['a'])
        db.add(policy); db.commit()
        old, sessions = start_sessions(db, policy, ['a']); db.commit()
        _, new_sessions = start_sessions(db, policy, ['a']); db.commit()
        old.status = 'SKIPPED'
        old.result = {'round_summary': {'blocked_reason': 'NO_CANDIDATES', 'dataset_stats': {
            'a': {'unstarted_count': 0, 'load_count': 0, 'failed_count': 0}}}}
        db.commit()
        finish_round(db, old)
        assert new_sessions[0].generation == 2 and sessions[0].status == 'ACTIVE'
        schedule_due(db, now() + timedelta(seconds=1))
        assert sessions[0].last_run_id != old.id


def test_failed_remote_terminal_state_completes_session_with_errors(store, monkeypatch):
    from app.parsing import start_sessions
    settings, factory = store
    bind_remote(monkeypatch, Remote(docs={'a': [doc('failed', status='FAIL')]}))
    with factory() as db:
        policy = ParsePolicy(instance_id='rf', dataset_ids=['a'])
        db.add(policy); db.commit()
        run, sessions = start_sessions(db, policy, ['a']); db.commit()
        process_run(db, run, settings)
        assert sessions[0].status == 'COMPLETED_WITH_ERRORS' and sessions[0].next_due_at is None


def test_empty_file_workflow_does_not_create_readiness_or_session(store, monkeypatch):
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    with factory() as db:
        run = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={
            'steps': ['parse_ready'], 'source': {'type': 'local_files'}, 'dataset_ids': ['a']},
            input_snapshot={'file_ids': []})
        db.add(run); db.commit()
        process_run(db, run, settings)
        assert db.get(ParsePolicy, 'rf') is None
        assert list(db.scalars(select(Run).where(Run.kind == 'PARSE_ROUND'))) == []


def test_directory_import_readiness_wakes_its_workflow_scope(store, monkeypatch):
    from app.models import Document, File
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    with factory() as db:
        file = File(instance_id='rf', original_name='one.txt', upload_name='one.txt', receive_status='RECEIVED')
        db.add(file); db.flush()
        db.add(Document(instance_id='rf', dataset_id='a', document_id='one', file_id=file.id))
        run = Run(kind='IMPORT', instance_id='rf', config_snapshot={
            'steps': ['parse_ready'], 'source': {'type': 'local_files'}, 'dataset_ids': ['a']},
            input_snapshot={'file_ids': [file.id]})
        db.add(run); db.flush()
        file.import_run_id = run.id
        db.commit()
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED'
        assert db.get(ParsePolicy, 'rf') is not None
        rounds = list(db.scalars(select(Run).where(Run.kind == 'PARSE_ROUND')))
        assert len(rounds) == 1 and rounds[0].config_snapshot['dataset_ids'] == ['a']


def test_stop_waits_for_inflight_batch_before_returning(store, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
    import threading
    from app.parsing import start_sessions, stop_sessions
    settings, factory = store
    entered, release = threading.Event(), threading.Event()
    remote = Remote(docs={'a': [doc('one')]})
    original = remote.submit_parse
    def submit(dataset, identifiers):
        entered.set()
        assert release.wait(5)
        return original(dataset, identifiers)
    remote.submit_parse = submit
    bind_remote(monkeypatch, remote)
    with factory() as db:
        policy = ParsePolicy(instance_id='rf', dataset_ids=['a'])
        db.add(policy); db.commit()
        run, _ = start_sessions(db, policy, ['a']); db.commit()
        identifier = run.id
    def execute():
        with factory() as db:
            process_run(db, db.get(Run, identifier), settings)
    def stop():
        with factory() as db:
            stop_sessions(db, 'rf'); db.commit()
    with ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(execute)
        assert entered.wait(5)
        stopping = pool.submit(stop)
        try:
            with pytest.raises(FutureTimeout):
                stopping.result(timeout=0.2)
        finally:
            release.set()
        running.result(timeout=5)
        stopping.result(timeout=5)


def test_unready_local_document_is_submitted_and_tracked_with_ready_neighbor(store, monkeypatch):
    from app.models import Document
    from app.parsing import start_sessions
    from app.worker import observe_active_parse
    settings, factory = store
    remote = Remote(docs={'a': [doc('ready'), doc('unready')]})
    bind_remote(monkeypatch, remote)
    with factory() as db:
        db.add(Document(instance_id='rf', dataset_id='a', document_id='unready', ready_to_parse=False))
        policy = ParsePolicy(instance_id='rf', dataset_ids=['a'])
        db.add(policy); db.commit()
        run, sessions = start_sessions(db, policy, ['a']); db.commit()
        process_run(db, run, settings)
        assert sessions[0].status == 'DRAINING'
        assert remote.submissions == [('a', ['ready', 'unready'])]
        accepted = db.scalar(select(Operation).where(Operation.step == 'parse', Operation.document_id == 'ready'))
        assert accepted.status == 'RUNNING'
        remote.docs['a'][0] = doc('ready', status='DONE')
        observe_active_parse(db, settings)
        assert accepted.status == 'SUCCEEDED'


def test_metadata_sql_new_readiness_wakes_after_automatic_finish(store, monkeypatch):
    from test_metadata import MetadataRemote, preview_run
    from app.models import ParseSession
    settings, factory = store
    remote = MetadataRemote(metadata={})
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = preview_run(db, [{'id': 'one', 'value': 0}])
        run.config_snapshot = {**run.config_snapshot, 'steps': ['metadata', 'parse_ready'],
                               'execution_mode': 'automatic', 'source': {'type': 'metadata_sql'}}
        db.commit()
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED'
        ready = db.scalar(select(Operation).where(Operation.run_id == run.id, Operation.step == 'parse_ready'))
        assert ready.status == 'SUCCEEDED'
        session = db.scalar(select(ParseSession))
        assert session.dataset_id == 'a' and db.get(Run, session.last_run_id).kind == 'PARSE_ROUND'
