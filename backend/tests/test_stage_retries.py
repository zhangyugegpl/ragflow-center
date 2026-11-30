from collections import Counter
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core import AppError, as_utc
from app.models import File, Operation, Run, now
from test_worker import Remote, bind_remote, doc, store


def staged_run(db, settings, *, limit=2, steps=None, count=2):
    files = [File(id=f'body-{i}', instance_id='rf', original_name=f'body-{i}.txt',
                  upload_name=f'body-{i}.txt', source_url=f'https://files.example.test/{i}')
             for i in range(count)]
    run = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={
        'execution_mode': 'automatic', 'stage_retry_limit': limit,
        'source': {'type': 'local_files'}, 'steps': steps or ['download', 'upload'],
        'folder': {'mode': 'existing', 'folder_id': 'folder', 'filename_unique': True},
        'dataset_ids': ['a']}, input_snapshot={'file_ids': [item.id for item in files]})
    db.add_all([*files, run]); db.commit()
    return files, run


def test_stage_retries_keep_failed_inputs_and_never_repeat_successful_downloads(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote, calls = Remote(), Counter()
    def download(url, path, _settings):
        calls[url] += 1
        if url.endswith('/0') and calls[url] == 1:
            raise ConnectionError('temporary connection loss')
        path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(b'body')
        return {'size_bytes': 4, 'checksum': 'digest'}
    monkeypatch.setattr('app.executor.download_file', download)
    bind_remote(monkeypatch, remote)
    with factory() as db:
        files, run = staged_run(db, settings)
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED', run.error
        assert list(calls.values()) == [2, 1]
        assert len(remote.uploads) == 2
        assert run.result['stage_inputs']['download']['file_ids'] == [item.id for item in files]
        attempts = db.scalars(select(Operation).where(Operation.run_id == run.id, Operation.step == 'download')).all()
        assert len(attempts) == 3
        previous = next(item for item in attempts if item.file_id == files[0].id and item.attempt == 1)
        assert previous.result['superseded_by']
        assert run.result['retry_summary']['recovered'] == 1
        assert run.notification_cycle == 1
        assert len(db.scalars(select(Run)).all()) == 1


@pytest.mark.parametrize('limit,want', [(0, 1), (2, 3), (5, 6)])
def test_stage_retry_budget_is_extra_attempts_per_file(store, monkeypatch, limit, want):
    from app.executor import process_run
    settings, factory = store
    calls = Counter()
    def unavailable(url, *_):
        calls[url] += 1
        raise ConnectionError('temporary service outage')
    monkeypatch.setattr('app.executor.download_file', unavailable)
    bind_remote(monkeypatch, Remote())
    with factory() as db:
        _, run = staged_run(db, settings, limit=limit, steps=['download'])
        process_run(db, run, settings)
        assert run.status == 'FAILED'
        assert sorted(calls.values()) == [want, want]
        active = [op for op in db.scalars(select(Operation)) if not op.result.get('superseded_by')]
        assert len(active) == 2
        assert all(op.result['stage_retry']['used'] == limit for op in active)
        assert len(db.scalars(select(Operation)).all()) == want * 2


def test_uncertain_upload_uses_only_budgeted_readbacks_without_nested_recovery(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    writes, reads = [], []
    remote = Remote()
    def upload(*args):
        writes.append(args)
        raise TimeoutError('response lost')
    def missing(folder):
        reads.append(folder)
        return iter(())
    remote.upload, remote.iter_files = upload, missing
    bind_remote(monkeypatch, remote)
    with factory() as db:
        files, run = staged_run(db, settings, steps=['upload'], count=1)
        settings.data_dir.joinpath('body.txt').write_bytes(b'body')
        files[0].local_path, files[0].size_bytes, files[0].receive_status = 'body.txt', 4, 'RECEIVED'
        db.commit(); process_run(db, run, settings)
        assert run.status == 'FAILED'
        assert len(writes) == 1 and len(reads) == 2
        active = next(op for op in db.scalars(select(Operation)) if not op.result.get('superseded_by'))
        assert active.status == 'FAILED' and active.sent_at
        assert active.result['write_uncertain'] is True
        assert active.result['stage_retry']['used'] == 2
        assert active.result['stage_retry']['reads'] == 2
        assert active.result['stage_retry']['writes'] == 1


def test_explicit_authentication_failure_is_not_retried(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    calls = []
    def denied(*args):
        calls.append(args)
        raise AppError('DOWNLOAD_HTTP_ERROR', 'HTTP 403', 502, http_status=403, request_rejected=True)
    monkeypatch.setattr('app.executor.download_file', denied)
    bind_remote(monkeypatch, Remote())
    with factory() as db:
        _, run = staged_run(db, settings, steps=['download'], count=1)
        process_run(db, run, settings)
        assert run.status == 'FAILED' and len(calls) == 1
        op = db.scalars(select(Operation)).one()
        assert op.error['http_status'] == 403
        assert op.result['stage_retry']['used'] == 0


def test_retry_after_persists_wait_and_continues_same_run_only_when_due(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    calls = []
    def limited(url, path, _settings):
        calls.append(url)
        if len(calls) == 1:
            raise AppError('DOWNLOAD_HTTP_ERROR', 'HTTP 429', 502,
                           http_status=429, retry_after='120', request_rejected=True)
        path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(b'body')
        return {'size_bytes': 4, 'checksum': 'digest'}
    monkeypatch.setattr('app.executor.download_file', limited)
    bind_remote(monkeypatch, Remote())
    with factory() as db:
        _, run = staged_run(db, settings, steps=['download'], count=1)
        process_run(db, run, settings)
        assert run.status == 'RUNNING' and run.finished_at is None
        assert as_utc(__import__('datetime').datetime.fromisoformat(run.result['stage_retry']['next_attempt_at'])) > now()
        process_run(db, run, settings)
        assert len(calls) == 1
        state = {**run.result['stage_retry'], 'next_attempt_at': (now() - timedelta(seconds=1)).isoformat()}
        run.result = {**run.result, 'stage_retry': state}
        for op in db.scalars(select(Operation)):
            retry = op.result.get('stage_retry', {})
            if retry.get('next_attempt_at'):
                op.result = {**op.result, 'stage_retry': {**retry, 'next_attempt_at': state['next_attempt_at']}}
        db.commit(); process_run(db, run, settings)
        assert run.status == 'SUCCEEDED' and len(calls) == 2
        assert run.notification_cycle == 1
        assert len(db.scalars(select(Run)).all()) == 1


def test_partial_mapping_is_only_read_back_and_successful_document_can_continue(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote(docs={'a': [doc('mapped')]}, files=[{'id': 'remote-body', 'name': 'body.txt',
        'association_verified': True, 'associations': []}])
    def convert(file_id, datasets, *_):
        remote.conversions.append((file_id, datasets))
        remote.remote_files[0]['associations'] = [{'dataset_id': 'a', 'document_id': 'mapped'}]
        return [{'file_id': file_id, 'kb_id': 'a', 'document_id': 'mapped'}]
    remote.convert = convert
    bind_remote(monkeypatch, remote)
    with factory() as db:
        files, run = staged_run(db, settings, steps=['map', 'parse_ready'], count=1)
        files[0].remote_file_id, files[0].folder_id = 'remote-body', 'folder'
        run.config_snapshot = {**run.config_snapshot, 'dataset_ids': ['a', 'b']}
        db.commit(); process_run(db, run, settings)
        assert run.status == 'PARTIAL_FAILED'
        assert len(remote.conversions) == 1
        root = next(op for op in db.scalars(select(Operation).where(Operation.step == 'map'))
                    if op.document_ref_id is None and not op.result.get('superseded_by'))
        assert root.status == 'FAILED' and root.result['write_uncertain'] is True
        from app.models import Document
        assert db.scalars(select(Document)).one().ready_to_parse is True


def test_manual_retry_creates_auditable_attempt_and_keeps_original_input(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    def downloaded(url, path, _settings):
        path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(b'body')
        return {'size_bytes': 4, 'checksum': 'digest'}
    monkeypatch.setattr('app.executor.download_file', downloaded)
    with factory() as db:
        files, run = staged_run(db, settings, steps=['download'], count=1)
        previous = Operation(run_id=run.id, file_id=files[0].id, step='download', status='FAILED',
                             error={'code': 'OPERATION_FAILED', 'message': 'old failure'})
        db.add(previous); db.flush()
        window = {'start_at': '2026-01-01T00:00:00+00:00', 'end_at': '2026-01-02T00:00:00+00:00'}
        run.input_snapshot = {**run.input_snapshot, 'retry_operation_ids': [previous.id],
                              'incremental_window': window, 'stage_retry_limit': 0}
        run.notification_cycle = 2
        db.commit(); process_run(db, run, settings)
        assert run.status == 'SUCCEEDED', run.error
        assert previous.status == 'FAILED' and previous.result['superseded_by']
        current = db.get(Operation, previous.result['superseded_by'])
        assert current.status == 'SUCCEEDED' and current.attempt == 2
        assert current.result['stage_retry']['used'] == 0
        assert run.input_snapshot['incremental_window'] == window
        assert run.notification_cycle == 2


def test_worker_restart_continues_claimed_readback_without_resetting_budget(store, monkeypatch):
    from app import stage_retry
    from app.executor import process_run
    from app.worker import recover_interrupted
    settings, factory = store
    remote, writes, reads = Remote(), [], []
    def lost(*args):
        writes.append(args)
        raise TimeoutError('lost')
    def missing(folder):
        reads.append(folder)
        return iter(())
    remote.upload, remote.iter_files = lost, missing
    bind_remote(monkeypatch, remote)
    original = stage_retry.claim_retry
    def crash_after_claim(*args):
        attempt = original(*args)
        if attempt is not None:
            raise KeyboardInterrupt('worker stopped after durable budget claim')
        return attempt
    with factory() as db:
        files, run = staged_run(db, settings, steps=['upload'], count=1)
        settings.data_dir.joinpath('body.txt').write_bytes(b'body')
        files[0].local_path, files[0].size_bytes, files[0].receive_status = 'body.txt', 4, 'RECEIVED'
        db.commit(); identifier = run.id
        monkeypatch.setattr(stage_retry, 'claim_retry', crash_after_claim)
        with pytest.raises(KeyboardInterrupt):
            process_run(db, run, settings)
    monkeypatch.setattr(stage_retry, 'claim_retry', original)
    with factory() as db:
        recover_interrupted(db)
        run = db.get(Run, identifier)
        process_run(db, run, settings)
        assert run.status == 'FAILED'
        assert len(writes) == 1 and len(reads) == 2
        active = next(op for op in db.scalars(select(Operation)) if not op.result.get('superseded_by'))
        assert active.result['stage_retry']['used'] == 2
        assert len(db.scalars(select(Operation)).all()) == 3


def test_first_write_uses_real_upload_convert_receipts_for_exact_document(store, monkeypatch):
    from app.executor import process_run
    from app.models import Document
    settings, factory = store
    remote = Remote()
    remote.writes = []
    def upload(folder, files):
        remote.uploads.extend(files)
        remote.remote_files = [{'id': 'new-file', 'name': files[0][0], 'size_bytes': 4,
                                'association_verified': True, 'associations': []}]
        return [{'id': 'new-file', 'name': files[0][0], 'size_bytes': 4}]
    def convert(file_id, datasets, *_):
        remote.remote_files[0]['associations'] = [{'dataset_id': 'a', 'document_id': 'new-doc'}]
        remote.docs['a'] = [doc('new-doc')]
        return [{'file_id': file_id, 'kb_id': 'a', 'document_id': 'new-doc'}]
    def initialize(dataset, document, values):
        remote.writes.append((dataset, document, dict(values)))
        return {'verified': True}
    remote.upload, remote.convert, remote.initialize_metadata = upload, convert, initialize
    remote.read_metadata = lambda *_: ({}, False)
    bind_remote(monkeypatch, remote)
    with factory() as db:
        files, run = staged_run(db, settings, steps=['upload', 'map', 'metadata', 'parse_ready'], count=1)
        settings.data_dir.joinpath('body.txt').write_bytes(b'body')
        files[0].local_path, files[0].size_bytes, files[0].receive_status = 'body.txt', 4, 'RECEIVED'
        files[0].metadata_values = {'number': 0}
        db.commit(); process_run(db, run, settings)
        assert run.status == 'SUCCEEDED', run.error
        metadata = db.scalars(select(Operation).where(Operation.step == 'metadata')).one()
        assert metadata.result['metadata_mode'] == 'initial'
        assert not metadata.result.get('force_authorized')
        assert remote.writes == [('a', 'new-doc', {'number': 0})]
        assert db.scalars(select(Document)).one().ready_to_parse is True


def test_managed_legacy_mode_cannot_bypass_a_previous_uncertain_upload(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = Remote()
    bind_remote(monkeypatch, remote)
    with factory() as db:
        files, run = staged_run(db, settings, steps=['upload'], count=1)
        run.config_snapshot = {key: value for key, value in run.config_snapshot.items() if key != 'execution_mode'}
        settings.data_dir.joinpath('body.txt').write_bytes(b'body')
        files[0].local_path, files[0].size_bytes, files[0].receive_status = 'body.txt', 4, 'RECEIVED'
        previous = Run(kind='WORKFLOW', instance_id='rf', status='FAILED',
                       config_snapshot={'execution_mode': 'automatic'})
        db.add(previous); db.flush()
        db.add(Operation(run_id=previous.id, file_id=files[0].id, step='upload', status='UNKNOWN',
                         sent_at=now(), input_data={'folder_id': 'folder'}, result={'write_uncertain': True}))
        db.commit(); process_run(db, run, settings)
        assert not remote.uploads
        assert run.status == 'FAILED'
        assert any((op.error or {}).get('code') == 'PREVIOUS_WRITE_UNRESOLVED'
                   for op in db.scalars(select(Operation).where(Operation.run_id == run.id)))


def test_managed_legacy_new_folder_has_this_runs_receipt_identity(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote, names = Remote(), []
    def lost(name):
        names.append(name)
        raise TimeoutError('creation response lost')
    remote.create_folder = lost
    remote.folders = lambda **_: {'items': [{'id': 'created', 'name': names[0]}], 'has_more': False}
    bind_remote(monkeypatch, remote)
    with factory() as db:
        files, run = staged_run(db, settings, steps=['upload'], count=1)
        run.config_snapshot = {key: value for key, value in run.config_snapshot.items() if key != 'execution_mode'}
        run.config_snapshot = {**run.config_snapshot, 'folder': {'mode': 'new', 'name': 'batch', 'filename_unique': True}}
        settings.data_dir.joinpath('body.txt').write_bytes(b'body')
        files[0].local_path, files[0].size_bytes, files[0].receive_status = 'body.txt', 4, 'RECEIVED'
        db.commit(); process_run(db, run, settings)
        assert run.id in names[0]
        assert len(names) == 1 and len(remote.uploads) == 1


@pytest.mark.parametrize('entry', ['finish', 'exception'])
def test_managed_legacy_technical_uncertainty_does_not_become_a_manual_decision(store, entry):
    from app.executor import finish_run, process_run
    settings, factory = store
    with factory() as db:
        run = Run(kind='WORKFLOW', instance_id='rf', status='RUNNING', config_snapshot={'stage_retry_limit': 0})
        db.add(run); db.flush()
        op = Operation(run_id=run.id, step='upload', status='UNKNOWN', sent_at=now(),
                       result={'write_uncertain': True}, error={'code': 'WRITE_RESULT_UNCONFIRMED', 'message': 'unknown'})
        db.add(op); db.commit()
        if entry == 'finish':
            finish_run(db, run)
        else:
            db.info['action_guard'] = lambda: False
            process_run(db, run, settings)
        assert run.status == 'FAILED'
        assert op.sent_at and op.result['write_uncertain'] is True


def test_dataset_readiness_read_failure_uses_the_same_stage_budget_once(store, monkeypatch):
    from app.executor import process_run
    from app.models import ParseWakeup
    settings, factory = store
    remote, reads = Remote(), []
    def datasets():
        reads.append(True)
        if len(reads) == 1:
            raise ConnectionError('temporary dataset visibility failure')
        return iter([{'id': 'a'}])
    remote.iter_datasets = datasets
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={'execution_mode': 'automatic',
                  'stage_retry_limit': 2, 'source': {'type': 'datasets'}, 'dataset_ids': ['a'], 'steps': ['parse_ready']})
        db.add(run); db.commit(); process_run(db, run, settings)
        assert run.status == 'SUCCEEDED', run.error
        ready = db.scalars(select(Operation).where(Operation.run_id == run.id,
                            Operation.step == 'parse_ready', Operation.status == 'SUCCEEDED')).one()
        assert ready.result['stage_retry']['used'] == 1 and reads == [True, True]
        assert len(db.scalars(select(ParseWakeup).where(ParseWakeup.run_id == run.id)).all()) == 1
