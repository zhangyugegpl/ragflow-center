import json

import httpx
import pytest

from app.core import AppError
from app.models import Run
from test_api import PREFIX, client, connection, login
from test_integrations import ragflow
from test_worker import store


@pytest.mark.parametrize(('query_status', 'expected_run'), [('UNSTART', 'UNSTART'), ('SCHEDULE', '5'), (None, None)])
def test_v024_document_filter_uses_supported_run_parameter(query_status, expected_run):
    def respond(request):
        assert request.method == 'GET' and request.url.path == '/api/v1/datasets/kb/documents'
        assert request.url.params.get('run') == expected_run
        return httpx.Response(200, json={'code': 0, 'data': {'total': 0, 'docs': []}})

    with ragflow(respond) as remote:
        assert remote.documents('kb', parse_status=query_status)['items'] == []


@pytest.mark.parametrize(('raw_status', 'expected'), [
    (0, 'UNSTART'), ('0', 'UNSTART'), ('UNSTART', 'UNSTART'),
    (5, 'SCHEDULE'), ('5', 'SCHEDULE'), ('SCHEDULE', 'SCHEDULE'),
    ('future-state', 'UNKNOWN'), (None, 'UNKNOWN'),
])
def test_v024_number_and_text_states_preserve_scheduled_and_unknown(raw_status, expected):
    def respond(request):
        return httpx.Response(200, json={'code': 0, 'data': {'total': 1, 'docs': [
            {'id': 'doc', 'name': 'sample.pdf', 'run': raw_status}]}})

    with ragflow(respond) as remote:
        item = remote.documents('kb')['items'][0]
    assert item['parse_status'] == expected and item['raw_parse_status'] == raw_status
    assert (item['parse_status'] == 'UNSTART') == (expected == 'UNSTART')


def test_filtered_unstarted_snapshot_consumes_hundred_rows_and_tail_before_submitting():
    documents = [{'id': f'doc-{index:03d}', 'name': f'{index}.pdf', 'run': '0'} for index in range(103)]
    reads, submitted, requests = [], [], []

    def respond(request):
        requests.append(request.method)
        if request.method == 'GET':
            assert request.url.path == '/api/v1/datasets/kb/documents'
            assert request.url.params['run'] == 'UNSTART'
            page, size = int(request.url.params['page']), int(request.url.params['page_size'])
            assert size == 100
            matched = [document for document in documents if document['run'] == '0']
            rows = matched[(page - 1) * size:page * size]
            reads.append((page, len(rows)))
            return httpx.Response(200, json={'code': 0, 'data': {'total': len(matched), 'docs': rows}})
        assert request.method == 'POST' and request.url.path == '/api/v1/datasets/kb/chunks'
        body = json.loads(request.content)
        assert set(body) == {'document_ids'} and 1 <= len(body['document_ids']) <= 10
        submitted.extend(body['document_ids'])
        for document in documents:
            if document['id'] in body['document_ids']:
                document['run'] = '1'
        return httpx.Response(200, json={'code': 0})

    with ragflow(respond) as remote:
        snapshot = [item['document_id'] for item in remote.iter_documents('kb', parse_status='UNSTART')]
        for offset in range(0, len(snapshot), 10):
            remote.submit_parse('kb', snapshot[offset:offset + 10])

    assert reads == [(1, 100), (2, 3)]
    assert submitted == [f'doc-{index:03d}' for index in range(103)]
    assert requests == ['GET', 'GET'] + ['POST'] * 11
    assert all(document['run'] == '1' for document in documents)


def test_unfiltered_document_iterator_keeps_original_single_argument_call():
    def respond(request):
        assert 'run' not in request.url.params
        return httpx.Response(200, json={'code': 0, 'data': {'total': 1, 'docs': [
            {'id': 'doc', 'name': 'sample.pdf', 'run': '3'}]}})
    with ragflow(respond) as remote:
        assert [item['document_id'] for item in remote.iter_documents('kb')] == ['doc']


