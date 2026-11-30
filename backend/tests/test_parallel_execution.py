import threading
from contextlib import contextmanager
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select

from app.models import Document, File, Operation, Run, now
from test_worker import Remote, bind_remote, doc, store


class TwoFiles:
    def map_files(self, action, identifiers):
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(action, identifiers))


def test_resource_locks_wait_without_skipping_work(store):
    from app.db import advisory_locks
    _, factory = store
    attempted, entered = threading.Event(), threading.Event()

    def other():
        attempted.set()
        with advisory_locks(factory.kw['bind'], ['b', 'a'], wait=True) as (locked, _):
            assert locked
            entered.set()

    with advisory_locks(factory.kw['bind'], ['a', 'b'], wait=True) as (locked, _):
        assert locked
        thread = threading.Thread(target=other)
        thread.start()
        assert attempted.wait(2)
        assert not entered.is_set()
    thread.join(3)
    assert entered.is_set() and not thread.is_alive()


def test_parallel_children_have_independent_sessions_clients_and_retry_scope(store, monkeypatch):
    from app.concurrency import parallel_items
    settings, factory = store
    clients, sessions = [], []
    barrier = threading.Barrier(2)

    class Client:
        closed = False
        def close(self):
            self.closed = True

    def client_for(*_):
        client = Client()
        clients.append(client)
        return client

    monkeypatch.setattr('app.executor.client_for', client_for)
    with factory() as db:
        run = Run(kind='WORKFLOW', instance_id='rf')
        db.add(run); db.commit()
        db.info.update(execution_pool=TwoFiles(), retry_scope={'ids': {'chosen'}}, action_guard=lambda: True)
        def action(child, owner, identifier, remote):
            assert child is not db and owner.id == run.id
            assert 'execution_pool' not in child.info
            assert child.info['retry_scope'] == {'ids': {'chosen'}}
            child.info['retry_scope']['ids'].add(identifier)
            sessions.append(child)
            barrier.wait(3)
            return identifier
        assert parallel_items(db, run, settings, ['a', 'b'], action) == ['a', 'b']
        assert db.info['retry_scope'] == {'ids': {'chosen'}}
    assert len({id(session) for session in sessions}) == 2
    assert len(clients) == 2 and all(client.closed for client in clients)


def test_parallel_downloads_share_one_frozen_batch_and_finish_original_run(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    barrier = threading.Barrier(2)

    def download(url, destination, settings):
        barrier.wait(3)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b'body')
        return {'size_bytes': 4, 'checksum': 'verified'}

    monkeypatch.setattr('app.executor.download_file', download)
    with factory() as db:
        files = [File(id=name, instance_id='rf', original_name=name + '.txt', upload_name=name + '.txt',
                      source_url='https://test.example/' + name) for name in ['a', 'b']]
        run = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={'name': 'parallel',
            'steps': ['download'], 'source': {'type': 'local_files'}}, input_snapshot={'file_ids': ['a', 'b']})
        db.add_all([run, *files]); db.commit()
        db.info['execution_pool'] = TwoFiles()
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED', run.error
        saved = list(db.scalars(select(File)))
        assert all(file.receive_status == 'RECEIVED' for file in saved)
        assert len({file.local_path.rsplit('/', 1)[0] for file in saved}) == 1
        assert len(list(db.scalars(select(Run)))) == 1
        assert all(op.status == 'SUCCEEDED' for op in db.scalars(select(Operation)))


def test_unresolved_mapping_reservation_follows_remote_file_alias(store):
    from app.automation import settle_previous_writes
    from app.core import AppError
    import pytest
    _, factory = store
    remote = Remote(files=[{'id': 'shared', 'name': 'same.txt', 'association_verified': True, 'associations': []}])
    with factory() as db:
        first = Run(kind='WORKFLOW', instance_id='rf', status='FAILED')
        second = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={'execution_mode': 'automatic'})
        files = [File(id=name, instance_id='rf', original_name='same.txt', upload_name='same.txt',
                      remote_file_id='shared', folder_id='folder') for name in ['first', 'alias']]
        db.add_all([first, second, *files]); db.flush()
        prior = Operation(run_id=first.id, file_id='first', step='map', status='FAILED', sent_at=now(),
                          result={'write_uncertain': True}, input_data={'dataset_ids': ['a']})
        db.add(prior); db.commit()
        with pytest.raises(AppError) as failure:
            settle_previous_writes(db, second, remote, 'map', file=files[1])
        assert failure.value.code == 'PREVIOUS_WRITE_UNRESOLVED'
        assert not remote.conversions


