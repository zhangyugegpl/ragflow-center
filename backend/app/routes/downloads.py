"""Exports and local-only deletion of tracked container download batches."""

import os
import shutil
import stat
import tempfile
import unicodedata
from contextlib import ExitStack
from pathlib import PurePosixPath
from urllib.parse import quote
from uuid import uuid4
from zipfile import ZIP_STORED, ZipFile

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.concurrency import resource_locks
from app.core import ACTIVE_RUNS, AppError, public_value
from app.local_storage import complete_local_file, local_folders, storage_path
from app.models import File, Operation, Run, Workflow, now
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


def deletion_selection(folder, body):
    if body.all == (body.file_ids is not None):
        invalid('请选择 file_ids 或 all=true，且只能提供一种选择')
    if body.file_ids is not None:
        identifiers(body.file_ids, 'file_ids')
    known = {item.id: item for item in folder['files']}
    if body.file_ids is not None and set(body.file_ids) - known.keys():
        raise AppError('NOT_FOUND', '所选文件不存在或不属于下载批次', 404)
    return sorted((known[key] for key in body.file_ids) if body.file_ids is not None else known.values(), key=lambda item: item.id)


def has_reference(value, references):
    if isinstance(value, dict):
        return any(has_reference(item, references) for item in value.values())
    if isinstance(value, list):
        return any(has_reference(item, references) for item in value)
    return isinstance(value, str) and value in references


def deletion_busy(db, folder, selected):
    ids = {item.id for item in selected}
    workflows = {item.workflow_id for item in selected if item.workflow_id}
    owner = db.get(Run, folder['run_id']) if folder['run_id'] else None
    if owner and owner.workflow_id:
        workflows.add(owner.workflow_id)
    # Run creation locks Workflow before File; do not wait in the reverse order during deletion.
    try:
        list(db.scalars(select(Workflow).where(Workflow.id.in_(workflows)).order_by(Workflow.id).with_for_update(nowait=True)))
    except OperationalError as error:
        if getattr(error.orig, 'sqlstate', None) == '55P03':
            raise AppError('DOWNLOAD_FILE_BUSY', '相关工作流正在被其他操作使用，请稍后重试删除', 409) from None
        raise
    operations = list(db.scalars(select(Operation).where(Operation.file_id.in_(ids))))
    references = ids | {item.local_path for item in selected} | {op.id for op in operations}
    active = list(db.scalars(select(Run).where(Run.status.in_(ACTIVE_RUNS)).execution_options(populate_existing=True)))
    busy = any(item.receive_status == 'RECEIVING' for item in selected)
    for run in active:
        busy |= (run.id == folder['run_id'] or run.workflow_id in workflows
                 or any(op.run_id == run.id for op in operations)
                 or has_reference(run.input_snapshot, references) or has_reference(run.config_snapshot, references)
                 or (run.input_snapshot or {}).get('source_run_id') == folder['run_id'] and folder['run_id'] is not None)
    busy |= any(op.step in {'download', 'upload'} and op.status in {'RUNNING', 'UNKNOWN'} for op in operations)
    if busy:
        raise AppError('DOWNLOAD_FILE_BUSY', '下载文件被活动下载、上传、接收或排队任务占用，请等待任务结束后再删除', 409)


