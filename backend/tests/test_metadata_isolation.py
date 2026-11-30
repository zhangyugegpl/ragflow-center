from copy import deepcopy

import pytest
from sqlalchemy import select

from app.core import AppError
from app.models import Document, File, Operation, Run, Workflow, now
from test_metadata_overwrite import metadata_operation, overwrite_api
from test_worker import Remote, doc, store


def stopped_write(db, document, file=None):
    run = Run(kind='WORKFLOW', instance_id='rf', status='STOPPED',
              result={'source_page_cursor': {'business_key': 7}})
    db.add(run)
    db.flush()
    op = Operation(run_id=run.id, file_id=file.id if file else None,
                   document_ref_id=document.id, dataset_id=document.dataset_id,
                   document_id=document.document_id, step='metadata', status='UNKNOWN', sent_at=now(),
                   input_data={'values': {'title': 'frozen'}, 'merged_metadata': {'title': 'frozen'}},
                   result={'write_uncertain': True, 'requires_metadata_overwrite': True})
    db.add(op)
    db.commit()
    return run, op


@pytest.mark.parametrize('mode', ['manual', 'automatic', 'force'])
@pytest.mark.parametrize('alias', [False, True])
def test_stopped_uncertain_target_refuses_all_metadata_write_paths(store, overwrite_api, mode, alias):
    from app.metadata import update_operation
    _, factory = store
    remote, state = overwrite_api
    with factory() as db:
        run, file, document, op = metadata_operation(db, authorized=mode == 'force')
        run.config_snapshot = {'execution_mode': mode, 'steps': ['metadata']}
        old_run, old_op = stopped_write(db, document, file)
        if alias:
            other = Document(instance_id='rf', dataset_id='a', document_id='alias')
            db.add(other)
            db.flush()
            old_op.document_ref_id = other.id
            db.commit()
        op.result = {**op.result, 'requires_metadata_overwrite': True, 'old_metadata_unconfirmed': True}
        db.commit()
        old_snapshot = deepcopy((old_op.status, old_op.input_data, old_op.result, old_run.result))
        update_operation(db, op, remote)
        assert op.status == 'FAILED' and op.error['code'] == 'METADATA_TARGET_ISOLATED'
        assert not op.result['requires_metadata_overwrite'] and not op.result['old_metadata_unconfirmed']
        assert not state['puts'] and not state['gets']
        assert (old_op.status, old_op.input_data, old_op.result, old_run.result) == old_snapshot
        assert old_run.status == 'STOPPED'


def test_parse_ignores_canonical_isolation_even_when_document_ref_disagrees(store):
    from app.executor import perform_round
    _, factory = store
    remote = Remote(docs={'a': [doc('target')]})
    with factory() as db:
        document = Document(instance_id='rf', dataset_id='a', document_id='target', ready_to_parse=True)
        alias = Document(instance_id='rf', dataset_id='a', document_id='alias', ready_to_parse=True)
        db.add_all([document, alias]); db.commit()
        _, old = stopped_write(db, document)
        old.document_ref_id = alias.id
        db.commit()
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={'dataset_ids': ['a']})
        db.add(run); db.commit()
        perform_round(db, run, remote)
        assert remote.submissions == [('a', ['target'])]


def test_parse_round_ignores_stopped_unconfirmed_metadata_target(store):
    from app.executor import perform_round
    _, factory = store
    remote = Remote(docs={'a': [doc('held'), doc('other')]})
    with factory() as db:
        document = Document(instance_id='rf', dataset_id='a', document_id='held', ready_to_parse=True)
        db.add(document); db.commit()
        old_run, old = stopped_write(db, document)
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={'dataset_ids': ['a']})
        db.add(run); db.commit()
        perform_round(db, run, remote)
        assert remote.submissions == [('a', ['held', 'other'])]
        assert run.result['round_summary']['submitted_count'] == 2
        assert old.status == 'UNKNOWN' and old.result['write_uncertain'] and old_run.status == 'STOPPED'


