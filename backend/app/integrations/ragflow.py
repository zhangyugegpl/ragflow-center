import math
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import httpx

from ..core import AppError, redact
from .common import base_url, tls_context


_STATUS = {'0': 'UNSTART', '1': 'RUNNING', '2': 'CANCEL', '3': 'DONE', '4': 'FAIL', '5': 'SCHEDULE'}


def _id(value):
    if not isinstance(value, str) or not value or len(value) > 200 or value in {'.', '..'} or any(ord(char) < 32 or char in '/\\%?#' for char in value):
        raise AppError('INVALID_REMOTE_ID', '远端 ID 必须为非空字符串')
    return quote(value, safe='')


def _page(items, page, page_size, total=None, raw_count=None):
    if total is not None and (type(total) is not int or total < 0):
        raise AppError('REMOTE_RESPONSE_INVALID', '远端分页总数非法', 502)
    has_more = page * page_size < total if total is not None else (len(items) if raw_count is None else raw_count) >= page_size
    return {'items': items, 'page': page, 'page_size': page_size, 'total': total, 'has_more': has_more, '_remote_total': total, '_raw_count': len(items) if raw_count is None else raw_count}


def _pagination(page, page_size):
    if type(page) is not int or page < 1 or type(page_size) is not int or not 1 <= page_size <= 100:
        raise AppError('INVALID_PAGINATION', '分页页码为正整数，每页 1 至 100 项')


def _items(value):
    if not isinstance(value, list) or any(not isinstance(item, dict) or not isinstance(item.get('id'), str) or not item['id'] for item in value):
        raise AppError('REMOTE_RESPONSE_INVALID', '远端列表结构或 ID 非法', 502)
    return value


def _safe_old_metadata(value):
    def scalar(item):
        return item is None or isinstance(item, (str, bool)) or type(item) is int and -(2 ** 63) <= item < 2 ** 63 or type(item) is float and math.isfinite(item)
    if not isinstance(value, dict):
        return False
    for key, item in value.items():
        if not isinstance(key, str) or not key:
            return False
        if isinstance(item, list):
            if not all(scalar(entry) for entry in item) or len(dict.fromkeys(item)) != len(item):
                return False
            if any(isinstance(entry, str) and (entry != entry.strip() or any(char in entry for char in '、,，;；|')) for entry in item):
                return False
        elif not scalar(item):
            return False
    return True