class DeletionStorage:
    """Pin parents while staging; never follow links or recursively remove a path."""

    def __init__(self, settings):
        self.settings = settings
        self.root = settings.data_dir.resolve()
        self.stack = ExitStack()
        self.directories = {}
        self.closers = {}
        self.identities = {}
        self.posix = os.open in os.supports_dir_fd and hasattr(os, 'O_NOFOLLOW')
        self.staged, self.removed = [], []
        self.quarantine = None

    def __enter__(self):
        if self.directory('') is None:
            raise OSError('storage root disappeared')
        return self

    def __exit__(self, *error):
        self.stack.close()

    def directory(self, relative):
        if relative in self.directories:
            return self.directories[relative]
        path = storage_path(self.settings, relative) if relative else self.root
        if relative:
            parent, _, name = relative.rpartition('/')
            parent_handle = self.directory(parent)
            if parent_handle is None:
                self.directories[relative] = None
                return None
        try:
            if self.posix:
                handle = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_handle) if relative else os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                close = lambda: os.close(handle)
            elif os.name == 'nt':
                # Deny FILE_SHARE_DELETE on every ancestor so a junction cannot replace it mid-request.
                import ctypes
                from ctypes import wintypes
                kernel = ctypes.WinDLL('kernel32', use_last_error=True)
                kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                               wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
                kernel.CreateFileW.restype = wintypes.HANDLE
                kernel.CloseHandle.argtypes = [wintypes.HANDLE]
                kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
                handle = kernel.CreateFileW(str(path), 0, 3, None, 3, 0x02200000, None)
                if handle == wintypes.HANDLE(-1).value:
                    raise ctypes.WinError(ctypes.get_last_error())
                close = lambda: kernel.CloseHandle(handle)
                class Attributes(ctypes.Structure):
                    _fields_ = [('attributes', wintypes.DWORD), ('tag', wintypes.DWORD)]
                details = Attributes()
                if not kernel.GetFileInformationByHandleEx(handle, 9, ctypes.byref(details), ctypes.sizeof(details)):
                    close()
                    raise ctypes.WinError(ctypes.get_last_error())
                if details.attributes & 0x400 or not details.attributes & 0x10:
                    close()
                    raise AppError('INVALID_PATH', '删除目录包含链接或非常规目录')
            else:
                raise AppError('DOWNLOAD_DELETE_UNSUPPORTED', '当前系统不支持安全删除，请使用 Linux 或 Windows 容器存储', 409)
        except FileNotFoundError:
            self.directories[relative] = None
            return None
        self.directories[relative] = handle
        details = os.fstat(handle) if self.posix else path.lstat()
        self.identities[relative] = (details.st_dev, details.st_ino)
        closed = False
        def close_once():
            nonlocal closed
            if not closed:
                closed = True
                close()
        self.closers[relative] = close_once
        self.stack.callback(close_once)
        return handle

    def details(self, relative, name):
        handle = self.directory(relative)
        if handle is None:
            return None
        try:
            details = os.stat(name, dir_fd=handle, follow_symlinks=False) if self.posix else (self.root / relative / name).lstat()
        except FileNotFoundError:
            return None
        if (not stat.S_ISREG(details.st_mode) or getattr(details, 'st_file_attributes', 0) & 0x400):
            raise AppError('INVALID_PATH', '下载目录包含链接、子目录或非常规文件，未删除任何文件')
        return details

    def names(self, relative):
        handle = self.directory(relative)
        if handle is None:
            return []
        return os.listdir(handle) if self.posix else os.listdir(self.root / relative)

    def rename(self, source, name, destination, new_name):
        if self.posix:
            source_handle, destination_handle = self.directory(source), self.directory(destination)
            if source_handle is None or destination_handle is None:
                raise OSError('storage directory disappeared')
            os.rename(name, new_name, src_dir_fd=source_handle, dst_dir_fd=destination_handle)
        else:
            os.rename(self.root / source / name, self.root / destination / new_name)

    def verify_directories(self):
        for relative, handle in self.directories.items():
            if handle is None:
                continue
            try:
                if self.posix and relative:
                    parent, _, name = relative.rpartition('/')
                    details = os.stat(name, dir_fd=self.directory(parent), follow_symlinks=False)
                else:
                    details = (self.root / relative).lstat()
                if (not stat.S_ISDIR(details.st_mode) or getattr(details, 'st_file_attributes', 0) & 0x400
                        or (details.st_dev, details.st_ino) != self.identities[relative]):
                    raise OSError('directory changed')
            except OSError:
                raise AppError('DOWNLOAD_FILE_CHANGED', '删除期间目录已变化，请刷新后重试', 409) from None

    def stage(self, plans):
        self.verify_directories()
        if not plans:
            return
        quarantine = '.download-delete-' + uuid4().hex
        if self.posix:
            os.mkdir(quarantine, 0o700, dir_fd=self.directory(''))
        else:
            (self.root / quarantine).mkdir(mode=0o700)
        self.quarantine = quarantine
        self.directory(self.quarantine)
        for relative, name, details in plans:
            target = str(len(self.staged))
            self.rename(relative, name, self.quarantine, target)
            self.staged.append((relative, name, target, details))
            moved = self.details(self.quarantine, target)
            if moved is None or (moved.st_dev, moved.st_ino) != (details.st_dev, details.st_ino):
                raise AppError('DOWNLOAD_FILE_CHANGED', '删除期间文件已变化，请刷新后重试', 409)
        self.verify_directories()

    def remove_directory(self, relative):
        handle = self.directory(relative)
        if handle is None:
            return
        if self.posix:
            parent, _, name = relative.rpartition('/')
            # rmdir never follows a replaced final symlink and refuses a nonempty directory.
            actual = os.stat(name, dir_fd=self.directory(parent), follow_symlinks=False)
            pinned = os.fstat(handle)
            if not stat.S_ISDIR(actual.st_mode) or (actual.st_dev, actual.st_ino) != (pinned.st_dev, pinned.st_ino):
                raise AppError('DOWNLOAD_FILE_CHANGED', '删除期间目录已变化，请刷新后重试', 409)
            os.rmdir(name, dir_fd=self.directory(parent))
        else:
            self.closers[relative]()
            self.directories.pop(relative)
            storage_path(self.settings, relative).rmdir()
        self.removed.append(relative)
        self.directories.pop(relative, None)

    def restore(self):
        for relative in self.removed:
            path = storage_path(self.settings, relative)
            path.mkdir(exist_ok=False)
            self.directory(relative)
        for relative, name, target, _ in reversed(self.staged):
            if self.details(relative, name) is not None:
                raise AppError('DOWNLOAD_DELETE_RESTORE_FAILED', '删除失败且原文件位置已被占用，原文件保留在隔离目录，请检查容器存储', 500)
            self.rename(self.quarantine, target, relative, name)
        self.staged.clear()
        if self.quarantine:
            self.remove_directory(self.quarantine)

    def purge(self):
        for _, _, name, expected in self.staged:
            details = self.details(self.quarantine, name)
            if details is None or (details.st_dev, details.st_ino) != (expected.st_dev, expected.st_ino):
                raise OSError('quarantined body changed')
            if self.posix:
                os.unlink(name, dir_fd=self.directory(self.quarantine))
            else:
                (self.root / self.quarantine / name).unlink()
        if self.quarantine:
            self.remove_directory(self.quarantine)


