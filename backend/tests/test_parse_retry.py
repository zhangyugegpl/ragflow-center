import json

import httpx
import pytest
from sqlalchemy import select

from app.core import AppError
from app.models import Document, Operation, Run
from app.routes.common import allowed_actions
from test_integrations import ragflow
from test_worker import Remote, bind_remote, doc, store


class RetryRemote(Remote):
    def __init__(self, docs=None, failures=None):
        super().__init__(docs=docs)
        self.failures = list(failures or [])

    def submit_parse(self, dataset, identifiers):
        self.submissions.append((dataset, list(identifiers)))
        if self.failures:
            failure = self.failures.pop(0)
            if failure is not None:
                raise failure
        for item in self.docs.get(dataset, []):
            if item['document_id'] in identifiers:
                item.update(parse_status='RUNNING', raw_parse_status='RUNNING')
        return {'accepted_ids': list(identifiers)}


def test_ragflow_business_rejection_is_a_confirmed_parse_failure():
    def respond(request):
        return httpx.Response(200, json={
            'code': 100,
            'message': "IndexError('list index out of range')",
        })

    with ragflow(respond) as remote:
        with pytest.raises(AppError) as failure:
            remote.submit_parse('kb', ['doc'])
    error = failure.value
    assert error.code == 'RAGFLOW_BUSINESS_ERROR'
    assert error.request_rejected is True
    assert error.request_method == 'POST'
    assert error.retryable is True


def test_explicit_parse_rejection_is_failed_without_manual_reconcile(store, monkeypatch):
    settings, factory = store
    failure = AppError('RAGFLOW_BUSINESS_ERROR', '远端明确拒绝解析', 502,
                       request_rejected=True, request_method='POST', retryable=False)
    remote = RetryRemote(docs={'a': [doc('one')]}, failures=[failure])
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={
            'dataset_ids': ['a'], 'running_threshold': 20, 'round_limit': 60,
            'parse_retry_limit': 0,
        })
        db.add(run)
        db.commit()
        from app.executor import process_run
        process_run(db, run, settings)
        op = db.scalar(select(Operation).where(Operation.run_id == run.id, Operation.step == 'parse'))
        assert op.status == 'FAILED' and op.error['request_rejected'] is True
        assert run.status == 'SUCCEEDED'
        assert allowed_actions(db, op, run) == []


def test_failed_parse_is_retried_in_original_round_and_current_attempt_replaces_old(store, monkeypatch):
    settings, factory = store
    failure = AppError('RAGFLOW_BUSINESS_ERROR', '临时远端解析错误', 502,
                       request_rejected=True, request_method='POST', retryable=True)
    remote = RetryRemote(docs={'a': [doc('one')]}, failures=[failure])
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={
            'dataset_ids': ['a'], 'running_threshold': 20, 'round_limit': 60,
            'parse_retry_limit': 2,
        })
        db.add(run)
        db.commit()
        from app.executor import process_run
        from app.worker import observe_active_parse
        process_run(db, run, settings)
        first = db.scalar(select(Operation).where(Operation.run_id == run.id, Operation.step == 'parse'))
        assert first.status == 'FAILED'

        observe_active_parse(db, settings)
        first = db.get(Operation, first.id, populate_existing=True)
        current = db.get(Operation, first.result['superseded_by'])
        assert len(remote.submissions) == 2
        assert run.id == current.run_id and current.attempt == 2 and current.status == 'RUNNING'
        assert current.result['parse_retry']['used'] == 1
        active = [item for item in db.scalars(select(Operation).where(Operation.run_id == run.id))
                  if not item.result.get('superseded_by')]
        assert active == [current]


@pytest.mark.parametrize('limit, expected_submissions', [(0, 1), (2, 3)])
def test_remote_parse_fail_uses_each_documents_finite_retry_budget(store, monkeypatch, limit, expected_submissions):
    settings, factory = store
    remote = RetryRemote(docs={'a': [doc('one')]})
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={
            'dataset_ids': ['a'], 'running_threshold': 20, 'round_limit': 60,
            'parse_retry_limit': limit,
        })
        db.add(run)
        db.commit()
        from app.executor import process_run
        from app.worker import observe_active_parse
        process_run(db, run, settings)
        for offset in range(len(remote.submissions), expected_submissions):
            remote.docs['a'][0].update(parse_status='FAIL', raw_parse_status='FAIL')
            observe_active_parse(db, settings)
            remote.docs['a'][0].update(parse_status='RUNNING', raw_parse_status='RUNNING')
            observe_active_parse(db, settings)
        remote.docs['a'][0].update(parse_status='FAIL', raw_parse_status='FAIL')
        observe_active_parse(db, settings)
        assert len(remote.submissions) == expected_submissions
        current = [op for op in db.scalars(select(Operation).where(Operation.run_id == run.id))
                   if not op.result.get('superseded_by')]
        assert len(current) == 1 and current[0].attempt == expected_submissions


