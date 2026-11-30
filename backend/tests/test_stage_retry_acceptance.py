"""Isolated coordinator acceptance: real persistence, synthetic SQL and remote services."""
from collections import Counter
from copy import deepcopy
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core import AppError
from app.models import Document, File, NotificationChannel, NotificationDelivery, NotificationTask, Operation, Run, now
from test_metadata import MetadataRemote
from test_run_watermark import FIRST, setup_run
from test_worker import Remote, bind_remote, doc, store


def source_row(identifier=1):
    return {'id': identifier, 'filename': f'{identifier}.txt',
            'url': f'https://files.example.test/{identifier}', 'updated': FIRST - timedelta(hours=1), 'value': 0}


def page_cursor(identifier=1):
    return {'updated_at': {'type': 'datetime', 'value': (FIRST - timedelta(hours=1)).isoformat()},
            'business_key': identifier}


def saved_workflow(db, *, metadata=False, datasets=None):
    workflow, run = setup_run(db)
    source = deepcopy(workflow.config['source'])
    if metadata:
        source['mapping']['metadata'] = {'number': 'value'}
    config = {**workflow.config, 'execution_mode': 'automatic', 'stage_retry_limit': 2, 'source': source}
    if metadata:
        config.update(steps=['download', 'upload', 'map', 'metadata', 'parse_ready'],
                      folder={'mode': 'existing', 'folder_id': 'folder', 'filename_unique': True},
                      dataset_ids=datasets or ['a'])
    workflow.config = config
    run.config_snapshot = deepcopy(config)
    db.commit()
    return workflow, run


def current_metadata(db, run):
    return [op for op in db.scalars(select(Operation).where(Operation.run_id == run.id, Operation.step == 'metadata'))
            if not op.result.get('superseded_by')]


def fake_download(_url, path, _settings):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'body')
    return {'size_bytes': 4, 'checksum': 'synthetic-body-digest'}


def install_metadata_remote(monkeypatch, remote):
    def upload(_folder, files):
        remote.uploads.extend(files)
        remote.remote_files = [{'id': 'uploaded', 'name': files[0][0], 'size_bytes': 4,
                                'association_verified': True, 'associations': []}]
        return [{'id': 'uploaded', 'name': files[0][0], 'size_bytes': 4}]

    def convert(identifier, datasets, *_):
        remote.conversions.append((identifier, list(datasets)))
        associations = [{'dataset_id': dataset, 'document_id': 'one' if dataset == 'a' else 'two'}
                        for dataset in datasets]
        remote.remote_files[0]['associations'] = associations
        return [{'file_id': identifier, 'kb_id': item['dataset_id'], 'document_id': item['document_id']}
                for item in associations]

    remote.upload, remote.convert = upload, convert
    bind_remote(monkeypatch, remote)
    monkeypatch.setattr('app.executor.download_file', fake_download)
    monkeypatch.setattr('app.integrations.sources.iter_source_rows',
                        lambda *_args, **_options: iter([([source_row()], page_cursor(), {})]))


def existing_file(db, workflow, settings, remote, datasets=('a',)):
    settings.data_dir.joinpath('existing.txt').write_bytes(b'body')
    file = File(instance_id='rf', workflow_id=workflow.id, business_key='1', original_name='1.txt',
                upload_name='1.txt', local_path='existing.txt', receive_status='RECEIVED', size_bytes=4,
                remote_file_id='uploaded', folder_id='folder')
    db.add(file); db.flush()
    documents = [Document(instance_id='rf', file_id=file.id, dataset_id=dataset,
                          document_id='one' if dataset == 'a' else 'two', ready_to_parse=False,
                          parse_status='UNSTART') for dataset in datasets]
    db.add_all(documents); db.commit()
    remote.remote_files = [{'id': 'uploaded', 'name': '1.txt', 'size_bytes': 4, 'association_verified': True,
                            'associations': [{'dataset_id': item.dataset_id, 'document_id': item.document_id}
                                             for item in documents]}]
    return file, documents


