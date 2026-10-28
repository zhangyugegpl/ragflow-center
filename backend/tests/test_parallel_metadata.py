import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.concurrency import resource_locks
from app.core import AppError, as_utc
from app.models import Document, File, Operation, Run, now
from test_worker import store


class TwoJobs:
    def map_files(self, action, identifiers):
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(action, identifiers))


class MetadataState:
    def __init__(self, documents):
        self.values = {identifier: {'kept': 'old', 'number': 0} for identifier in documents}
        self.lock = threading.Lock()
        self.writes = []
        self.clients = []
        self.sessions = []
        self.on_write = lambda *_: None

    def client(self, session=None):
        state = self

        class Client:
            before_write = None
            closed = False

            def get_document(self, dataset, identifier):
                return {'document_id': identifier, 'dataset_id': dataset, 'parse_status': 'UNSTART'}

            def read_metadata(self, dataset, identifier):
                with state.lock:
                    return dict(state.values[identifier]), True

            def update_metadata(self, dataset, identifier, values):
                if self.before_write:
                    self.before_write()
                state.on_write(identifier, values)
                with state.lock:
                    state.writes.append((identifier, dict(values)))
                    state.values[identifier] = dict(values)

            def close(self):
                self.closed = True

        client = Client()
        self.clients.append(client)
        if session is not None:
            self.sessions.append(session)
        return client


def metadata_run(db, identifier, documents, value=1, version='2026-10-25T00:00:00+00:00'):
    run = Run(id=identifier, kind='METADATA', instance_id='rf', status='RUNNING',
              config_snapshot={'execution_mode': 'automatic'}, input_snapshot={'phase': 'execute'})
    db.add(run)
    db.flush()
    operations = []
    for document in documents:
        op = Operation(run_id=run.id, document_ref_id=document.id, dataset_id=document.dataset_id,
                       document_id=document.document_id, step='metadata', input_data={
                           'values': {'number': value}, 'metadata_source': 'same-source',
                           'source_version': version})
        db.add(op)
        operations.append(op)
    db.commit()
    return run, operations


def test_standalone_metadata_overlaps_different_documents_and_coalesces_duplicates(store, monkeypatch):
    from app.metadata import execute_metadata
    settings, factory = store
    state = MetadataState(['one', 'two'])
    barrier = threading.Barrier(2)
    state.on_write = lambda *_: barrier.wait(3)
    monkeypatch.setattr('app.executor.client_for', lambda db, *_: state.client(db))
    with factory() as db:
        documents = [Document(instance_id='rf', dataset_id='a', document_id=name, ready_to_parse=True)
                     for name in ['one', 'two']]
        db.add_all(documents)
        db.flush()
        run, owners = metadata_run(db, 'parallel-metadata', documents)
        duplicate = Operation(run_id=run.id, document_ref_id=documents[0].id, dataset_id='a',
                              document_id='one', step='metadata', input_data=owners[0].input_data,
                              result={'duplicate_of': owners[0].id})
        db.add(duplicate)
        db.commit()
        db.info['execution_pool'] = TwoJobs()

        execute_metadata(db, run, state.client(), settings)

        assert run.status == 'SUCCEEDED'
        assert sorted(identifier for identifier, _ in state.writes) == ['one', 'two']
        assert all(op.status == 'SUCCEEDED' for op in db.scalars(select(Operation)))
        assert db.get(Operation, duplicate.id).sent_at is None
        assert len({id(session) for session in state.sessions}) == 2
        assert all(session is not db for session in state.sessions)
        assert len(state.clients) == 3 and all(client.closed for client in state.clients[1:])


