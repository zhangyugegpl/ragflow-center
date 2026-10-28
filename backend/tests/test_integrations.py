import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest


def ragflow(handler):
    from app.integrations.ragflow import Ragflow
    remote = Ragflow({"base_url": "https://ragflow.test"}, {"api_key": "private-key"})
    remote.client.close()
    remote.client = httpx.Client(transport=httpx.MockTransport(handler))
    return remote


def test_document_status_uses_list_not_body_download():
    seen = []
    def respond(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"code": 0, "data": {"total": 1, "docs": [{"id": "doc", "name": "x.pdf", "run": "4", "meta_fields": {}}]}})
    with ragflow(respond) as remote:
        document = remote.get_document("kb", "doc")
    assert document["parse_status"] == "FAIL"
    assert seen == ["https://ragflow.test/api/v1/datasets/kb/documents?page=1&page_size=100&orderby=create_time&desc=false&id=doc"]


def test_filtered_empty_file_page_does_not_end_iteration():
    def respond(request):
        page = int(request.url.params["page"])
        items = [{"id": "folder", "type": "folder", "name": "nested"}] if page == 1 else [{"id": "file", "type": "document", "name": "x.pdf", "size": 1, "kbs_info": []}]
        return httpx.Response(200, json={"code": 0, "data": {"files": items, "total": 2}})
    with ragflow(respond) as remote:
        first = remote.files("parent", page_size=1)
        second = remote.files("parent", page=2, page_size=1)
    assert first["items"] == [] and first["has_more"] is True
    assert second["items"][0]["association_verified"] is True


def test_business_error_and_timeout_are_never_remote_write_retried():
    from app.core import AppError
    sent = []
    def respond(request):
        sent.append(request.method)
        raise httpx.ReadTimeout("api-key and body must never appear", request=request)
    with ragflow(respond) as remote:
        with pytest.raises(AppError) as failure:
            remote.submit_parse("kb", ["doc"])
    assert sent == ["POST"]
    assert "api-key" not in str(failure.value)
    with ragflow(lambda request: httpx.Response(200, json={"code": 401, "message": "private-key"})) as remote:
        with pytest.raises(AppError) as failure:
            remote.datasets()
    assert "private-key" not in str(failure.value)


@pytest.mark.parametrize('identifier', ['../other', 'a/b', 'a%2Fb', 'a\\b', '..', 'a\x00b'])
def test_remote_id_cannot_change_route_path(identifier):
    from app.core import AppError
    requests = []
    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={'code': 0, 'data': {'docs': [], 'total': 0}})
    with ragflow(respond) as remote:
        with pytest.raises(AppError):
            remote.documents(identifier)
    assert not requests


def test_incomplete_remote_page_does_not_count_as_finished():
    from app.core import AppError
    def respond(request):
        page = int(request.url.params['page'])
        docs = [{'id': 'doc', 'run': '0'}] if page == 1 else []
        return httpx.Response(200, json={'code': 0, 'data': {'docs': docs, 'total': 200}})
    with ragflow(respond) as remote:
        with pytest.raises(AppError):
            list(remote.iter_documents('kb'))


@pytest.mark.parametrize("old", [False, 0, "{}", [], "missing"])
def test_missing_or_non_object_metadata_never_permits_write(old):
    from app.core import AppError
    sent = []
    def respond(request):
        sent.append(request.method)
        document = {"id": "doc", "name": "x.pdf", "run": "0"}
        if old != "missing":
            document['meta_fields'] = old
        return httpx.Response(200, json={"code": 0, "data": {"total": 1, "docs": [document]}})
    with ragflow(respond) as remote:
        assert remote.read_metadata("kb", "doc")[1] is False
        with pytest.raises(AppError):
            remote.update_metadata("kb", "doc", {"new": "value"})
    assert "PUT" not in sent


@pytest.mark.parametrize('empty', [{}, None])
def test_explicit_empty_metadata_is_verified_and_allows_regular_first_write(empty):
    state, sent = {}, []
    values = {'title': 'First SQL metadata', 'count': 0, 'active': False}
    def respond(request):
        sent.append(request.method)
        if request.method == 'PUT':
            payload = json.loads(request.content)
            assert payload == {'meta_fields': values}
            state.update(payload['meta_fields'])
            return httpx.Response(200, json={'code': 0, 'data': {}})
        assert request.url.params['id'] == 'doc'
        return httpx.Response(200, json={'code': 0, 'data': {'total': 1, 'docs': [
            {'id': 'doc', 'name': 'x.pdf', 'run': '0', 'meta_fields': state.copy() if state else empty}]}})
    with ragflow(respond) as remote:
        assert remote.read_metadata('kb', 'doc') == ({}, True)
        result = remote.update_metadata('kb', 'doc', values)
    assert state == values and result == {'meta_fields': values, 'verified': True, 'skipped': False}
    assert sent == ['GET', 'GET', 'PUT', 'GET']