@pytest.mark.parametrize('with_metadata', [False, True])
def test_source_page_cannot_change_isolated_file_or_advance_cursor(store, with_metadata):
    from app.executor import _save_source_page
    _, factory = store
    with factory() as db:
        source = {'mapping': {'business_key': 'id', 'file_url': 'url', 'file_name': 'name',
                              'updated_at': 'updated', 'metadata': {'title': 'title'}}}
        workflow = Workflow(name='source', instance_id='rf', cursor={'business_key': 'before'})
        db.add(workflow); db.flush()
        file = File(instance_id='rf', workflow_id=workflow.id, business_key='1', original_name='old',
                    upload_name='old', source_version='2026-10-01', source_url='old-url',
                    source_values={'title': 'old'}, metadata_values={'title': 'old'})
        db.add(file); db.flush()
        document = Document(instance_id='rf', file_id=file.id, dataset_id='a', document_id='held')
        db.add(document); db.commit()
        stopped_write(db, document, file)
        run = Run(kind='WORKFLOW', instance_id='rf', workflow_id=workflow.id, started_at=now(),
                  config_snapshot={'source': source, 'steps': ['metadata'] if with_metadata else ['download']})
        db.add(run); db.commit()
        with pytest.raises(AppError) as error:
            _save_source_page(db, run, workflow,
                             [{'id': 1, 'url': 'new-url', 'name': 'new', 'updated': '2026-11-02', 'title': 'new'}],
                             {'business_key': 'after'}, {})
        assert error.value.code == 'FILE_TARGET_ISOLATED'
        db.refresh(file); db.refresh(workflow); db.refresh(run)
        assert file.source_version == '2026-10-01' and file.source_url == 'old-url'
        assert file.source_values == {'title': 'old'} and file.metadata_values == {'title': 'old'}
        assert workflow.cursor == {'business_key': 'before'} and 'source_page_cursor' not in run.result
        assert not list(db.scalars(select(Operation).where(Operation.run_id == run.id)))


def test_other_metadata_target_remains_writable(store, overwrite_api):
    from app.metadata import update_operation
    _, factory = store
    remote, state = overwrite_api
    with factory() as db:
        _, _, _, op = metadata_operation(db)
        other = Document(instance_id='rf', dataset_id='a', document_id='held')
        db.add(other); db.commit()
        stopped_write(db, other)
        update_operation(db, op, remote)
        assert op.status == 'SUCCEEDED', op.error
        assert len(state['puts']) == 1


@pytest.mark.parametrize('incomplete', ['target', 'document_ref', 'file', 'not_stopped', 'not_metadata'])
def test_unisolatable_upstream_does_not_block_parse_round(store, incomplete):
    from app.executor import perform_round
    _, factory = store
    remote = Remote(docs={'a': [doc('held'), doc('other')]})
    with factory() as db:
        document = Document(instance_id='rf', dataset_id='a', document_id='held', ready_to_parse=True)
        db.add(document); db.commit()
        owner, old = stopped_write(db, document)
        if incomplete == 'target':
            old.document_id = None
        elif incomplete == 'document_ref':
            old.document_ref_id = None
        elif incomplete == 'file':
            file = File(instance_id='rf', original_name='different', upload_name='different')
            db.add(file); db.flush()
            old.file_id = file.id
        elif incomplete == 'not_stopped':
            owner.status = 'FAILED'
        else:
            old.step = 'map'
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={'dataset_ids': ['a']})
        db.add(run); db.commit()
        perform_round(db, run, remote)
        assert remote.submissions == [('a', ['held', 'other'])]
        assert run.result['round_summary']['blocked_reason'] is None


def test_failed_uncertain_stopped_target_does_not_hold_parse_ready(store):
    from app.executor import parse_ready_step
    _, factory = store
    with factory() as db:
        document = Document(instance_id='rf', dataset_id='a', document_id='held', ready_to_parse=False)
        file = File(instance_id='rf', original_name='file', upload_name='file')
        db.add_all([document, file]); db.flush()
        document.file_id = file.id
        _, old = stopped_write(db, document, file)
        old.status = 'FAILED'
        run = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={'steps': ['parse_ready']})
        db.add(run); db.flush()
        db.add(Operation(run_id=run.id, step='metadata', status='SUCCEEDED', document_ref_id=document.id,
                         dataset_id='a', document_id='held', confirmed_at=now()))
        db.commit()
        parse_ready_step(db, run, [file], Remote())
        assert document.ready_to_parse
        ready = db.scalar(select(Operation).where(Operation.run_id == run.id, Operation.step == 'parse_ready'))
        assert ready.status == 'SUCCEEDED'
        assert old.status == 'FAILED' and old.result['write_uncertain']