def test_sql_timeout_after_committed_page_recovers_same_window_cursor_and_watermark(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    calls = []

    def rows(_connection, _source, **options):
        calls.append(deepcopy(options))
        if len(calls) == 1:
            yield [source_row()], page_cursor(), {}
            raise AppError('SOURCE_TIMEOUT', 'synthetic query timed out', 504)
        assert options['cursor'] == page_cursor()

    monkeypatch.setattr('app.integrations.sources.iter_source_rows', rows)
    monkeypatch.setattr('app.executor.download_file', fake_download)
    with factory() as db:
        workflow, run = saved_workflow(db)
        original_id = run.id
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED', run.error
        assert len(calls) == 2 and calls[0]['window'] == calls[1]['window']
        assert run.input_snapshot['incremental_window'] == calls[0]['window']
        assert run.result['source_page_cursor'] == page_cursor()
        assert workflow.cursor == {'last_run_at': FIRST.isoformat()}
        assert run.id == original_id and run.notification_cycle == 1
        assert len(db.scalars(select(File)).all()) == 1


@pytest.mark.parametrize('first_write', [True, False], ids=['new-document-proof', 'explicit-empty-existing'])
@pytest.mark.parametrize('applied', [True, False], ids=['readback-confirms', 'readback-exhausted'])
def test_initial_metadata_timeout_preserves_single_write_and_controls_readiness_and_watermark(
        store, monkeypatch, first_write, applied):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote(metadata={}, verified=not first_write)
    install_metadata_remote(monkeypatch, remote)
    reads = Counter()
    original_read = remote.read_metadata

    def read(dataset, document):
        reads[document] += 1
        return original_read(dataset, document)

    def response_lost(dataset, document, values):
        remote.writes.append((dataset, document, deepcopy(values)))
        if applied:
            remote.metadata[document] = deepcopy(values)
            remote.verified = True
        raise TimeoutError('synthetic metadata response lost')

    remote.read_metadata, remote.initialize_metadata = read, response_lost
    with factory() as db:
        workflow, run = saved_workflow(db, metadata=True)
        if not first_write:
            existing_file(db, workflow, settings, remote)
        process_run(db, run, settings)
        operation = current_metadata(db, run)[0]
        document = db.scalars(select(Document)).one()
        assert remote.writes == [('a', 'one', {'number': 0})]
        assert operation.result['metadata_mode'] == 'initial'
        assert bool(operation.result['initial_write_proven']) is first_write
        assert not operation.result.get('requires_metadata_overwrite')
        assert run.notification_cycle == 1
        if applied:
            assert run.status == 'SUCCEEDED', run.error
            assert operation.status == 'SUCCEEDED' and document.ready_to_parse is True
            assert workflow.cursor == {'last_run_at': FIRST.isoformat()}
            assert operation.result['stage_retry']['used'] == 1
        else:
            assert run.status in {'FAILED', 'PARTIAL_FAILED'}
            assert operation.status == 'FAILED' and operation.result['write_uncertain'] is True
            assert operation.error['code'] == 'WRITE_RESULT_UNCONFIRMED'
            assert operation.result['stage_retry']['used'] == 2
            assert reads['one'] == 3
            assert document.ready_to_parse is True and workflow.cursor is None
            parse_round = db.scalars(select(Run).where(Run.kind == 'PARSE_ROUND')).one()
            assert parse_round.status == 'QUEUED'


def test_existing_metadata_read_failure_spends_two_extra_reads_then_requires_a_decision(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote(metadata={'kept': 'old'})
    install_metadata_remote(monkeypatch, remote)
    reads = []

    def unavailable(dataset, document):
        reads.append((dataset, document))
        raise TimeoutError('synthetic old metadata read unavailable')

    remote.read_metadata = unavailable
    with factory() as db:
        workflow, run = saved_workflow(db, metadata=True)
        _, documents = existing_file(db, workflow, settings, remote)
        process_run(db, run, settings)
        operation = current_metadata(db, run)[0]
        assert reads == [('a', 'one')] * 3 and not remote.writes
        assert run.status == 'NEEDS_REVIEW' and operation.status == 'UNKNOWN'
        assert operation.result['stage_retry']['used'] == 2
        assert operation.result['requires_metadata_overwrite'] is True
        assert operation.sent_at is None and not operation.result.get('write_uncertain')
        assert operation.error['code'] == 'OLD_METADATA_UNCONFIRMED'
        assert 'conflict' not in operation.error['code'].lower()
        assert documents[0].ready_to_parse is True and workflow.cursor is None


def test_two_documents_of_one_file_keep_separate_budgets_and_do_not_rewrite_success(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    remote = MetadataRemote(metadata={}, docs={'a': [doc('one')], 'b': [doc('two', 'b')]})
    remote.metadata['two'] = {}
    install_metadata_remote(monkeypatch, remote)
    original_initialize = remote.initialize_metadata

    def initialize(dataset, document, values):
        if document == 'two':
            remote.writes.append((dataset, document, deepcopy(values)))
            raise TimeoutError('synthetic second document response lost')
        return original_initialize(dataset, document, values)

    remote.initialize_metadata = initialize
    with factory() as db:
        workflow, run = saved_workflow(db, metadata=True, datasets=['a', 'b'])
        _, documents = existing_file(db, workflow, settings, remote, ['a', 'b'])
        process_run(db, run, settings)
        by_document = {op.document_id: op for op in current_metadata(db, run)}
        assert Counter(document for _, document, _ in remote.writes) == {'one': 1, 'two': 1}
        assert by_document['one'].status == 'SUCCEEDED'
        assert by_document['one'].result['stage_retry']['used'] == 0
        assert by_document['two'].status == 'FAILED'
        assert by_document['two'].result['stage_retry']['used'] == 2
        assert documents[0].ready_to_parse is True and documents[1].ready_to_parse is True
        assert run.status == 'PARTIAL_FAILED' and workflow.cursor is None


def test_stage_recovery_emits_one_final_outbox_notification_without_a_new_cycle(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    calls = []

    def download(url, path, options):
        calls.append(url)
        if len(calls) == 1:
            raise ConnectionError('synthetic transient download outage')
        return fake_download(url, path, options)

    monkeypatch.setattr('app.executor.download_file', download)
    monkeypatch.setattr('app.integrations.sources.iter_source_rows',
                        lambda *_args, **_options: iter([([source_row()], page_cursor(), {})]))
    with factory() as db:
        _, run = saved_workflow(db)
        channel = NotificationChannel(name='isolated outbox', type='wecom', enabled=True)
        db.add(channel); db.flush()
        db.add(NotificationTask(name='isolated final only', enabled=True, channel_ids=[channel.id],
            enabled_since=now() - timedelta(seconds=1), config={'instance_ids': ['rf'], 'kinds': ['WORKFLOW'],
                'statuses': ['SUCCEEDED', 'PARTIAL_FAILED', 'FAILED', 'NEEDS_REVIEW'], 'child_anomalies': True}))
        db.commit()
        process_run(db, run, settings)
        deliveries = db.scalars(select(NotificationDelivery)).all()
        assert run.status == 'SUCCEEDED' and len(calls) == 2
        assert run.notification_cycle == 1 and len(deliveries) == 1
        delivery = deliveries[0]
        assert delivery.event_type == 'status:SUCCEEDED' and delivery.notification_cycle == 1
        assert delivery.snapshot['counts']['FAILED'] == 0
        assert delivery.snapshot['retry_summary'] == {'recovered': 1, 'exhausted': 0, 'manual_review': 0}
        assert delivery.status == 'PENDING' and delivery.attempt_count == 0
