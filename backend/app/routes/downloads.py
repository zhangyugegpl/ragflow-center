"""Read-only exports of tracked container download batches."""

import os
import shutil
import stat
import tempfile
import unicodedata
from pathlib import PurePosixPath
from urllib.parse import quote
from zipfile import ZIP_STORED, ZipFile

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse

from app.core import AppError, public_value
from app.local_storage import complete_local_file, local_folders, storage_path
from app.schemas import Input, Text
from .common import connection, database, file_json
from .local_files import page_rows
from .validation import identifiers, invalid


router = APIRouter()


class ArchiveSelection(Input):
    instance_id: Text
    file_ids: list[Text] | None = None
    all: bool = False


def inventory(db, settings, instance_id):
    connection(db, instance_id, 'ragflow')
    rows = []
    for folder in local_folders(db, settings, instance_id, include_incomplete=True):
        if not folder['path'].startswith('downloads/'):
            continue
        storage_path(settings, folder['path'])
        folder['files'] = [item for item in folder['files'] if not item.import_run_id]
        rows.append(folder)
    return rows


def download_folder(db, settings, identifier, instance_id):
    folder = next((row for row in inventory(db, settings, instance_id) if row['id'] == identifier), None)
    if folder is None:
        raise AppError('NOT_FOUND', '下载批次不存在', 404)
    return folder


def pagination_size(value):
    if value not in {20, 50, 100}:
        invalid('每页数量必须为 20、50 或 100')


@router.get('/downloads/folders')
def folders(request: Request, instance_id: str = Query(..., min_length=1), name: str | None = None,
            page: int = Query(1, ge=1), page_size: int = Query(20), db=Depends(database, scope='function')):
    pagination_size(page_size)
    rows = []
    for folder in inventory(db, request.app.state.settings, instance_id):
        if name and name.casefold() not in folder['name'].casefold():
            continue
        rows.append({key: folder[key] for key in ('id', 'name', 'created_at', 'path', 'workflow_name', 'run_id', 'instance_id')} |
                    {'file_count': len(folder['files']), 'total_bytes': sum(item.size_bytes for item in folder['files'])})
    return public_value(page_rows(rows, page, page_size))


@router.get('/downloads/folders/{id}/files')
def files(id: str, request: Request, instance_id: str = Query(..., min_length=1), name: str | None = None,
          page: int = Query(1, ge=1), page_size: int = Query(20), db=Depends(database, scope='function')):
    pagination_size(page_size)
    settings = request.app.state.settings
    folder = download_folder(db, settings, id, instance_id)
    rows = [item for item in folder['files'] if not name or name.casefold() in item.original_name.casefold()]
    result = page_rows(rows, page, page_size)
    result['items'] = []
    for item in rows[(page - 1) * page_size:page * page_size]:
        storage_path(settings, item.local_path)
        result['items'].append(public_value(file_json(db, item) | {'created_at': item.created_at,
            'extension': PurePosixPath(item.original_name.replace('\\', '/')).suffix.lower(),
            'available': complete_local_file(settings, item)}) | {'local_path': item.local_path})
    return result


def validated_path(settings, item):
    if not isinstance(item.local_path, str) or not item.local_path.startswith('downloads/'):
        raise AppError('INVALID_PATH', '文件不属于容器下载存储目录')
    path = storage_path(settings, item.local_path)
    if not complete_local_file(settings, item):
        raise AppError('LOCAL_FILE_UNAVAILABLE', '下载文件缺失、未完成或大小不符，请检查容器存储', 409)
    return path


def open_download(settings, item):
    path = validated_path(settings, item)
    descriptor, stream = None, None
    try:
        if os.open in os.supports_dir_fd and hasattr(os, 'O_NOFOLLOW'):
            # Open each component without following links, including links swapped after validation.
            parent = os.open(settings.data_dir.resolve(), os.O_RDONLY | os.O_DIRECTORY)
            try:
                parts = item.local_path.split('/')
                for part in parts[:-1]:
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                    os.close(parent)
                    parent = child
                descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
            finally:
                os.close(parent)
        else:
            storage_path(settings, item.local_path)
            descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        stream = os.fdopen(descriptor, 'rb')
        descriptor = None
        details = os.fstat(stream.fileno())
        if not stat.S_ISREG(details.st_mode) or details.st_size != item.size_bytes:
            stream.close()
            raise AppError('LOCAL_FILE_UNAVAILABLE', '下载文件已变化，请刷新后重试', 409)
        return stream
    except OSError:
        if stream is not None:
            stream.close()
        elif descriptor is not None:
            os.close(descriptor)
        raise AppError('LOCAL_FILE_UNAVAILABLE', '下载文件无法读取，请检查容器存储', 409) from None