@pytest.mark.parametrize('readback', [{}, {'new': 'wrong'}, None])
def test_first_metadata_write_still_requires_matching_readback(readback):
    from app.core import AppError
    sent = []
    def respond(request):
        sent.append(request.method)
        if request.method == 'PUT':
            return httpx.Response(200, json={'code': 0, 'data': {}})
        value = readback if 'PUT' in sent else {}
        return httpx.Response(200, json={'code': 0, 'data': {'total': 1, 'docs': [
            {'id': 'doc', 'name': 'x.pdf', 'run': '0', 'meta_fields': value}]}})
    with ragflow(respond) as remote:
        with pytest.raises(AppError) as failure:
            remote.update_metadata('kb', 'doc', {'new': 'value'})
    assert failure.value.code == 'METADATA_READBACK_MISMATCH'
    assert sent.count('PUT') == 1


def test_metadata_merges_scalars_and_preserves_zero_and_false():
    state = {"keep": "old", "number": 3}
    def respond(request):
        if request.method == "PUT":
            payload = json.loads(request.content)
            assert set(payload) == {"meta_fields"}
            state.update(payload["meta_fields"])
            return httpx.Response(200, json={"code": 0, "data": {}})
        return httpx.Response(200, json={"code": 0, "data": {"total": 1, "docs": [{"id": "doc", "run": "0", "meta_fields": state.copy()}]}})
    with ragflow(respond) as remote:
        result = remote.update_metadata("kb", "doc", {"number": 0, "active": False, "keep": "  "})
    assert result["meta_fields"] == {"keep": "old", "number": 0, "active": False}


def test_metadata_zero_to_false_is_a_real_change():
    state = {"active": 0}
    sent = []
    def respond(request):
        sent.append(request.method)
        if request.method == 'PUT':
            state.update(json.loads(request.content)['meta_fields'])
            return httpx.Response(200, json={"code": 0})
        return httpx.Response(200, json={"code": 0, "data": {"total": 1, "docs": [{"id": "doc", "meta_fields": state.copy()}]}})
    with ragflow(respond) as remote:
        result = remote.update_metadata('kb', 'doc', {'active': False})
    assert result['skipped'] is False and state['active'] is False
    assert sent == ['GET', 'PUT', 'GET']


def test_metadata_readback_false_is_not_equal_to_integer_zero():
    from app.core import AppError
    calls = []
    def respond(request):
        calls.append(request.method)
        if request.method == 'PUT':
            return httpx.Response(200, json={"code": 0})
        state = {'active': 1} if len(calls) == 1 else {'active': False}
        return httpx.Response(200, json={"code": 0, "data": {"total": 1, "docs": [{"id": "doc", "meta_fields": state}]}})
    with ragflow(respond) as remote:
        with pytest.raises(AppError) as failure:
            remote.update_metadata('kb', 'doc', {'active': 0})
    assert failure.value.code == 'METADATA_READBACK_MISMATCH'


def test_unsafe_old_array_is_rejected_before_put():
    from app.core import AppError
    sent = []
    def respond(request):
        sent.append(request.method)
        return httpx.Response(200, json={"code": 0, "data": {"total": 1, "docs": [{"id": "doc", "meta_fields": {"tags": ["a,b"]}}]}})
    with ragflow(respond) as remote:
        with pytest.raises(AppError):
            remote.update_metadata("kb", "doc", {"new": "x"})
    assert sent == ["GET"]


@pytest.mark.parametrize("old", [{"tags": [True, 1]}, {"tags": [1, 1.0]}, {"nested": {"secret": "x"}}])
def test_metadata_rejects_values_changed_by_remote_normalizer(old):
    from app.core import AppError
    sent = []
    def respond(request):
        sent.append(request.method)
        return httpx.Response(200, json={"code": 0, "data": {"total": 1, "docs": [{"id": "doc", "meta_fields": old}]}})
    with ragflow(respond) as remote:
        with pytest.raises(AppError):
            remote.update_metadata("kb", "doc", {"new": "x"})
    assert sent == ["GET"]


