import hashlib
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.core import AppError
from app.integrations import downloads


@pytest.fixture
def download_environment(monkeypatch):
    settings = SimpleNamespace(allowed_download_hosts=('files.test',), allowed_download_networks=(),
                               max_file_bytes=1024, min_free_bytes=0, download_total_timeout=30)
    monkeypatch.setattr(downloads.socket, 'getaddrinfo',
                        lambda *args, **kwargs: [(2, 1, 6, '', ('93.184.216.34', 443))])
    client = httpx.Client

    def serve(stream, length):
        monkeypatch.setattr(downloads.httpx, 'Client', lambda **kwargs: client(
            transport=httpx.MockTransport(lambda _: httpx.Response(
                200, headers={'content-length': str(length)}, stream=stream))))

    return settings, serve


def long_name(byte_count):
    stem = '文' * ((byte_count - 4) // 3)
    return stem + 'x' * (byte_count - 4 - len(stem.encode('utf-8'))) + '.pdf'


@pytest.mark.parametrize('byte_count', [243, 254, 255])
def test_long_utf8_final_name_downloads_atomically_with_short_temporary_name(
        tmp_path, monkeypatch, download_environment, byte_count):
    settings, serve = download_environment
    serve(httpx.ByteStream(b'content'), 7)
    target = tmp_path / long_name(byte_count)
    temporary_paths = []
    create = downloads.tempfile.NamedTemporaryFile

    def record(**kwargs):
        output = create(**kwargs)
        temporary_paths.append(Path(output.name))
        return output

    monkeypatch.setattr(downloads.tempfile, 'NamedTemporaryFile', record)
    result = downloads.download_file('https://files.test/file', target, settings)
    assert target.name == long_name(byte_count) and target.read_bytes() == b'content'
    assert result == {'size_bytes': 7, 'checksum': hashlib.sha256(b'content').hexdigest()}
    assert len(temporary_paths) == 1
    assert temporary_paths[0].parent == target.parent
    assert len(temporary_paths[0].name.encode('utf-8')) <= 255
    assert set(tmp_path.iterdir()) == {target}


@pytest.mark.parametrize('failure', ['read_error', 'length_mismatch'])
def test_long_name_failed_transfer_leaves_no_partial_or_final_file(tmp_path, download_environment, failure):
    settings, serve = download_environment

    class BrokenStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'partial'
            raise httpx.ReadError('interrupted')

    serve(BrokenStream() if failure == 'read_error' else httpx.ByteStream(b'partial'), 99)
    with pytest.raises(AppError) as error:
        downloads.download_file('https://files.test/file', tmp_path / long_name(255), settings)
    assert error.value.code == ('DOWNLOAD_FAILED' if failure == 'read_error' else 'DOWNLOAD_LENGTH_MISMATCH')
    assert not list(tmp_path.iterdir())


def test_long_name_existing_file_is_not_overwritten(tmp_path, download_environment):
    settings, _ = download_environment
    target = tmp_path / long_name(255)
    target.write_bytes(b'original')
    with pytest.raises(AppError) as error:
        downloads.download_file('https://files.test/file', target, settings)
    assert error.value.code == 'FILE_ALREADY_EXISTS'
    assert target.read_bytes() == b'original' and set(tmp_path.iterdir()) == {target}
