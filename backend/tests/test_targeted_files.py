import httpx
import pytest

from app.core import AppError
from test_integrations import ragflow


def file_row(identifier, name):
    return {'id': identifier, 'name': name, 'type': 'document', 'size': 7, 'kbs_info': []}


@pytest.fixture
def directory_api():
    state = {'files': [file_row('target', 'sample.pdf')]}
    queries, returned_rows = [], []

    def respond(request):
        assert request.method == 'GET' and request.url.path == '/api/v1/file/list'
        assert request.url.params['parent_id'] == 'folder'
        queries.append(dict(request.url.params))
        keyword = request.url.params.get('keywords', '').lower()
        matched = [row for row in state['files'] if keyword in row['name'].lower()]
        page, size = int(request.url.params['page']), int(request.url.params['page_size'])
        rows = matched[(page - 1) * size:page * size]
        total = len(matched)
        if state.get('broken_page'):
            total = 101
            if page == 2:
                rows = {'incomplete': [], 'duplicate': [matched[0]], 'invalid': [{'id': None}]}[state['broken_page']]
        returned_rows.append(len(rows))
        return httpx.Response(200, json={'code': 0, 'data': {'files': rows, 'total': total}})

    with ragflow(respond) as remote:
        yield remote, state, queries, returned_rows


def test_596_files_use_one_filtered_request_and_one_returned_row_each(directory_api):
    remote, state, queries, returned_rows = directory_api
    state['files'] = [file_row(f'file-{index}', f'record-{index:04d}.pdf') for index in range(596)]

    for row in state['files']:
        assert remote.find_file('folder', row['id'], row['name'])['id'] == row['id']

    assert (len(queries), sum(returned_rows)) == (596, 596)
    assert all(query.get('keywords') for query in queries)


@pytest.mark.parametrize('target_present', [True, False])
def test_same_name_never_substitutes_another_file_id(directory_api, target_present):
    remote, state, queries, _ = directory_api
    state['files'].append(file_row('other', 'sample.pdf'))
    if target_present:
        assert remote.find_file('folder', 'target', 'sample.pdf')['id'] == 'target'
        assert len(queries) == 1
    else:
        state['files'] = [row for row in state['files'] if row['id'] != 'target']
        with pytest.raises(AppError) as failure:
            remote.find_file('folder', 'target', 'sample.pdf')
        assert failure.value.code == 'ASSOCIATION_UNVERIFIED'
        assert len(queries) == 2


def test_renamed_file_falls_back_to_directory_and_keeps_id_identity(directory_api):
    remote, state, queries, _ = directory_api
    state['files'][0]['name'] = 'renamed.pdf'
    state['files'].append(file_row('other', 'sample.pdf'))

    assert remote.find_file('folder', 'target', 'sample.pdf')['name'] == 'renamed.pdf'

    assert [query.get('keywords') for query in queries] == ['sample.pdf', None]


def test_no_name_keeps_complete_directory_lookup(directory_api):
    remote, state, queries, _ = directory_api
    state['files'] = [file_row(f'other-{index}', 'other.pdf') for index in range(100)] + state['files']

    assert remote.find_file('folder', 'target')['id'] == 'target'

    assert len(queries) == 2 and all('keywords' not in query for query in queries)


@pytest.mark.parametrize(('broken_page', 'error_code'), [
    ('incomplete', 'REMOTE_QUERY_INCOMPLETE'),
    ('duplicate', 'REMOTE_PAGINATION_CHANGED'),
    ('invalid', 'REMOTE_RESPONSE_INVALID'),
])
def test_match_on_first_filtered_page_cannot_hide_broken_later_page(directory_api, broken_page, error_code):
    remote, state, queries, _ = directory_api
    state['files'] += [file_row(f'other-{index}', 'sample.pdf') for index in range(99)]
    state['broken_page'] = broken_page

    with pytest.raises(AppError) as failure:
        remote.convert('target', ['kb'], 'folder', 'sample.pdf')

    assert failure.value.code == error_code
    assert len(queries) == 2 and all(query.get('keywords') == 'sample.pdf' for query in queries)


def test_mapping_refreshes_associations_after_an_earlier_empty_lookup(directory_api):
    remote, state, queries, _ = directory_api
    assert remote.find_file('folder', 'target', 'sample.pdf')['associations'] == []
    state['files'][0]['kbs_info'] = [{'kb_id': 'kb', 'document_id': 'existing'}]

    with pytest.raises(AppError) as failure:
        remote.convert('target', ['kb'], 'folder', 'sample.pdf')

    assert failure.value.code == 'ALREADY_ASSOCIATED'
    assert len(queries) == 2