@pytest.mark.parametrize("associations", [None, [{"kb_id": "old", "document_id": "existing"}]])
def test_first_mapping_blocks_existing_or_unverified_associations(associations):
    from app.core import AppError
    sent = []
    def respond(request):
        sent.append(request.method)
        item = {"id": "file", "name": "x.pdf", "type": "document", "size": 1}
        if associations is not None:
            item["kbs_info"] = associations
        return httpx.Response(200, json={"code": 0, "data": {"files": [item], "total": 1}})
    with ragflow(respond) as remote:
        with pytest.raises(AppError):
            remote.convert("file", ["new"], "parent")
    assert "POST" not in sent


def test_upload_has_flattened_multipart_names(tmp_path):
    local = tmp_path / "file.pdf"
    local.write_bytes(b"content")
    def respond(request):
        if request.url.path.endswith('root_folder'):
            return httpx.Response(200, json={"code": 0, "data": {"root_folder": {"id": "folder"}}})
        assert b'filename="flat.pdf"' in request.content
        assert b'filename="nested/' not in request.content
        return httpx.Response(200, json={"code": 0, "data": [{"id": "file", "name": "flat.pdf", "size": 7}]})
    with ragflow(respond) as remote:
        assert remote.upload("folder", [("nested/flat.pdf", local)])[0]["id"] == "file"


@pytest.mark.parametrize("path", ["../secret", "C:\\secret", "/root/file", "a/../file", "a//file", "a/CON.txt", "a/file:stream"])
def test_relative_paths_reject_escape_and_windows_special_names(path):
    from app.core import AppError
    from app.integrations.downloads import safe_relative_path
    with pytest.raises(AppError):
        safe_relative_path(path)


def test_stable_upload_names_are_safe_distinct_and_byte_bounded():
    from app.integrations.downloads import stable_upload_name
    a = stable_upload_name("nested/" + "文" * 300 + ".pdf", "id-a")
    b = stable_upload_name("nested/" + "文" * 300 + ".pdf", "id-b")
    assert a != b and a.endswith(".pdf") and len(a.encode()) <= 255
    assert "/" not in a and "\\" not in a


def test_download_pins_checked_dns_and_atomically_saves(tmp_path, monkeypatch):
    from app.integrations import downloads
    settings = SimpleNamespace(allowed_download_hosts=("files.test",), allowed_download_networks=(), max_file_bytes=1024, min_free_bytes=0, download_total_timeout=30)
    monkeypatch.setattr(downloads, "get_settings", lambda: settings)
    monkeypatch.setattr(downloads.socket, "getaddrinfo", lambda *args, **kwargs: [(2, 1, 6, "", ("93.184.216.34", 443))])
    original = httpx.Client
    def respond(request):
        assert request.url.host == "93.184.216.34"
        assert request.headers["host"] == "files.test"
        assert request.extensions["sni_hostname"] == "files.test"
        return httpx.Response(200, headers={"content-length": "7"}, stream=httpx.ByteStream(b"content"))
    monkeypatch.setattr(downloads.httpx, "Client", lambda **kwargs: original(transport=httpx.MockTransport(respond)))
    path = tmp_path / "file"
    result = downloads.download_file("https://files.test/file", path)
    assert path.read_bytes() == b"content"
    assert result == {"size_bytes": 7, "checksum": hashlib.sha256(b"content").hexdigest()}
    assert not list(tmp_path.glob("*.part"))


def test_download_rejects_private_dns_and_redirects(tmp_path, monkeypatch):
    from app.core import AppError
    from app.integrations import downloads
    settings = SimpleNamespace(allowed_download_hosts=("files.test",), allowed_download_networks=(), max_file_bytes=1024, min_free_bytes=0, download_total_timeout=30)
    monkeypatch.setattr(downloads, "get_settings", lambda: settings)
    monkeypatch.setattr(downloads.socket, "getaddrinfo", lambda *args, **kwargs: [(2, 1, 6, "", ("127.0.0.1", 443))])
    with pytest.raises(AppError):
        downloads.download_file("https://files.test/file", tmp_path / "file")
    assert not (tmp_path / "file").exists()


