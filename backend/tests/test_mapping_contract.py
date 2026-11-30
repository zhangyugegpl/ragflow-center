import json

import httpx
import pytest
from sqlalchemy import select

from app.core import AppError
from app.integrations.ragflow import Ragflow
from app.models import Document, File, Operation, Run
from test_worker import store


@pytest.fixture
def mapping_api():
    state = {
        'files': [{'id': 'file', 'name': 'sample.pdf', 'type': 'document', 'size': 7, 'kbs_info': []}],
        'datasets': [{'id': 'kb', 'name': 'Target'}],
    }
    events = []

    def respond(request):
        path = request.url.path
        events.append((request.method, path))
        if path == '/api/v1/file/parent_folder':
            return httpx.Response(200, json={'code': 100, 'message':
                'TypeError("get_parent_folder() got an unexpected keyword argument \'tenant_id\'")'})
        if path == '/api/v1/file/list':
            assert request.url.params['parent_id'] == 'folder'
            state.setdefault('file_queries', []).append(dict(request.url.params))
            if state.get('list_error'):
                return httpx.Response(200, json={'code': 100, 'message': 'File listing failed'})
            page, size = int(request.url.params['page']), int(request.url.params['page_size'])
            keyword = request.url.params.get('keywords', '').lower()
            matched = [row for row in state['files'] if keyword in row['name'].lower()]
            rows = matched[(page - 1) * size:page * size]
            return httpx.Response(200, json={'code': 0, 'data': {
                'files': rows, 'total': state.get('list_total', len(matched))}})
        if path == '/api/v1/datasets':
            return httpx.Response(200, json={'code': 0, 'data': state['datasets'], 'total': len(state['datasets'])})
        if path == '/api/v1/file/convert':
            assert request.method == 'POST'
            assert json.loads(request.content) == {'file_ids': ['file'], 'kb_ids': ['kb']}
            target = next(row for row in state['files'] if row['id'] == 'file')
            target['kbs_info'] = [{'kb_id': 'kb', 'document_id': 'doc'}]
            return httpx.Response(200, json={'code': 0, 'data': state.get('convert_receipt', [
                {'file_id': 'file', 'kb_id': 'kb', 'document_id': 'doc'}])})
        if path == '/api/v1/datasets/kb/documents':
            assert request.url.params['id'] == 'doc'
            return httpx.Response(200, json={'code': 0, 'data': {
                'total': 1, 'docs': [{'id': 'doc', 'name': 'sample.pdf', 'size': 7, 'run': '0'}]}})
        pytest.fail(f'Unexpected remote request: {request.method} {path}')

    with Ragflow({'base_url': 'https://ragflow.test'}, {'api_key': 'test-key'}) as remote:
        remote.client.close()
        remote.client = httpx.Client(transport=httpx.MockTransport(respond))
        remote.before_write = lambda: events.append(('INTENT', ''))
        yield remote, state, events


@pytest.mark.parametrize('file_name', [None, 'sample.pdf'])
def test_mapping_uses_known_folder_without_broken_parent_endpoint(mapping_api, file_name):
    remote, state, events = mapping_api

    result = (remote.convert('file', ['kb'], 'folder') if file_name is None
              else remote.convert('file', ['kb'], 'folder', file_name))

    assert result == [{'file_id': 'file', 'kb_id': 'kb', 'document_id': 'doc'}]
    assert all(path != '/api/v1/file/parent_folder' for _, path in events)
    assert events[-2:] == [('INTENT', ''), ('POST', '/api/v1/file/convert')]
    assert sum(method == 'POST' for method, _ in events) == 1
    assert state['file_queries'][0].get('keywords') == file_name


@pytest.mark.parametrize(('problem', 'error_code'), [
    ('missing_file', 'ASSOCIATION_UNVERIFIED'),
    ('missing_associations', 'ASSOCIATION_UNVERIFIED'),
    ('malformed_associations', 'ASSOCIATION_UNVERIFIED'),
    ('existing_mapping', 'ALREADY_ASSOCIATED'),
    ('hidden_dataset', 'INVALID_DATASET_IDS'),
])
def test_mapping_requires_file_associations_and_visible_targets(mapping_api, problem, error_code):
    remote, state, events = mapping_api
    if problem == 'missing_file':
        state['files'] = []
    elif problem == 'missing_associations':
        state['files'][0].pop('kbs_info')
    elif problem == 'malformed_associations':
        state['files'][0]['kbs_info'] = [{'kb_id': 'kb'}]
    elif problem == 'existing_mapping':
        state['files'][0]['kbs_info'] = [{'kb_id': 'kb', 'document_id': 'old-doc'}]
    else:
        state['datasets'] = []

    with pytest.raises(AppError) as failure:
        remote.convert('file', ['kb'], 'folder')

    assert failure.value.code == error_code
    assert all(method not in {'POST', 'INTENT'} for method, _ in events)
    assert all(path != '/api/v1/file/parent_folder' for _, path in events)