def metadata_equal(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(metadata_equal(value, right[key]) for key, value in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(metadata_equal(a, b) for a, b in zip(left, right))
    return left == right


def metadata_contains(actual, intended):
    """Force writes verify mapped keys; v0.24 backends may retain other old keys."""
    return (isinstance(actual, dict) and isinstance(intended, dict) and bool(intended)
            and all(key in actual and metadata_equal(actual[key], value) for key, value in intended.items()))


def _merge_metadata(old, values):
    if not isinstance(values, dict):
        raise AppError('INVALID_METADATA', '元数据必须为平铺对象')
    merged = old.copy()
    for key, value in values.items():
        if value is None or isinstance(value, str) and not value.strip():
            continue
        if not isinstance(key, str) or not key.strip() or isinstance(value, (dict, list)) or not _safe_old_metadata({key: value}):
            raise AppError('INVALID_METADATA', '新元数据仅接受可保真标量')
        merged[key] = value
    return merged


class Ragflow:
    """RAGFlow v0.24.0 only. Remote writes are sent once; uncertainty is the worker's responsibility."""
    def __init__(self, config, secrets, settings=None):
        self.base = base_url(config) + '/api/v1'
        self.key = secrets.get('api_key', '')
        self.before_read = None
        self.before_write = None
        if not isinstance(self.key, str) or not self.key:
            raise AppError('CREDENTIAL_REQUIRED', '请配置 RAGFlow API Key')
        self.client = httpx.Client(trust_env=False, follow_redirects=False, verify=tls_context(config, settings), timeout=httpx.Timeout(60, connect=10))

    def close(self):
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _request(self, method, path, **kwargs):
        method = method.upper()
        if method in {'GET', 'HEAD'} and self.before_read is not None:
            self.before_read()
        if method not in {'GET', 'HEAD'} and self.before_write is not None:
            self.before_write()
        context = f'RAGFlow {method} {path}'
        try:
            response = self.client.request(method, self.base + path, headers={'Authorization': 'Bearer ' + self.key}, **kwargs)
            if not 200 <= response.status_code < 300:
                raise AppError('RAGFLOW_HTTP_ERROR', f'{context} 返回 HTTP {response.status_code}', 502,
                               http_status=response.status_code, retry_after=response.headers.get('Retry-After'),
                               request_rejected=400 <= response.status_code < 500, request_method=method)
            result = response.json()
        except httpx.TimeoutException:
            raise AppError('RAGFLOW_TIMEOUT', f'{context} 请求超时', 504) from None
        except (httpx.HTTPError, ValueError):
            raise AppError('RAGFLOW_RESPONSE_INVALID', f'{context} 网络或响应异常', 502) from None
        if not isinstance(result, dict) or type(result.get('code')) is not int:
            raise AppError('RAGFLOW_RESPONSE_INVALID', f'{context} 缺少有效业务 code', 502)
        if result['code'] != 0:
            reason = redact(str(result.get('message') or result.get('msg') or '远端未提供具体原因').replace(self.key, '[REDACTED]'))
            raise AppError('RAGFLOW_BUSINESS_ERROR', f'{context} 失败（code={result["code"]}）：{reason}', 502,
                           request_rejected=True, request_method=method,
                           retryable=True if method == 'POST' and path.endswith('/chunks') else None)
        return result

    def test(self):
        self.datasets(page_size=1)
        return {'ok': True, 'checks': ['authentication', 'datasets_read'], 'error': None, 'checked_at': datetime.now(timezone.utc).isoformat()}

    def datasets(self, page=1, page_size=20, name=None):
        _pagination(page, page_size)
        params = {'page': page, 'page_size': page_size, 'orderby': 'create_time', 'desc': 'false'}
        if name:
            params['name'] = name
        result = self._request('GET', '/datasets', params=params)
        data = _items(result.get('data'))
        return _page([{'id': item['id'], 'name': item.get('name', '')} for item in data], page, page_size, result.get('total'))

    def root_folder(self):
        value = self._request('GET', '/file/root_folder').get('data')
        folder = value.get('root_folder') if isinstance(value, dict) else None
        if not isinstance(folder, dict) or not folder.get('id'):
            raise AppError('REMOTE_RESPONSE_INVALID', 'RAGFlow 根目录响应非法', 502)
        return folder

    def _file_page(self, parent_id, page, page_size, name=None):
        _pagination(page, page_size)
        params = {'parent_id': parent_id, 'page': page, 'page_size': page_size, 'orderby': 'create_time', 'desc': 'false'}
        if name:
            params['keywords'] = name
        data = self._request('GET', '/file/list', params=params).get('data')
        if not isinstance(data, dict):
            raise AppError('REMOTE_RESPONSE_INVALID', 'RAGFlow 文件列表响应非法', 502)
        return _items(data.get('files')), data.get('total')

    def folders(self, parent_id=None, page=1, page_size=20):
        parent_id = parent_id or self.root_folder()['id']
        data, total = self._file_page(parent_id, page, page_size)
        folders = [{'id': item['id'], 'name': item.get('name', ''), 'parent_id': item.get('parent_id', parent_id)} for item in data if item.get('type') == 'folder']
        result = _page(folders, page, page_size, total, len(data))
        result.update(parent_id=parent_id, total=None)
        return result

    def files(self, folder_id, page=1, page_size=20, name=None):
        _id(folder_id)
        data, total = self._file_page(folder_id, page, page_size, name)
        items = []
        for item in data:
            if item.get('type') == 'folder':
                continue
            associations = item.get('kbs_info')
            verified = isinstance(associations, list) and all(isinstance(entry, dict) and isinstance(entry.get('kb_id'), str) and entry['kb_id'] and isinstance(entry.get('document_id'), str) and entry['document_id'] for entry in associations)
            items.append({'id': item['id'], 'name': item.get('name', ''), 'size_bytes': item.get('size'), 'associations': [{'dataset_id': entry['kb_id'], 'document_id': entry['document_id']} for entry in associations] if verified else [], 'association_verified': verified, '_raw': item})
        result = _page(items, page, page_size, total, len(data))
        result['total'] = None  # The remote total includes folders; continuation uses that unfiltered total.
        return result

    def documents(self, dataset_id, page=1, page_size=20, document_id=None, name=None, parse_status=None):
        _pagination(page, page_size)
        params = {'page': page, 'page_size': page_size, 'orderby': 'create_time', 'desc': 'false'}
        if document_id:
            _id(document_id)
            params['id'] = document_id
        if name:
            params['keywords'] = name
        if parse_status:
            if parse_status not in set(_STATUS.values()):
                raise AppError('INVALID_PARSE_STATUS', '解析状态非法')
            params['run'] = '5' if parse_status == 'SCHEDULE' else parse_status
        data = self._request('GET', '/datasets/' + _id(dataset_id) + '/documents', params=params).get('data')
        if not isinstance(data, dict):
            raise AppError('REMOTE_RESPONSE_INVALID', 'RAGFlow 文档列表响应非法', 502)
        observed_at = datetime.now(timezone.utc).isoformat()
        items = []
        for item in _items(data.get('docs')):
            raw_status = item.get('run')
            status = _STATUS.get(str(raw_status), raw_status if raw_status in _STATUS.values() else 'UNKNOWN')
            items.append({'dataset_id': dataset_id, 'document_id': item['id'], 'id': item['id'], 'name': item.get('name', ''), 'size_bytes': item.get('size'), 'parse_status': status, 'raw_parse_status': raw_status, 'progress': item.get('progress'), 'progress_msg': redact(item.get('progress_msg', '')).replace(self.key, '[REDACTED]'), 'observed_at': observed_at, 'ready_to_parse': None, '_raw': item})
        return _page(items, page, page_size, data.get('total'))

    def _iterate(self, method, *args, **kwargs):
        seen = set()
        page = 1
        count = 0
        expected = None
        while True:
            result = method(*args, page=page, page_size=100, **kwargs)
            if expected is None:
                expected = result['_remote_total']
            elif result['_remote_total'] != expected:
                raise AppError('REMOTE_PAGINATION_CHANGED', '远端列表总数在分页过程中变化，请重新查询', 502)
            count += result['_raw_count']
            for item in result['items']:
                key = item['id']
                if key in seen:
                    raise AppError('REMOTE_PAGINATION_CHANGED', '远端列表分页中出现重复 ID，请稍后重新查询', 502)
                seen.add(key)
                yield item
            if not result['has_more']:
                if expected is not None and count != expected:
                    raise AppError('REMOTE_QUERY_INCOMPLETE', '远端分页结果不足总数，拒绝使用不完整的状态或关联', 502)
                return
            page += 1

    def iter_datasets(self):
        return self._iterate(self.datasets)

    def iter_documents(self, dataset_id, parse_status=None):
        return self._iterate(self.documents, dataset_id, parse_status=parse_status)

    def iter_files(self, folder_id, name=None):
        return self._iterate(self.files, folder_id, name=name)

    def find_file(self, folder_id, file_id, name=None):
        _id(folder_id)
        _id(file_id)
        matches = [item for item in self.iter_files(folder_id, name=name) if item['id'] == file_id]
        if not matches and name:
            matches = [item for item in self.iter_files(folder_id) if item['id'] == file_id]
        if len(matches) != 1 or not matches[0]['association_verified']:
            raise AppError('ASSOCIATION_UNVERIFIED', '文件关联无法完整核实，禁止首次映射')
        return matches[0]

    def get_document(self, dataset_id, document_id):
        result = self.documents(dataset_id, page_size=100, document_id=document_id)
        matches = [item for item in result['items'] if item['document_id'] == document_id]
        if len(matches) != 1 or result['has_more']:
            raise AppError('INVALID_DOCUMENT_ID', '文档不属于指定知识库或不能唯一核实', 404)
        return matches[0]

    def ensure_folder(self, folder_id):
        root = self.root_folder()['id']
        if root == folder_id:
            return
        pending, visited = [root], set()
        while pending:
            parent = pending.pop()
            if parent in visited:
                continue
            visited.add(parent)
            page = 1
            while True:
                data = self.folders(parent, page=page, page_size=100)
                for folder in data['items']:
                    if folder['id'] == folder_id:
                        return
                    pending.append(folder['id'])
                if not data['has_more']:
                    break
                page += 1
        raise AppError('INVALID_FOLDER_ID', '文件夹不在所选实例可访问目录内', 404)

    def create_folder(self, name, parent_id=None):
        if not isinstance(name, str) or not name.strip() or any(char in name for char in '/\\\x00') or len(name.encode()) > 255:
            raise AppError('INVALID_FOLDER_NAME', '文件夹名称非法')
        if parent_id:
            self.ensure_folder(parent_id)
        payload = {'name': name, 'type': 'folder'}
        if parent_id:
            payload['parent_id'] = parent_id
        data = self._request('POST', '/file/create', json=payload).get('data')
        if not isinstance(data, dict) or not data.get('id'):
            raise AppError('REMOTE_RESPONSE_INVALID', '创建文件夹结果不明，须核对', 502)
        return data

    def upload(self, folder_id, paths):
        if not paths or len(paths) > 10:
            raise AppError('INVALID_UPLOAD_BATCH', '每次上传 1 至 10 份文件')
        _id(folder_id)
        self.ensure_folder(folder_id)
        with ExitStack() as stack:
            files = []
            for name, path in paths:
                name = str(name).replace('\\', '/').rsplit('/', 1)[-1]
                if not name or name in {'.', '..'} or any(ord(char) < 32 for char in name) or len(name.encode()) > 255:
                    raise AppError('INVALID_FILE_NAME', '上传文件名非法')
                files.append(('file', (name, stack.enter_context(Path(path).open('rb')), 'application/octet-stream')))
            data = self._request('POST', '/file/upload', data={'parent_id': folder_id}, files=files).get('data')
        return _items(data)

    def convert(self, file_id, dataset_ids, folder_id, file_name=None):
        _id(file_id)
        _id(folder_id)
        if not dataset_ids or len(dataset_ids) != len(set(dataset_ids)):
            raise AppError('INVALID_DATASET_IDS', '首次映射需要不重复的完整知识库集合')
        for dataset_id in dataset_ids:
            _id(dataset_id)
        # v0.24 parent_folder rejects token_required's tenant_id; file/list scopes both tenant and parent.
        item = self.find_file(folder_id, file_id, file_name)
        if item['associations']:
            raise AppError('ALREADY_ASSOCIATED', '文件已有知识库关联，禁止重映射', 409)
        visible = {item['id'] for item in self.iter_datasets()}
        if not set(dataset_ids) <= visible:
            raise AppError('INVALID_DATASET_IDS', '目标知识库不在所选实例可访问范围')
        data = self._request('POST', '/file/convert', json={'file_ids': [file_id], 'kb_ids': dataset_ids}).get('data')
        if (not isinstance(data, list) or any(not isinstance(item, dict) or item.get('file_id') != file_id
                or item.get('kb_id') not in dataset_ids or not isinstance(item.get('document_id'), str)
                or not item['document_id'] for item in data)
                or len({item['kb_id'] for item in data}) != len(data)
                or len({item['document_id'] for item in data}) != len(data)):
            raise AppError('REMOTE_RESPONSE_INVALID', '首次映射响应不完整，须核对目标关联', 502)
        for item in data:
            _id(item['document_id'])
        return data

    def read_metadata(self, dataset_id, document_id):
        raw = self.get_document(dataset_id, document_id)['_raw']
        if 'meta_fields' not in raw:
            return {}, False
        value = raw['meta_fields']
        # Explicit null and {} follow the agreed empty-metadata contract; missing does not.
        if value is None:
            return {}, True
        return (value, True) if isinstance(value, dict) else ({}, False)

    def overwrite_metadata(self, dataset_id, document_id, values):
        """Explicitly overwrite mapped fields without requiring an old-value read."""
        merged = _merge_metadata({}, values)
        if not merged:
            raise AppError('INVALID_METADATA', '强制覆盖需要至少一个有效元数据值')
        self.get_document(dataset_id, document_id)
        self._request('PUT', '/datasets/' + _id(dataset_id) + '/documents/' + _id(document_id), json={'meta_fields': merged})
        actual, verified = self.read_metadata(dataset_id, document_id)
        if not verified or not metadata_contains(actual, merged):
            raise AppError('METADATA_READBACK_MISMATCH', '强制覆盖后未能完整确认元数据，保留已发送状态等待核对', 502)
        return {'meta_fields': merged, 'verified': True, 'skipped': False}

    def initialize_metadata(self, dataset_id, document_id, values):
        """First write for a proven new or explicitly empty target; never read old values as a gate."""
        intended = _merge_metadata({}, values)
        if not intended:
            raise AppError('INVALID_METADATA', '首次元数据写入需要至少一个有效映射值')
        self._request('PUT', '/datasets/' + _id(dataset_id) + '/documents/' + _id(document_id),
                      json={'meta_fields': intended})
        actual, verified = self.read_metadata(dataset_id, document_id)
        if not verified or not metadata_contains(actual, intended):
            raise AppError('METADATA_READBACK_MISMATCH', '首次元数据写入结果未确认，保留已发送状态等待只读核对', 502)
        return {'meta_fields': intended, 'verified': True, 'skipped': False}

    def update_metadata(self, dataset_id, document_id, values):
        old, verified = self.read_metadata(dataset_id, document_id)
        if not verified:
            raise AppError('METADATA_UNVERIFIED', '旧元数据字段缺失或不是对象，无法确认安全更新')
        if not _safe_old_metadata(old):
            raise AppError('UNSAFE_OLD_METADATA', '旧元数据含不能保真往返的对象、数组或数值，拒绝更新')
        merged = _merge_metadata(old, values)
        unchanged = metadata_equal(merged, old)
        if not unchanged:
            self._request('PUT', '/datasets/' + _id(dataset_id) + '/documents/' + _id(document_id), json={'meta_fields': merged})
            actual, verified = self.read_metadata(dataset_id, document_id)
            if not verified or not metadata_equal(actual, merged):
                raise AppError('METADATA_READBACK_MISMATCH', '元数据写入后回读不一致，须核对', 502)
        return {'meta_fields': merged, 'verified': True, 'skipped': unchanged}

    def submit_parse(self, dataset_id, document_ids):
        if not document_ids or len(document_ids) > 10 or len(document_ids) != len(set(document_ids)):
            raise AppError('INVALID_PARSE_BATCH', '每次解析须为 1 至 10 个不重复文档 ID')
        for document_id in document_ids:
            _id(document_id)
        return self._request('POST', '/datasets/' + _id(dataset_id) + '/chunks', json={'document_ids': document_ids}).get('data')