def test_download_redirect_rechecks_allowlist_without_following(tmp_path, monkeypatch):
    from app.core import AppError
    from app.integrations import downloads
    settings = SimpleNamespace(allowed_download_hosts=("files.test",), allowed_download_networks=(), max_file_bytes=1024, min_free_bytes=0, download_total_timeout=30)
    monkeypatch.setattr(downloads, "get_settings", lambda: settings)
    monkeypatch.setattr(downloads.socket, "getaddrinfo", lambda *args, **kwargs: [(2, 1, 6, "", ("93.184.216.34", 443))])
    original = httpx.Client
    calls = []
    def respond(request):
        calls.append(request.url.host)
        return httpx.Response(302, headers={"location": "https://untrusted.test/secret"})
    monkeypatch.setattr(downloads.httpx, "Client", lambda **kwargs: original(transport=httpx.MockTransport(respond)))
    with pytest.raises(AppError):
        downloads.download_file("https://files.test/file", tmp_path / "file")
    assert calls == ["93.184.216.34"] and not (tmp_path / "file").exists()


@pytest.mark.parametrize("length, payload, maximum", [("8", b"short", 1024), (None, b"longer than allowed", 4)])
def test_bad_or_oversize_download_leaves_no_file(tmp_path, monkeypatch, length, payload, maximum):
    from app.core import AppError
    from app.integrations import downloads
    settings = SimpleNamespace(allowed_download_hosts=("files.test",), allowed_download_networks=(), max_file_bytes=maximum, min_free_bytes=0, download_total_timeout=30)
    monkeypatch.setattr(downloads, "get_settings", lambda: settings)
    monkeypatch.setattr(downloads.socket, "getaddrinfo", lambda *args, **kwargs: [(2, 1, 6, "", ("93.184.216.34", 443))])
    original = httpx.Client
    headers = {"content-length": length} if length else {}
    monkeypatch.setattr(downloads.httpx, "Client", lambda **kwargs: original(transport=httpx.MockTransport(lambda request: httpx.Response(200, headers=headers, stream=httpx.ByteStream(payload)))))
    with pytest.raises(AppError):
        downloads.download_file("https://files.test/file", tmp_path / "file")
    assert not list(tmp_path.iterdir())


def test_cloud_metadata_is_blocked_even_in_explicit_network(tmp_path, monkeypatch):
    from app.core import AppError
    from app.integrations import downloads
    settings = SimpleNamespace(allowed_download_hosts=("files.test",), allowed_download_networks=("100.64.0.0/10",), max_file_bytes=1024, min_free_bytes=0, download_total_timeout=30)
    monkeypatch.setattr(downloads, "get_settings", lambda: settings)
    monkeypatch.setattr(downloads.socket, "getaddrinfo", lambda *args, **kwargs: [(2, 1, 6, "", ("100.100.100.200", 443))])
    with pytest.raises(AppError):
        downloads._download_target("https://files.test/file", settings)


def test_model_sends_only_redacted_summary_and_validates_output(monkeypatch):
    from app.integrations import model
    original = httpx.Client
    def respond(request):
        assert request.url.path == "/v1/chat/completions"
        payload = json.loads(request.content)
        assert "tools" not in payload
        assert "private-key" not in request.content.decode()
        assert "secret body" not in request.content.decode()
        assert "hidden text" not in request.content.decode()
        assert "TOPSECRET" not in request.content.decode()
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"possible_causes": ["格式错误"], "suggested_steps": ["检查文件"], "retry_after_fix": True})}}]})
    monkeypatch.setattr(model.httpx, "Client", lambda **kwargs: original(transport=httpx.MockTransport(respond)))
    result = model.analyze({"base_url": "https://model.test/v1", "model": "model"}, {"api_key": "private-key"}, {"name": "x.pdf", "size_bytes": 7, "body": "secret body", "progress_msg": "ValueError: hidden text password=TOPSECRET api_key=private-key"})
    assert result["retry_after_fix"] is True


def test_model_rejects_non_boolean_retry(monkeypatch):
    from app.core import AppError
    from app.integrations import model
    original = httpx.Client
    def respond(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"possible_causes":["x"],"suggested_steps":["y"],"retry_after_fix":"yes"}'}}]})
    monkeypatch.setattr(model.httpx, "Client", lambda **kwargs: original(transport=httpx.MockTransport(respond)))
    with pytest.raises(AppError):
        model.test_model({"base_url": "https://model.test/v1", "model": "model"}, {"api_key": "key"})