def test_mapping_finds_file_after_the_first_page(mapping_api):
    remote, state, events = mapping_api
    state['files'] = [
        {'id': f'other-{index}', 'name': 'other.pdf', 'type': 'document', 'size': 7, 'kbs_info': []}
        for index in range(100)
    ] + state['files']

    assert remote.convert('file', ['kb'], 'folder')[0]['document_id'] == 'doc'

    assert sum(path == '/api/v1/file/list' for _, path in events) == 2
    assert events[-2:] == [('INTENT', ''), ('POST', '/api/v1/file/convert')]


@pytest.mark.parametrize(('listing_problem', 'error_code'), [
    ('list_error', 'RAGFLOW_BUSINESS_ERROR'),
    ('list_total', 'REMOTE_QUERY_INCOMPLETE'),
])
def test_failed_or_incomplete_file_listing_prevents_mapping(mapping_api, listing_problem, error_code):
    remote, state, events = mapping_api
    state[listing_problem] = 2

    with pytest.raises(AppError) as failure:
        remote.convert('file', ['kb'], 'folder')

    assert failure.value.code == error_code
    assert all(method not in {'POST', 'INTENT'} for method, _ in events)


@pytest.mark.parametrize('folder_id', [None, '', '../outside', 'a/b'])
def test_mapping_rejects_missing_or_invalid_folder_without_requests(mapping_api, folder_id):
    remote, _, events = mapping_api

    with pytest.raises(AppError):
        remote.convert('file', ['kb'], folder_id)

    assert events == []


def test_worker_maps_with_saved_folder_and_records_readback(store, mapping_api):
    from app.executor import map_step

    _, factory = store
    remote, state, events = mapping_api
    with factory() as db:
        run = Run(kind='WORKFLOW', instance_id='rf', config_snapshot={'dataset_ids': ['kb']})
        file = File(id='local', instance_id='rf', original_name='sample.pdf', upload_name='sample.pdf',
                    folder_id='folder', remote_file_id='file', size_bytes=7)
        db.add_all([run, file])
        db.commit()

        mapped = map_step(db, run, [file], remote)
        op = db.scalar(select(Operation).where(Operation.run_id == run.id,
                       Operation.file_id == file.id, Operation.document_ref_id.is_(None)))
        assert op.error is None, op.error
        assert mapped == [file]
        assert op.status == 'SUCCEEDED' and op.sent_at is not None and op.confirmed_at is not None
        assert op.input_data['folder_id'] == 'folder'
        document = db.scalar(select(Document).where(Document.file_id == file.id))
        assert (document.dataset_id, document.document_id, document.parse_status) == ('kb', 'doc', 'UNSTART')
    assert all(path != '/api/v1/file/parent_folder' for _, path in events)
    assert sum(method == 'POST' for method, _ in events) == 1
    assert state['file_queries'] and all(query.get('keywords') == 'sample.pdf' for query in state['file_queries'])


@pytest.mark.parametrize('receipt', [
    [{'file_id': 'file', 'document_id': 'doc'}],
    [{'file_id': 'file', 'kb_id': 'another-kb', 'document_id': 'doc'}],
    [{'file_id': 'file', 'kb_id': 'kb', 'document_id': '../doc'}],
    [{'file_id': 'file', 'kb_id': 'kb', 'document_id': 'doc'},
     {'file_id': 'file', 'kb_id': 'kb', 'document_id': 'other'}],
])
def test_convert_receipt_must_identify_unique_documents_in_requested_libraries(mapping_api, receipt):
    remote, state, events = mapping_api
    state['convert_receipt'] = receipt
    with pytest.raises(AppError) as failure:
        remote.convert('file', ['kb'], 'folder')
    assert failure.value.code in {'REMOTE_RESPONSE_INVALID', 'INVALID_REMOTE_ID'}
    assert sum(method == 'POST' for method, _ in events) == 1