@pytest.mark.parametrize('linked', [True, False])
def test_parse_waits_for_document_lock_without_requiring_local_ready_flag(store, linked):
    from app.concurrency import resource_locks
    from app.executor import perform_round
    _, factory = store
    listed, finished = threading.Event(), threading.Event()
    remote = Remote(docs={'a': [doc('one')]})
    original = remote.iter_documents
    def documents(dataset):
        yield from original(dataset)
        listed.set()
    remote.iter_documents = documents
    with factory() as db:
        file = File(id='body', instance_id='rf', original_name='one.txt', upload_name='one.txt')
        db.add(file); db.flush()
        document = Document(instance_id='rf', dataset_id='a', document_id='one', file_id=file.id if linked else None, ready_to_parse=True)
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={'dataset_ids': ['a']})
        db.add_all([document, run]); db.commit()
        run_id = run.id
        def parse():
            try:
                with factory() as child:
                    perform_round(child, child.get(Run, run_id), remote)
            finally:
                finished.set()
        with resource_locks(db, ['document:rf:a:one']):
            thread = threading.Thread(target=parse)
            thread.start()
            assert listed.wait(3)
            assert not finished.wait(0.2), 'parse must wait while this document is being updated'
            document.ready_to_parse = False
            db.commit()
        thread.join(4)
    assert finished.is_set() and not thread.is_alive()
    assert remote.submissions == [('a', ['one'])]


def test_lost_resource_lock_stops_write_guard_and_restores_outer_guard(store, monkeypatch):
    import pytest
    from app.concurrency import resource_locks
    from app.core import AppError
    from app.executor import check_guard
    _, factory = store
    class Connection:
        closed = False
        invalidated = False
        def execute(self, *_):
            return None
        def commit(self):
            pass
    connection = Connection()
    @contextmanager
    def locked(*args, **kwargs):
        yield True, connection
    monkeypatch.setattr('app.concurrency.advisory_locks', locked)
    with factory() as db:
        outer = lambda: True
        db.info['action_guard'] = outer
        with resource_locks(db, ['resource']):
            check_guard(db)
            connection.invalidated = True
            with pytest.raises(AppError, match='锁连接'):
                check_guard(db)
        assert db.info['action_guard'] is outer


def test_parse_ready_no_longer_depends_on_newer_metadata_result(store):
    from app.executor import parse_ready_step
    _, factory = store
    with factory() as db:
        file = File(id='body', instance_id='rf', original_name='one.txt', upload_name='one.txt')
        db.add(file); db.flush()
        document = Document(instance_id='rf', dataset_id='a', document_id='one', file_id=file.id, ready_to_parse=False)
        owner = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={'steps': ['metadata', 'parse_ready']})
        newer = Run(kind='WORKFLOW', instance_id='rf')
        db.add_all([document, owner, newer]); db.flush()
        first = Operation(run_id=owner.id, file_id=file.id, document_ref_id=document.id, step='metadata',
                          status='SUCCEEDED', created_at=now() - timedelta(minutes=1), confirmed_at=now() - timedelta(seconds=30))
        later = Operation(run_id=newer.id, file_id=file.id, document_ref_id=document.id, step='metadata',
                          status='FAILED', created_at=now())
        db.add_all([first, later]); db.commit()
        parse_ready_step(db, owner, [file], Remote())
        assert document.ready_to_parse


def test_queued_metadata_history_does_not_control_readiness(store):
    from app.executor import parse_ready_step
    _, factory = store
    with factory() as db:
        file = File(id='body', instance_id='rf', original_name='one.txt', upload_name='one.txt')
        db.add(file); db.flush()
        document = Document(instance_id='rf', dataset_id='a', document_id='one', file_id=file.id, ready_to_parse=False)
        owner = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={'steps': ['metadata', 'parse_ready']})
        older_queue = Run(kind='WORKFLOW', instance_id='rf')
        db.add_all([document, owner, older_queue]); db.flush()
        success = Operation(run_id=owner.id, file_id=file.id, document_ref_id=document.id, step='metadata',
                            status='SUCCEEDED', sent_at=now() - timedelta(seconds=10))
        failed_later = Operation(run_id=older_queue.id, file_id=file.id, document_ref_id=document.id, step='metadata',
            status='FAILED', created_at=now() - timedelta(minutes=5), result={'eligibility_revoked_at': now().isoformat()})
        db.add_all([success, failed_later]); db.commit()
        parse_ready_step(db, owner, [file], Remote())
        assert document.ready_to_parse