@router.delete('/downloads/folders/{id}')
def delete_folder(id: str, body: ArchiveSelection, request: Request, db=Depends(database, scope='function')):
    settings = request.app.state.settings
    folder = download_folder(db, settings, id, body.instance_id)
    selected = deletion_selection(folder, body)
    keys = ['download-folder:' + folder['path']] + [prefix + item.id for item in selected for prefix in ('file:', 'receive:')]
    with resource_locks(db, keys):
        # Re-read after waiting, then lock the same File rows used by cross-instance reuse.
        selected_ids = {item.id for item in selected}
        list(db.scalars(select(File).where(File.id.in_(selected_ids)).order_by(File.id).with_for_update().execution_options(populate_existing=True)))
        folder = download_folder(db, settings, id, body.instance_id)
        selected = deletion_selection(folder, body)
        if selected_ids != {item.id for item in selected}:
            raise AppError('DOWNLOAD_FILE_CHANGED', '下载批次已变化，请刷新后重试', 409)
        deletion_busy(db, folder, selected)
        owner = db.get(Run, folder['run_id']) if folder['run_id'] else None
        frozen = owner and (owner.result or {}).get('download_folder')
        paths = {item.local_path for item in selected}
        parents = {folder['path']}
        for relative in paths:
            storage_path(settings, relative)
            parts = relative.split('/')
            if (len(parts) != 3 or parts[0] != 'downloads'
                    or frozen and str(PurePosixPath(relative).parent) != folder['path']):
                raise AppError('INVALID_PATH', '文件不属于该下载批次的本地目录')
            parents.add(str(PurePosixPath(relative).parent))
        references = list(db.scalars(select(File).where(File.local_path.is_not(None))))
        if any(item.id not in selected_ids and (item.local_path in paths or body.all
               and str(PurePosixPath(item.local_path).parent) in parents) for item in references):
            raise AppError('DOWNLOAD_FILE_SHARED', '文件路径仍被未选文件或其他实例引用，请先处理共享引用，未删除任何文件', 409)
        deletion_id, stamp = uuid4().hex, now().isoformat()
        committed = False
        try:
            with DeletionStorage(settings) as storage:
                try:
                    plans = []
                    for parent in sorted(parents):
                        names = storage.names(parent) if body.all else sorted(PurePosixPath(path).name for path in paths if str(PurePosixPath(path).parent) == parent)
                        for name in names:
                            details = storage.details(parent, name)
                            if details is not None:
                                plans.append((parent, name, details))
                    deleted_bytes = sum(details.st_size for _, _, details in plans)
                    storage.stage(plans)
                    deleted_directories = []
                    for parent in sorted(parents):
                        if not storage.names(parent):
                            storage.remove_directory(parent)
                            deleted_directories.append(parent)
                        elif body.all:
                            raise AppError('DOWNLOAD_FILE_CHANGED', '删除期间目录出现新文件，请刷新后重试', 409)
                    folder_deleted = len(deleted_directories) == len(parents)
                    for item in selected:
                        item.local_path, item.receive_status, item.received_bytes = None, 'DELETED', 0
                        item.error = {'code': 'LOCAL_FILE_DELETED', 'message': '本地下载文件已删除，运行历史和远端关联保留',
                                      'deleted_at': stamp, 'deletion_id': deletion_id}
                    if owner and (body.all or len(selected) == len(folder['files'])):
                        owner.result = {**(owner.result or {}), 'download_folder_deleted_at': stamp}
                    storage.verify_directories()
                    try:
                        db.commit()
                        committed = True
                    except Exception:
                        db.rollback()
                        # A lost acknowledgement can happen after the database actually committed.
                        with request.app.state.session_factory() as independent:
                            committed = bool(selected) and all((independent.get(File, identifier).error or {}).get('deletion_id') == deletion_id for identifier in selected_ids)
                            if not selected and owner:
                                persisted = independent.get(Run, owner.id)
                                committed = (persisted.result or {}).get('download_folder_deleted_at') == stamp
                        raise AppError('DOWNLOAD_DELETE_COMMIT_FAILED', '删除提交失败，请刷新确认库存；未确认清理的文件保留在本地隔离目录', 500) from None
                    try:
                        storage.purge()
                    except (OSError, AppError):
                        raise AppError('DOWNLOAD_DELETE_CLEANUP_FAILED', '库存已移除，但隔离文件清理失败，请检查容器磁盘与权限后清理隔离目录', 500) from None
                except Exception:
                    if not committed:
                        db.rollback()
                        try:
                            storage.restore()
                        except (OSError, AppError):
                            raise AppError('DOWNLOAD_DELETE_RESTORE_FAILED', '删除失败且文件恢复未完成；原文件保留在本地隔离目录，请检查容器存储', 500) from None
                    raise
        except OSError:
            raise AppError('DOWNLOAD_DELETE_STORAGE_FAILED', '本地删除失败，文件已恢复；请检查容器磁盘与权限', 507) from None
        return {'folder_id': id, 'deleted_file_ids': sorted(selected_ids), 'deleted_count': len(selected),
                'deleted_bytes': deleted_bytes, 'folder_deleted': folder_deleted}