@pytest.mark.parametrize('older_second', [False, True])
def test_same_document_waits_then_refreshes_before_deduplication_or_version_check(store, older_second):
    from app.metadata import update_operation
    _, factory = store
    state = MetadataState(['one'])
    first_entered, release_first, second_attempted, second_entered = [threading.Event() for _ in range(4)]

    def write(identifier, values):
        if threading.current_thread().name == 'first-metadata':
            first_entered.set()
            assert release_first.wait(5)
        else:
            second_entered.set()
    state.on_write = write
    with factory() as db:
        target = Document(instance_id='rf', dataset_id='a', document_id='one', ready_to_parse=True,
                          metadata_source='same-source', metadata_version='2026-01-01T00:00:00+00:00')
        db.add(target)
        db.flush()
        _, first = metadata_run(db, 'first-metadata', [target], value=2, version='2026-10-25T00:00:00+00:00')
        _, second = metadata_run(db, 'second-metadata', [target], value=1 if older_second else 2,
                                 version='2026-10-24T00:00:00+00:00' if older_second else '2026-10-25T00:00:00+00:00')
        first_id, second_id = first[0].id, second[0].id
    errors = []

    def execute(identifier, attempted=None):
        try:
            with factory() as db:
                op = db.get(Operation, identifier)
                db.get(Document, op.document_ref_id)
                if attempted:
                    attempted.set()
                update_operation(db, op, state.client())
        except BaseException as error:
            errors.append(error)

    first_thread = threading.Thread(target=execute, name='first-metadata', args=(first_id,))
    second_thread = threading.Thread(target=execute, name='second-metadata', args=(second_id, second_attempted))
    first_thread.start()
    try:
        assert first_entered.wait(3)
        second_thread.start()
        assert second_attempted.wait(3)
        assert not second_entered.wait(0.2), 'Same-document writes must wait for the first receipt'
    finally:
        release_first.set()
        first_thread.join(5)
        if second_thread.ident:
            second_thread.join(5)
    assert not first_thread.is_alive() and not second_thread.is_alive() and not errors
    assert len(state.writes) == 1 and state.values['one']['number'] == 2
    with factory() as db:
        op = db.get(Operation, second_id)
        target = db.scalar(select(Document))
        assert target.metadata_version == '2026-10-25T00:00:00+00:00'
        assert op.sent_at is None
        if older_second:
            assert op.status == 'FAILED' and op.error['code'] == 'STALE_SOURCE_VERSION'
            assert target.ready_to_parse is False
        else:
            assert op.status == 'SUCCEEDED' and op.result['reason'] == 'METADATA_UNCHANGED'


def test_confirmation_waits_for_document_lock_before_revoking_eligibility(store):
    from app.metadata import confirm_metadata_preview
    _, factory = store
    attempted, finished = threading.Event(), threading.Event()
    errors = []
    with factory() as db:
        target = Document(instance_id='rf', dataset_id='a', document_id='one', ready_to_parse=True)
        db.add(target)
        db.flush()
        run, ops = metadata_run(db, 'confirm-metadata', [target])
        ops[0].result = {'valid': True}
        db.commit()
        run_id, target_id = run.id, target.id

    def confirm():
        try:
            with factory() as db:
                owner = db.get(Run, run_id)
                attempted.set()
                confirm_metadata_preview(db, owner)
                finished.set()
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=confirm)
    try:
        with factory() as holder:
            with resource_locks(holder, ['document:rf:a:one']):
                thread.start()
                assert attempted.wait(3)
                assert not finished.wait(0.2), 'Confirmation must share the parser document lock'
                with factory() as verify:
                    assert verify.get(Document, target_id).ready_to_parse is True
    finally:
        if thread.ident:
            thread.join(5)
    assert not thread.is_alive() and not errors and finished.is_set()
    with factory() as db:
        assert db.get(Document, target_id).ready_to_parse is False


def test_file_registration_commits_eligibility_revocation_under_document_lock(store):
    from app.metadata import file_metadata_step
    settings, factory = store
    state = MetadataState(['one'])
    attempted, finished = threading.Event(), threading.Event()
    errors = []
    with factory() as db:
        file = File(instance_id='rf', original_name='one.txt', upload_name='one.txt',
                    metadata_values={'number': 7}, source_version='2026-10-25')
        db.add(file)
        db.flush()
        target = Document(instance_id='rf', dataset_id='a', document_id='one',
                          file_id=file.id, ready_to_parse=True)
        run = Run(kind='WORKFLOW', instance_id='rf', status='RUNNING')
        db.add_all([target, run])
        db.commit()
        target_id, file_id, run_id = target.id, file.id, run.id

    def execute():
        try:
            with factory() as db:
                owner, item = db.get(Run, run_id), db.get(File, file_id)
                attempted.set()
                file_metadata_step(db, owner, [item], state.client(), settings)
                finished.set()
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=execute)
    try:
        with factory() as holder:
            with resource_locks(holder, ['document:rf:a:one']):
                thread.start()
                assert attempted.wait(3)
                assert not finished.wait(0.2)
                with factory() as verify:
                    assert verify.get(Document, target_id).ready_to_parse is True
    finally:
        if thread.ident:
            thread.join(5)
    assert not thread.is_alive() and not errors and finished.is_set()
    assert state.values['one'] == {'kept': 'old', 'number': 7}
    with factory() as db:
        assert db.scalar(select(Operation)).status == 'SUCCEEDED'
        assert db.get(Document, target_id).ready_to_parse is True


