from copy import deepcopy

import pytest
from sqlalchemy import func, select

from app.models import Document, File, Operation, Run, now
from test_worker import Remote, doc, store


class SelectedRemote(Remote):
    def __init__(self, docs):
        super().__init__(docs=docs)
        self.listed = []
        self.completed = []

    def iter_documents(self, dataset):
        self.listed.append(dataset)
        yield from super().iter_documents(dataset)
        self.completed.append(dataset)

    def submit_parse(self, dataset, identifiers):
        assert 'a' in self.completed, 'Freeze the selected document list before submitting'
        return super().submit_parse(dataset, identifiers)


def round_run(db, **config):
    run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={
        'dataset_ids': ['a'], 'running_threshold': 20, 'round_limit': 60, **config})
    db.add(run)
    db.commit()
    return run


@pytest.mark.parametrize('unrelated', [
    'running', 'unknown_state', 'unknown_parse', 'metadata', 'root_map', 'frozen_map', 'legacy_map', 'combined',
])
def test_unrelated_libraries_do_not_block_or_get_scanned(store, unrelated):
    from app.executor import perform_round
    _, factory = store
    other = [doc(str(index), 'b', 'RUNNING') for index in range(33)] if unrelated in {'running', 'combined'} else []
    if unrelated in {'unknown_state', 'combined'}:
        other.append(doc('unknown', 'b', 'UNKNOWN'))
    remote = SelectedRemote({'a': [doc('one'), doc('two')], 'b': other})
    with factory() as db:
        owner = Run(kind='WORKFLOW', instance_id='rf', status='NEEDS_REVIEW',
                    config_snapshot={'dataset_ids': ['b']})
        file = File(instance_id='rf', original_name='other.txt', upload_name='other.txt', mapping_targets=['b'])
        db.add_all([owner, file])
        db.flush()
        if unrelated in {'unknown_parse', 'combined'}:
            local = Document(instance_id='rf', dataset_id='b', document_id='pending', ready_to_parse=True)
            db.add(local)
            db.flush()
            db.add(Operation(run_id=owner.id, document_ref_id=local.id, dataset_id='b', document_id='pending',
                             step='parse', status='UNKNOWN', sent_at=now()))
        if unrelated in {'metadata', 'combined'}:
            db.add(Operation(run_id=owner.id, dataset_id='b', document_id='metadata', step='metadata',
                             status='UNKNOWN', sent_at=now()))
        if unrelated in {'root_map', 'frozen_map', 'legacy_map', 'combined'}:
            frozen = {'dataset_ids': ['b']} if unrelated == 'frozen_map' else {}
            if unrelated == 'frozen_map':
                file.mapping_targets = ['a']  # A later file snapshot cannot change an earlier write's scope.
            db.add(Operation(run_id=owner.id, file_id=None if unrelated == 'legacy_map' else file.id,
                             step='map', status='UNKNOWN', sent_at=now(), input_data=frozen))
        db.commit()
        run = round_run(db)
        identifier = run.id
        perform_round(db, run, remote)
    with factory() as reader:
        saved = reader.get(Run, identifier)
        assert saved.status == 'SUCCEEDED', saved.error
        assert saved.result['round_summary']['load_count'] == 0
        assert saved.result['round_summary']['candidate_count'] == 2
        assert saved.result['round_summary']['submitted_count'] == 2
        assert saved.result['round_summary']['blocked_reason'] is None
    assert set(remote.listed) == {'a'} and remote.submissions == [('a', ['one', 'two'])]


@pytest.mark.parametrize('reason', ['THRESHOLD_REACHED'])
def test_selected_library_keeps_its_existing_safety_gates(store, reason):
    from app.executor import perform_round
    _, factory = store
    selected = [doc('candidate')]
    if reason == 'THRESHOLD_REACHED':
        selected.extend(doc(f'running-{index}', status='RUNNING') for index in range(20))
    remote = SelectedRemote({'a': selected})
    with factory() as db:
        db.commit()
        run = round_run(db)
        identifier = run.id
        perform_round(db, run, remote)
    with factory() as reader:
        saved = reader.get(Run, identifier)
        assert saved.status == 'SKIPPED'
        assert saved.result['round_summary']['blocked_reason'] == reason
        assert saved.result['round_summary']['submitted_count'] == 0
    assert remote.submissions == []