def test_submit_parse_only_posts_document_ids_without_load_threshold_queries():
    calls = []
    identifiers = [f'doc-{index}' for index in range(10)]
    def respond(request):
        calls.append((request.method, request.url.path))
        assert request.method == 'POST' and request.url.path == '/api/v1/datasets/kb/chunks'
        assert json.loads(request.content) == {'document_ids': identifiers}
        assert not request.url.params
        return httpx.Response(200, json={'code': 0})
    with ragflow(respond) as remote:
        remote.submit_parse('kb', identifiers)
    assert calls == [('POST', '/api/v1/datasets/kb/chunks')]


@pytest.mark.parametrize('identifiers', [[], ['same', 'same'], [f'doc-{index}' for index in range(11)]])
def test_local_safe_parse_batch_limit_rejects_invalid_batch_before_http(identifiers):
    def respond(request):
        pytest.fail('Invalid local batch must not reach the remote parser')
    with ragflow(respond) as remote:
        with pytest.raises(AppError) as failure:
            remote.submit_parse('kb', identifiers)
    assert failure.value.code == 'INVALID_PARSE_BATCH'


def test_v024_round_does_not_count_33_running_documents_outside_selected_library(store):
    from app.executor import perform_round
    _, factory = store
    documents = {'selected': [{'id': 'one', 'run': '0'}, {'id': 'two', 'run': 'UNSTART'}],
                 'unrelated': [{'id': f'busy-{index}', 'run': '1'} for index in range(33)]}
    read_libraries, submissions = [], []

    def respond(request):
        if request.url.path == '/api/v1/datasets':
            return httpx.Response(200, json={'code': 0, 'total': 2,
                'data': [{'id': 'selected'}, {'id': 'unrelated'}]})
        if request.method == 'GET':
            library = request.url.path.split('/')[-2]
            read_libraries.append(library)
            rows = documents[library]
            status_filter = {None: None, 'UNSTART': {'0', 'UNSTART'}, 'RUNNING': {'1'},
                             'CANCEL': {'2'}, 'DONE': {'3'}, 'FAIL': {'4'}, '5': {'5'}} \
                .get(request.url.params.get('run'))
            if status_filter is not None:
                rows = [item for item in rows if str(item['run']) in status_filter]
            identifier = request.url.params.get('id')
            if identifier:
                rows = [item for item in rows if item['id'] == identifier]
            return httpx.Response(200, json={'code': 0, 'data': {'total': len(rows), 'docs': rows}})
        assert request.method == 'POST' and request.url.path == '/api/v1/datasets/selected/chunks'
        identifiers = json.loads(request.content)['document_ids']
        submissions.append(identifiers)
        for document in documents['selected']:
            if document['id'] in identifiers:
                document['run'] = '1'
        return httpx.Response(200, json={'code': 0})

    with ragflow(respond) as remote, factory() as db:
        run = Run(kind='PARSE_ROUND', instance_id='rf', config_snapshot={
            'dataset_ids': ['selected'], 'running_threshold': 20, 'round_limit': 60})
        db.add(run); db.commit()
        identifier = run.id
        perform_round(db, run, remote)
    with factory() as reader:
        saved = reader.get(Run, identifier)
        assert saved.status == 'SUCCEEDED'
        assert saved.result['round_summary']['load_count'] == 0
        assert saved.result['round_summary']['submitted_count'] == 2
    assert submissions == [['one', 'two']]
    assert set(read_libraries) == {'selected'}


def test_scheduled_status_filter_reaches_v024_adapter_through_operations_api(client, monkeypatch):
    login(client)
    instance = connection(client)
    def scheduled_documents(self, **kwargs):
        assert kwargs['dataset_id'] == 'kb_a' and kwargs['parse_status'] == 'SCHEDULE'
        return {'items': [{'id': 'scheduled-doc', 'parse_status': 'SCHEDULE', 'raw_parse_status': '5'}],
                'page': 1, 'page_size': 20, 'total': 1, 'has_more': False}
    monkeypatch.setattr('app.integrations.ragflow.Ragflow.documents', scheduled_documents)
    response = client.get(PREFIX + f'/connections/{instance}/documents',
                          params={'dataset_id': 'kb_a', 'parse_status': 'SCHEDULE'})
    assert response.status_code == 200, response.text
    assert response.json()['items'][0]['parse_status'] == 'SCHEDULE'