def test_pending_metadata_does_not_prevent_parse(store):
    from app.executor import perform_round
    _, factory = store
    remote = Remote(docs={'a': [doc('one')]})
    with factory() as db:
        document = Document(instance_id='rf', dataset_id='a', document_id='one', ready_to_parse=True)
        owner = Run(kind='WORKFLOW', instance_id='rf')
        parser = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={'dataset_ids': ['a']})
        db.add_all([document, owner, parser]); db.flush()
        db.add(Operation(run_id=owner.id, document_ref_id=document.id, step='metadata', status='PENDING'))
        db.commit()
        perform_round(db, parser, remote)
        assert remote.submissions == [('a', ['one'])]


def test_failed_mapping_does_not_block_unregistered_parse(store):
    from app.executor import perform_round
    _, factory = store
    remote = Remote(docs={'a': [doc('not-yet-associated')]})
    with factory() as db:
        writer = Run(kind='WORKFLOW', instance_id='rf', status='FAILED', config_snapshot={'dataset_ids': ['a']})
        parser = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={'dataset_ids': ['a']})
        db.add_all([writer, parser]); db.flush()
        db.add(Operation(run_id=writer.id, step='map', status='FAILED', sent_at=now(), result={'write_uncertain': True}))
        db.commit()
        perform_round(db, parser, remote)
        assert remote.submissions == [('a', ['not-yet-associated'])]
        assert parser.result['round_summary']['blocked_reason'] is None


def test_association_binding_keeps_existing_history_document_attached(store):
    from app.executor import save_associations
    _, factory = store
    remote = Remote(docs={'a': [doc('one')]})
    with factory() as db:
        file = File(id='body', instance_id='rf', original_name='one.txt', upload_name='one.txt')
        db.add(file); db.flush()
        document = Document(instance_id='rf', dataset_id='a', document_id='one', ready_to_parse=True)
        run = Run(kind='WORKFLOW', instance_id='rf')
        db.add_all([document, run]); db.commit()
        save_associations(db, run, file, remote, {'associations': [{'dataset_id': 'a', 'document_id': 'one'}]})
        assert document.file_id == file.id
        assert not document.ready_to_parse


def test_parse_submits_document_created_while_waiting_for_its_lock(store):
    from app.concurrency import resource_locks
    from app.executor import perform_round
    _, factory = store
    listed, finished = threading.Event(), threading.Event()
    remote = Remote(docs={'a': [doc('one')]})
    original = remote.iter_documents
    def documents(dataset):
        yield from original(dataset)
        listed.set()
    remote.iter_documents = documents
    with factory() as db:
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={'dataset_ids': ['a']})
        db.add(run); db.commit()
        run_id = run.id
        def parse():
            try:
                with factory() as child:
                    perform_round(child, child.get(Run, run_id), remote)
            finally:
                finished.set()
        with resource_locks(db, ['document:rf:a:one']):
            thread = threading.Thread(target=parse)
            thread.start()
            assert listed.wait(3) and not finished.wait(0.2)
            db.add(Document(instance_id='rf', dataset_id='a', document_id='one', ready_to_parse=False))
            db.commit()
        thread.join(4)
    assert finished.is_set() and not thread.is_alive()
    assert remote.submissions == [('a', ['one'])]


def test_parse_rechecks_active_operation_after_waiting_for_document_lock(store):
    from app.concurrency import resource_locks
    from app.executor import perform_round
    _, factory = store
    listed, finished = threading.Event(), threading.Event()
    remote = Remote(docs={'a': [doc('one')]})
    original = remote.iter_documents

    def documents(dataset):
        yield from original(dataset)
        listed.set()

    remote.iter_documents = documents
    with factory() as db:
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={'dataset_ids': ['a']})
        db.add(run); db.commit()
        run_id = run.id

        def parse():
            try:
                with factory() as child:
                    perform_round(child, child.get(Run, run_id), remote)
            finally:
                finished.set()

        with resource_locks(db, ['document:rf:a:one']):
            thread = threading.Thread(target=parse)
            thread.start()
            assert listed.wait(3) and not finished.wait(0.2)
            owner = Run(kind='PARSE_ROUND', instance_id='rf', status='RUNNING')
            local = Document(instance_id='rf', dataset_id='a', document_id='one')
            db.add_all([owner, local]); db.flush()
            db.add(Operation(run_id=owner.id, document_ref_id=local.id, dataset_id='a',
                             document_id='one', step='parse', status='RUNNING'))
            db.commit()
        thread.join(4)
    assert finished.is_set() and not thread.is_alive()
    assert not remote.submissions