def test_selected_unknown_document_does_not_block_unstarted_candidate(store):
    from app.executor import perform_round
    _, factory = store
    remote = SelectedRemote({'a': [doc('unknown', status='UNKNOWN'), doc('candidate')]})
    with factory() as db:
        run = round_run(db)
        perform_round(db, run, remote)
    assert remote.submissions == [('a', ['candidate'])]


def test_selected_active_parse_operation_only_occupies_its_document(store):
    from app.executor import perform_round
    _, factory = store
    remote = SelectedRemote({'a': [doc('occupied'), doc('candidate')]})
    with factory() as db:
        owner = Run(kind='PARSE_ROUND', instance_id='rf', status='NEEDS_REVIEW')
        local = Document(instance_id='rf', dataset_id='a', document_id='occupied', ready_to_parse=True)
        db.add_all([owner, local]); db.flush()
        db.add(Operation(run_id=owner.id, document_ref_id=local.id, dataset_id='a',
                         document_id='occupied', step='parse', status='UNKNOWN', sent_at=now()))
        db.commit()
        run = round_run(db)
        perform_round(db, run, remote)
    assert remote.submissions == [('a', ['candidate'])]


def test_selected_upstream_mapping_does_not_block_unstarted_document(store):
    from app.executor import perform_round
    _, factory = store
    remote = SelectedRemote({'a': [doc('candidate')]})
    with factory() as db:
        owner = Run(kind='WORKFLOW', instance_id='rf', status='NEEDS_REVIEW')
        file = File(instance_id='rf', original_name='selected.txt', upload_name='selected.txt',
                    mapping_targets=['a'])
        db.add_all([owner, file]); db.flush()
        db.add(Operation(run_id=owner.id, file_id=file.id, step='map',
                         status='UNKNOWN', sent_at=now()))
        db.commit()
        run = round_run(db)
        perform_round(db, run, remote)
    assert remote.submissions == [('a', ['candidate'])]


def test_selected_schedule_status_occupies_load_without_becoming_unknown(store):
    from app.executor import perform_round
    _, factory = store
    remote = SelectedRemote({'a': [doc('scheduled', status='SCHEDULE'), doc('candidate')]})
    with factory() as db:
        run = round_run(db, running_threshold=1)
        identifier = run.id
        perform_round(db, run, remote)
    with factory() as reader:
        summary = reader.get(Run, identifier).result['round_summary']
        assert summary['load_count'] == 1 and summary['blocked_reason'] == 'THRESHOLD_REACHED'
    assert remote.submissions == []


def test_selected_limit_batching_and_existing_accepted_documents_are_not_replayed(store):
    from app.executor import perform_round
    _, factory = store
    remote = SelectedRemote({'a': [doc(str(index)) for index in range(70)],
                             'b': [doc(f'other-{index}', 'b', 'RUNNING') for index in range(33)]})
    with factory() as db:
        run = round_run(db)
        identifier = run.id
        perform_round(db, run, remote)
        submitted = deepcopy(remote.submissions)
        assert len(submitted) == 6 and all(len(identifiers) == 10 for _, identifiers in submitted)
        assert len({identifier for _, identifiers in submitted for identifier in identifiers}) == 60
        repeat = round_run(db)
        perform_round(db, repeat, remote)
        assert remote.submissions == submitted  # Remote UNSTART may lag accepted writes.
    with factory() as reader:
        summary = reader.get(Run, identifier).result['round_summary']
        assert summary['candidate_count'] == summary['submitted_count'] == 60
        assert summary['load_count'] == 0
        assert reader.scalar(select(func.count()).select_from(Operation).where(Operation.step == 'parse')) == 60


@pytest.mark.parametrize('dataset_ids', [['missing'], []])
def test_unavailable_or_empty_selected_scope_has_no_submission_side_effects(store, dataset_ids):
    from app.executor import perform_round
    _, factory = store
    remote = SelectedRemote({'a': [doc('one')]})
    with factory() as db:
        run = round_run(db, dataset_ids=dataset_ids)
        identifier = run.id
        perform_round(db, run, remote)
    with factory() as reader:
        assert reader.get(Run, identifier).status == 'SKIPPED'
        assert reader.scalar(select(func.count()).select_from(Document)) == 0
        assert reader.scalar(select(func.count()).select_from(Operation)) == 0
    assert remote.listed == [] and remote.submissions == []