def test_uncertain_parse_is_read_back_and_not_resubmitted_while_remote_is_unstarted(store, monkeypatch):
    settings, factory = store
    remote = RetryRemote(docs={'a': [doc('one')]})
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={
            'dataset_ids': ['a'], 'running_threshold': 20, 'round_limit': 60,
            'parse_retry_limit': 2,
        })
        db.add(run)
        db.commit()
        from app.executor import observe_parse
        from app.models import Document
        local = Document(instance_id='rf', dataset_id='a', document_id='one')
        db.add(local)
        db.flush()
        op = Operation(run_id=run.id, document_ref_id=local.id, dataset_id='a', document_id='one',
                       step='parse', status='UNKNOWN', sent_at=__import__('app.models', fromlist=['now']).now(),
                       input_data={'parse_retry': {'limit': 2, 'used': 0, 'root_operation_id': 'root'}},
                       result={'write_uncertain': True})
        db.add(op)
        db.commit()
        for _ in range(2):
            observe_parse(db, op, remote.docs['a'][0])
        assert op.status == 'UNKNOWN' and remote.submissions == []
        observe_parse(db, op, remote.docs['a'][0])
        assert op.status == 'FAILED' and op.result['unstarted_readbacks'] == 3
        assert op.result['write_uncertain'] is True


def test_crash_before_parse_send_resumes_same_attempt_without_consuming_retry(store, monkeypatch):
    settings, factory = store
    remote = RetryRemote(docs={'a': [doc('one')]})
    bind_remote(monkeypatch, remote)
    with factory() as db:
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={
            'dataset_ids': ['a'], 'running_threshold': 20, 'round_limit': 60,
            'parse_retry_limit': 2,
        })
        local = Document(instance_id='rf', dataset_id='a', document_id='one')
        db.add_all([run, local])
        db.flush()
        op = Operation(
            run_id=run.id, document_ref_id=local.id, dataset_id='a', document_id='one',
            step='parse', status='PENDING',
            input_data={'parse_retry': {'limit': 2, 'used': 0, 'root_operation_id': 'root'}},
            result={'parse_retry': {'limit': 2, 'used': 0, 'root_operation_id': 'root'}},
        )
        db.add(op)
        db.commit()

        from app.parsing import retry_parse_operation
        assert retry_parse_operation(db, run, op, remote) is True

        current = [item for item in db.scalars(select(Operation).where(Operation.run_id == run.id))
                   if not item.result.get('superseded_by')]
        assert remote.submissions == [('a', ['one'])]
        assert current == [op]
        assert op.status == 'RUNNING' and op.result['parse_retry']['used'] == 0


def test_large_library_round_reads_only_bounded_status_pages(store):
    from app.executor import perform_round

    _, factory = store
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path == '/api/v1/datasets':
            return httpx.Response(200, json={
                'code': 0, 'total': 1, 'data': [{'id': 'kb', 'name': 'large'}],
            })
        assert request.url.path == '/api/v1/datasets/kb/documents'
        run = request.url.params['run']
        page = int(request.url.params['page'])
        size = int(request.url.params['page_size'])
        total = 8000 if run == 'UNSTART' else 0
        start = (page - 1) * size
        docs = [{'id': f'doc-{index}', 'name': f'{index}.pdf', 'run': '0'}
                for index in range(start, min(total, start + size))] if run == 'UNSTART' else []
        return httpx.Response(200, json={'code': 0, 'data': {'total': total, 'docs': docs}})

    def post(request):
        requests.append(request)
        assert request.method == 'POST'
        body = json.loads(request.content)
        assert 1 <= len(body['document_ids']) <= 10
        return httpx.Response(200, json={'code': 0})

    def handler(request):
        return post(request) if request.method == 'POST' else respond(request)

    with ragflow(handler) as remote, factory() as db:
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={
            'dataset_ids': ['kb'], 'running_threshold': 20, 'round_limit': 60,
        })
        db.add(run)
        db.commit()
        perform_round(db, run, remote)

    document_gets = [request for request in requests
                     if request.method == 'GET' and request.url.path.endswith('/documents')]
    assert [request.url.params.get('id') for request in document_gets] == [None] * len(document_gets)
    assert {request.url.params['run'] for request in document_gets} >= {'UNSTART', 'RUNNING', '5'}
    assert len(requests) <= 12
    assert len([request for request in requests if request.method == 'POST']) == 6