@pytest.mark.parametrize('reservation', ['unknown', 'sent_pending', 'duplicate'])
def test_unknown_or_duplicate_operation_never_independently_reads_or_replays(store, reservation):
    from app.metadata import update_operation
    _, factory = store

    class NoRequests:
        def __getattr__(self, name):
            pytest.fail(f'Existing reservation must not independently call {name}')

    with factory() as db:
        target = Document(instance_id='rf', dataset_id='a', document_id='one', ready_to_parse=False)
        db.add(target)
        db.flush()
        _, ops = metadata_run(db, 'reserved-metadata', [target])
        op = ops[0]
        if reservation == 'unknown':
            op.status, op.sent_at = 'UNKNOWN', now()
        elif reservation == 'sent_pending':
            op.sent_at = now()
        else:
            op.result = {'duplicate_of': 'owner'}
        db.commit()
        db.refresh(op)
        previous_status, previous_sent = op.status, op.sent_at

        update_operation(db, op, NoRequests())

        assert op.status == previous_status and op.sent_at == previous_sent
        assert db.get(Document, target.id).ready_to_parse is False
        assert 'eligibility_revoked_at' not in op.result


def test_queued_metadata_failed_after_newer_success_records_actual_revocation(store, monkeypatch):
    from app.metadata import update_operation
    _, factory = store
    created = datetime(2026, 10, 25, 12, tzinfo=timezone.utc)
    sent = created + timedelta(minutes=1)
    revoked = sent + timedelta(minutes=1)
    stamps = iter([revoked, revoked + timedelta(seconds=1)])
    monkeypatch.setattr('app.metadata.now', lambda: next(stamps))
    observed = []
    with factory() as db:
        target = Document(instance_id='rf', dataset_id='a', document_id='one', ready_to_parse=True)
        db.add(target)
        db.flush()
        _, queued = metadata_run(db, 'old-queued-metadata', [target])
        _, successful = metadata_run(db, 'new-successful-metadata', [target])
        queued = queued[0]
        queued.created_at = created
        queued.result = {'trace': 'preserved', 'write_uncertain': False, 'write_error': {'code': 'OLD'}}
        successful[0].status = 'SUCCEEDED'
        successful[0].sent_at = sent
        successful[0].confirmed_at = sent
        db.commit()

        class FailedPreflight:
            def get_document(self, *_):
                with factory() as verify:
                    current = verify.get(Operation, queued.id)
                    document = verify.get(Document, target.id)
                    observed.append((current.result.get('eligibility_revoked_at'), document.ready_to_parse))
                raise AppError('TARGET_NOT_FOUND', 'GET failed after eligibility revocation')

        update_operation(db, queued, FailedPreflight())

        assert queued.status == 'FAILED' and queued.error['code'] == 'TARGET_NOT_FOUND'
        assert queued.sent_at is None
        assert queued.result.get('eligibility_revoked_at') == (revoked + timedelta(seconds=1)).isoformat()
        assert as_utc(queued.created_at) < sent < datetime.fromisoformat(queued.result['eligibility_revoked_at'])
        assert observed == [((revoked + timedelta(seconds=1)).isoformat(), False)]
        assert queued.result['trace'] == 'preserved' and queued.result['write_uncertain'] is False
        assert queued.result['write_error'] == {'code': 'OLD'}
        assert db.get(Document, target.id, populate_existing=True).ready_to_parse is False


@pytest.mark.parametrize('entry', ['confirm', 'register'])
def test_confirmation_and_registration_refresh_revocation_time_without_replacing_results(store, monkeypatch, entry):
    from app.metadata import confirm_metadata_preview, register_file_metadata
    _, factory = store
    first = datetime(2026, 10, 25, 12, tzinfo=timezone.utc)
    stamps = iter([first, first + timedelta(seconds=1)])
    monkeypatch.setattr('app.metadata.now', lambda: next(stamps))
    with factory() as db:
        file = File(instance_id='rf', original_name='one.txt', upload_name='one.txt')
        db.add(file)
        db.flush()
        target = Document(instance_id='rf', dataset_id='a', document_id='one', file_id=file.id,
                          ready_to_parse=True)
        db.add(target)
        db.flush()
        run, operations = metadata_run(db, 'revoke-' + entry, [target])
        owner = operations[0]
        owner.file_id = file.id
        owner.result = {'valid': True, 'trace': 'preserved', 'write_uncertain': False}
        duplicate = Operation(run_id=run.id, document_ref_id=target.id, dataset_id='a', document_id='one',
                              step='metadata', result={'valid': True, 'duplicate_of': owner.id})
        db.add(duplicate)
        db.commit()
        for stamp in [first, first + timedelta(seconds=1)]:
            if entry == 'confirm':
                confirm_metadata_preview(db, run)
            else:
                with resource_locks(db, ['document:rf:a:one']):
                    register_file_metadata(db, run, file, documents=[target])
                    db.commit()
            db.refresh(owner)
            db.refresh(duplicate)
            assert owner.result == {'valid': True, 'trace': 'preserved', 'write_uncertain': False,
                                    'eligibility_revoked_at': stamp.isoformat()}
            assert 'eligibility_revoked_at' not in duplicate.result
            assert db.get(Document, target.id, populate_existing=True).ready_to_parse is False