def friendly_name(value):
    name = unicodedata.normalize('NFC', value.replace('\\', '/').rsplit('/', 1)[-1])
    name = ''.join('_' if char in ':<>"|?*' or unicodedata.category(char).startswith('C') else char for char in name)
    name = name.strip(' .') or 'file'
    return name.encode('utf-8')[:240].decode('utf-8', errors='ignore')


class DownloadResponse(StreamingResponse):
    def __init__(self, stream, name, media_type):
        self.stream = stream
        def chunks():
            while chunk := stream.read(1024 * 1024):
                yield chunk
        super().__init__(chunks(), media_type=media_type, headers={
            'Content-Disposition': "attachment; filename*=UTF-8''" + quote(name, safe=''),
            'Content-Length': str(os.fstat(stream.fileno()).st_size),
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.stream.close()


@router.get('/downloads/files/{id}/content')
def content(id: str, request: Request, instance_id: str = Query(..., min_length=1), db=Depends(database, scope='function')):
    settings = request.app.state.settings
    item = next((item for folder in inventory(db, settings, instance_id) for item in folder['files'] if item.id == id), None)
    if item is None:
        raise AppError('NOT_FOUND', '下载文件不存在', 404)
    return DownloadResponse(open_download(settings, item), friendly_name(item.original_name), 'application/octet-stream')


@router.post('/downloads/folders/{id}/archive')
def archive(id: str, body: ArchiveSelection, request: Request, db=Depends(database, scope='function')):
    if body.all == (body.file_ids is not None):
        invalid('请选择 file_ids 或 all=true，且只能提供一种选择')
    if body.file_ids is not None:
        identifiers(body.file_ids, 'file_ids')
    settings = request.app.state.settings
    folder = download_folder(db, settings, id, body.instance_id)
    known = {item.id: item for item in folder['files']}
    if body.file_ids is not None and set(body.file_ids) - known.keys():
        raise AppError('NOT_FOUND', '所选文件不存在或不属于下载批次', 404)
    selected = sorted((known[identifier] for identifier in body.file_ids) if body.file_ids is not None else known.values(), key=lambda item: item.id)
    if not selected:
        invalid('下载批次没有可导出的文件')
    # Validate the complete selection before creating any archive or response headers.
    for item in selected:
        with open_download(settings, item):
            pass
    temporary = None
    try:
        directory = settings.data_dir.resolve()
        required = sum(item.size_bytes + 1024 for item in selected) + 65536
        if shutil.disk_usage(directory).free < required:
            raise AppError('DOWNLOAD_STORAGE_FAILED', '打包磁盘空间不足，请释放容器存储空间', 507)
        temporary = tempfile.TemporaryFile(dir=directory, prefix='download-', suffix='.zip')
        used = set()
        with ZipFile(temporary, 'w', compression=ZIP_STORED, allowZip64=True) as output:
            for item in selected:
                original = friendly_name(item.original_name)
                name, suffix, count = original, PurePosixPath(original).suffix, 1
                stem = original[:-len(suffix)] if suffix else original
                while name.casefold() in used:
                    count += 1
                    name = f'{stem} ({count}){suffix}'
                used.add(name.casefold())
                with open_download(settings, item) as source, output.open(name, 'w', force_zip64=True) as destination:
                    shutil.copyfileobj(source, destination, length=1024 * 1024)
                    if source.tell() != item.size_bytes:
                        raise AppError('LOCAL_FILE_UNAVAILABLE', '打包期间下载文件已变化，请刷新后重试', 409)
        temporary.seek(0)
        return DownloadResponse(temporary, friendly_name(folder['name']) + '.zip', 'application/zip')
    except BaseException as error:
        if temporary is not None:
            temporary.close()
        if isinstance(error, OSError):
            raise AppError('DOWNLOAD_STORAGE_FAILED', '下载打包失败，请检查磁盘空间与权限', 507) from None
        raise
