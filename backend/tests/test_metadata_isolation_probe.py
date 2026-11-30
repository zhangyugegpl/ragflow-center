"""Activation exemptions require a stopped run and a complete isolated target."""

import hashlib
import sqlite3
from copy import deepcopy
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from app.deployment.probe import queues_probe
from app.models import Connection, Document, File, Operation, Run, now
from test_deployment import initialized, settings


def isolated_target(db, suffix='one', *, with_file=True):
    run = Run(id='private-run-' + suffix, kind='WORKFLOW', instance_id='rf', status='STOPPED',
              result={'source_page_cursor': {'private-cursor': 42}})
    file = File(id='private-file-' + suffix, instance_id='rf', original_name='private-name',
                upload_name='private-upload') if with_file else None
    document = Document(id='private-ref-' + suffix, instance_id='rf', dataset_id='private-dataset',
                        document_id='private-document-' + suffix, file_id=file.id if file else None)
    op = Operation(id='private-op-' + suffix, run_id=run.id, file_id=file.id if file else None,
                   document_ref_id=document.id, dataset_id=document.dataset_id,
                   document_id=document.document_id, step='metadata', status='UNKNOWN', sent_at=now(),
                   input_data={'merged_metadata': {'private-field': 'private-frozen-value'}},
                   result={'write_uncertain': True, 'requires_metadata_overwrite': True})
    db.add(run)
    if file:
        db.add(file)
    db.flush()
    db.add(document)
    db.flush()
    db.add(op)
    db.commit()
    return run, file, document, op


def seed(settings):
    engine = initialized(settings)
    with Session(engine) as db:
        db.add_all([Connection(id='rf', name='private-connection', type='ragflow'),
                    Connection(id='other', name='private-other', type='ragflow')])
        db.commit()
    return engine


@pytest.mark.parametrize('status', ['UNKNOWN', 'FAILED', 'RUNNING'])
@pytest.mark.parametrize('with_file', [False, True])
def test_probe_counts_isolated_uncertainty_without_changing_old_run(settings, status, with_file):
    engine = seed(settings)
    with Session(engine) as db:
        run, file, document, op = isolated_target(db, with_file=with_file)
        op.status = status
        db.commit()
        before = deepcopy((run.status, run.result, op.status, op.result, op.input_data,
                           document.ready_to_parse, document.metadata_version))
    database = Path(settings.database_url.removeprefix('sqlite:///'))
    digest = hashlib.sha256(database.read_bytes()).digest()
    result = queues_probe(settings)
    assert result['ok']
    assert result['unknown_operations'] == result['isolated_metadata_operations'] == 1
    assert result['activation_blockers'] == 0
    assert result['metadata_isolation_policy'] == 'stopped-metadata-v1'
    assert 'private' not in str(result)
    assert hashlib.sha256(database.read_bytes()).digest() == digest
    with Session(engine) as db:
        run = db.get(Run, 'private-run-one')
        op = db.get(Operation, 'private-op-one')
        document = db.get(Document, 'private-ref-one')
        assert (run.status, run.result, op.status, op.result, op.input_data,
                document.ready_to_parse, document.metadata_version) == before
    assert not settings.data_dir.exists()


@pytest.mark.parametrize('broken', [
    'run-active', 'run-failed', 'run-paused', 'run-missing', 'instance-missing',
    'unsent', 'upload', 'map', 'dataset-missing', 'document-missing',
    'ref-missing', 'ref-wrong-instance', 'ref-wrong-dataset', 'ref-wrong-document',
    'file-missing', 'file-wrong-instance', 'file-link-mismatch',
])
def test_probe_keeps_incomplete_or_unstopped_uncertainty_as_global_blocker(settings, broken):
    engine = seed(settings)
    with Session(engine) as db:
        run, file, document, op = isolated_target(db)
        if broken.startswith('run-') and broken != 'run-missing':
            run.status = {'run-active': 'RUNNING', 'run-failed': 'FAILED', 'run-paused': 'PAUSED'}[broken]
        elif broken == 'run-missing':
            op.run_id = None
        elif broken == 'instance-missing':
            run.instance_id = None
        elif broken == 'unsent':
            op.sent_at = None
        elif broken in {'upload', 'map'}:
            op.step = broken
        elif broken == 'dataset-missing':
            op.dataset_id = None
        elif broken == 'document-missing':
            op.document_id = None
        elif broken == 'ref-missing':
            op.document_ref_id = None
        elif broken == 'ref-wrong-instance':
            document.instance_id = 'other'
        elif broken == 'ref-wrong-dataset':
            document.dataset_id = 'different-dataset'
        elif broken == 'ref-wrong-document':
            document.document_id = 'different-document'
        elif broken == 'file-wrong-instance':
            file.instance_id = 'other'
        elif broken == 'file-link-mismatch':
            document.file_id = None
        db.commit()
    if broken == 'file-missing':
        # Model the broken historical association without weakening production FK checks.
        with sqlite3.connect(settings.database_url.removeprefix('sqlite:///')) as connection:
            connection.execute("UPDATE operations SET file_id = 'missing-file' WHERE id = 'private-op-one'")
    result = queues_probe(settings)
    assert result['ok'], result
    assert result['unknown_operations'] == result['activation_blockers'] == 1
    assert result['isolated_metadata_operations'] == 0


def test_probe_keeps_total_unknown_and_excludes_only_current_isolated_metadata(settings):
    engine = seed(settings)
    with Session(engine) as db:
        _, _, _, old = isolated_target(db)
        _, _, _, second = isolated_target(db, 'superseded')
        second.result = {**second.result, 'superseded_by': 'replacement'}
        db.add_all([
            Operation(step='upload', status='UNKNOWN'),
            Operation(step='map', status='FAILED', sent_at=now(), result={'write_uncertain': True}),
            Operation(step='_request', status='UNKNOWN'),
            Operation(step='_run_control', status='UNKNOWN'),
            Operation(step='metadata', status='SUCCEEDED', result={'write_uncertain': True}),
            Operation(step='metadata', status='FAILED', result={'write_uncertain': False}),
        ])
        db.commit()
    result = queues_probe(settings)
    assert result['ok'], result
    assert result['unknown_operations'] == 3
    assert result['isolated_metadata_operations'] == 1
    assert result['activation_blockers'] == 2
    with Session(engine) as db:
        assert db.get(Operation, 'private-op-one').status == 'UNKNOWN'
        assert len(list(db.scalars(select(Operation)))) == 8


def test_isolation_aggregate_compiles_as_correlated_postgresql_query():
    from app.metadata_isolation import isolated_metadata_predicate, uncertain_predicate
    statement = select(func.count(), func.count().filter(isolated_metadata_predicate())) \
        .select_from(Operation).where(uncertain_predicate())
    compiled = str(statement.compile(dialect=postgresql.dialect()))
    assert 'FILTER (WHERE' in compiled
    assert compiled.count('FROM operations') == 1
    assert 'FROM runs JOIN documents' in compiled
    assert 'FROM files' in compiled
    assert 'runs.id = operations.run_id' in compiled
    assert 'files.id = documents.file_id' in compiled
    assert 'files.instance_id = runs.instance_id' in compiled
