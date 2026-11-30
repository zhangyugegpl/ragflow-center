"""Run-scoped downloads and the DB-backed inventory of complete local files."""

import hashlib
import re
import unicodedata
from pathlib import PurePosixPath
from zoneinfo import ZoneInfo

from sqlalchemy import select

from .core import AppError, as_utc
from .integrations.downloads import safe_relative_path
from .models import File, Operation, Run, Workflow, now


_RESERVED = re.compile(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', re.I)


def _folder_id(relative):
    return hashlib.sha256(relative.encode('utf-8')).hexdigest()[:32]


def _folder_name(value):
    name = unicodedata.normalize('NFC', str(value))
    name = ''.join('_' if char in '/\\:<>"|?*' or unicodedata.category(char).startswith('C')
                   else char for char in name).strip(' .') or 'workflow'
    if _RESERVED.match(name):
        name = '_' + name
    return name.encode('utf-8')[:96].decode('utf-8', errors='ignore').rstrip(' .')


def storage_path(settings, relative):
    """Resolve only safe storage children, rejecting symlinks and Windows junctions."""
    safe_relative_path(relative)
    root = settings.data_dir.resolve()
    path = root
    for part in relative.split('/'):
        path = path / part
        if path.is_symlink() or getattr(path, 'is_junction', lambda: False)():
            raise AppError('INVALID_PATH', '文件路径包含链接目录或文件')
    if not path.resolve().is_relative_to(root):
        raise AppError('INVALID_PATH', '文件路径越过持久化数据目录')
    return path


def batch_folder_metadata(run, workflow_name=None):
    """Describe a download batch without changing its database record or disk."""
    folder = (run.result or {}).get('download_folder')
    if folder is None:
        name = (run.config_snapshot or {}).get('name') or workflow_name or 'workflow'
        stamp = as_utc(run.started_at or run.created_at or now()).astimezone(ZoneInfo('Asia/Shanghai'))
        name = f'{_folder_name(name)}_{stamp:%Y%m%d_%H%M%S_%f}'
        relative = 'downloads/' + name
        folder = {'id': _folder_id(relative), 'name': name, 'path': relative}
    if (not isinstance(folder, dict) or not isinstance(folder.get('path'), str)
            or len(folder['path'].split('/')) != 2 or not folder['path'].startswith('downloads/')
            or folder.get('id') != _folder_id(folder['path'])
            or folder.get('name') != folder['path'].split('/')[-1]):
        raise AppError('INVALID_PATH', '已保存下载目录路径非法')
    safe_relative_path(folder['path'])
    return dict(folder)


def ensure_download_folder(db, run, settings):
    if not run.id:
        db.flush()
    workflow = db.get(Workflow, run.workflow_id) if run.workflow_id else None
    folder = batch_folder_metadata(run, workflow.name if workflow else None)
    if (run.result or {}).get('download_folder') is None:
        used = {(other.result or {}).get('download_folder', {}).get('path')
                for other in db.scalars(select(Run).where(Run.id != run.id))
                if isinstance((other.result or {}).get('download_folder'), dict)}
        original = folder['name']
        suffix = hashlib.sha256(run.id.encode()).hexdigest()[:8]
        attempt = 0
        while True:
            if folder['path'] not in used:
                try:
                    storage_path(settings, folder['path']).mkdir(parents=True, exist_ok=False)
                    break
                except FileExistsError:
                    pass
                except OSError:
                    raise AppError('DOWNLOAD_STORAGE_FAILED', '下载目录创建失败，请检查磁盘空间与权限', 507) from None
            attempt += 1
            name = original + '_' + suffix + (f'_{attempt}' if attempt > 1 else '')
            relative = 'downloads/' + name
            folder = {'id': _folder_id(relative), 'name': name, 'path': relative}
        run.result = {**(run.result or {}), 'download_folder': folder}
        return dict(folder)
    destination = storage_path(settings, folder['path'])
    try:
        destination.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise AppError('DOWNLOAD_STORAGE_FAILED', '下载目录创建失败，请检查磁盘空间与权限', 507) from None
    return dict(folder)


def download_relative(db, run, file, settings):
    from .integrations.downloads import stable_upload_name
    folder = ensure_download_folder(db, run, settings)
    name = safe_relative_path(stable_upload_name(file.original_name, file.id))
    if '/' in name:
        raise AppError('INVALID_PATH', '下载文件名不能包含目录路径')
    relative = folder['path'] + '/' + name
    storage_path(settings, relative)
    return relative


def complete_local_file(settings, item):
    if item.receive_status != 'RECEIVED' or not item.local_path:
        return False
    try:
        path = storage_path(settings, item.local_path)
        return path.is_file() and path.stat().st_size == item.size_bytes
    except (AppError, OSError, ValueError):
        return False


def download_provenance(db, run_ids=None):
    """Read actual download attempts and the first successful owner of each saved path."""
    if run_ids is None:
        run_ids = set(db.scalars(select(Run.id).where(Run.kind.in_(['WORKFLOW', 'IMPORT']))))
    else:
        run_ids = set(run_ids)
    attempts, origin_by_path = {}, {}
    downloads = db.execute(select(Operation, File.local_path).join(File, Operation.file_id == File.id)
                           .where(Operation.step == 'download', File.local_path.is_not(None))).all()
    downloads.sort(key=lambda row: (as_utc(row[0].confirmed_at or row[0].created_at), row[0].id))
    for op, relative in downloads:
        if op.run_id not in run_ids or (op.input_data or {}).get('source_scan'):
            continue
        attempts.setdefault(op.run_id, []).append(op)
        result = op.result or {}
        if (op.status == 'SUCCEEDED' and not result.get('skipped') and not result.get('superseded_by')
                and result.get('reason') != 'BODY_ALREADY_SAVED'):
            origin_by_path.setdefault(relative, op.run_id)
    return attempts, origin_by_path


def local_folders(db, settings, instance_id=None, *, include_incomplete=False):
    """Inventory comes from known DB paths; never enumerate arbitrary disk contents."""
    folders = {}
    runs = {run.id: run for run in db.scalars(select(Run).where(Run.kind.in_(['WORKFLOW', 'IMPORT']))
                                            .order_by(Run.created_at, Run.id))}
    workflow_names = dict(db.execute(select(Workflow.id, Workflow.name)).all())
    attempts, origin_by_path = download_provenance(db, runs)
    for relative, import_run_id in db.execute(select(File.local_path, File.import_run_id)
            .where(File.local_path.is_not(None), File.import_run_id.is_not(None)).order_by(File.created_at, File.id)):
        if import_run_id in runs:
            origin_by_path.setdefault(relative, import_run_id)

    batches, occupied = {}, set()
    batch_ids = set(origin_by_path.values())
    batch_ids.update(run.id for run in runs.values() if (run.result or {}).get('download_folder'))
    # Reserve frozen names first, so legacy fallback cannot merge distinct batches.
    for run in sorted((runs[identifier] for identifier in batch_ids),
                      key=lambda run: (not bool((run.result or {}).get('download_folder')), as_utc(run.created_at), run.id)):
        try:
            folder = batch_folder_metadata(run, workflow_names.get(run.workflow_id))
            if run.kind == 'IMPORT':
                folder['path'] = 'imports/' + run.id
                folder['id'] = _folder_id(folder['path'])
            elif not (run.result or {}).get('download_folder') and folder['path'] in occupied:
                suffix = hashlib.sha256(run.id.encode()).hexdigest()[:8]
                folder['name'] += '_' + suffix
                folder['path'] = 'downloads/' + folder['name']
                folder['id'] = _folder_id(folder['path'])
        except (AppError, ValueError):
            continue
        occupied.add(folder['path'])
        batches[run.id] = folder
        ops = attempts.get(run.id, [])
        only_reused = ops and all((op.result or {}).get('skipped') or (op.result or {}).get('superseded_by')
                                 or (op.result or {}).get('reason') == 'BODY_ALREADY_SAVED' for op in ops)
        if (run.kind != 'WORKFLOW' or not (run.result or {}).get('download_folder') or only_reused
                or (run.result or {}).get('download_folder_deleted_at')
                or instance_id and run.instance_id != instance_id):
            continue
        try:
            if not include_incomplete and not storage_path(settings, folder['path']).is_dir():
                continue
        except (AppError, OSError, ValueError):
            continue
        folders[folder['id']] = {'id': folder['id'], 'name': folder['name'], 'path': folder['path'],
                                 'created_at': as_utc(run.started_at or run.created_at), 'files': [],
                                 'run_id': run.id, 'workflow_name': (run.config_snapshot or {}).get('name') or workflow_names.get(run.workflow_id),
                                 'instance_id': run.instance_id}
    files = select(File).where(File.local_path.is_not(None)).order_by(File.created_at.desc(), File.id)
    if not include_incomplete:
        files = files.where(File.receive_status == 'RECEIVED')
    if instance_id:
        files = files.where(File.instance_id == instance_id)
    for item in db.scalars(files):
        if not include_incomplete and not complete_local_file(settings, item):
            continue
        origin = origin_by_path.get(item.local_path)
        batch = batches.get(origin)
        if batch:
            run = runs[origin]
            identifier, name = batch['id'], batch['name']
            created_at = as_utc(run.started_at or run.created_at)
            relative, run_id = batch['path'], run.id
            workflow_name = (run.config_snapshot or {}).get('name') or workflow_names.get(run.workflow_id)
        else:
            parent = PurePosixPath(item.local_path).parent.as_posix()
            identifier, name = _folder_id(parent), PurePosixPath(parent).name or '本地文件'
            created_at = as_utc(item.created_at)
            relative, run_id, workflow_name = parent, None, workflow_names.get(item.workflow_id)
        folder = folders.setdefault(identifier, {'id': identifier, 'name': name,
                                                'created_at': created_at, 'files': [], 'path': relative,
                                                'run_id': run_id, 'workflow_name': workflow_name, 'instance_id': item.instance_id})
        folder['files'].append(item)
    return sorted(folders.values(), key=lambda folder: (folder['created_at'], folder['id']), reverse=True)


def folder_files(db, settings, identifier, instance_id=None):
    folder = next((folder for folder in local_folders(db, settings, instance_id) if folder['id'] == identifier), None)
    if folder is None:
        raise AppError('NOT_FOUND', '本地文件夹不存在', 404)
    return folder['files']


def folder_file_ids(db, settings, identifier, instance_id=None):
    return [item.id for item in folder_files(db, settings, identifier, instance_id)]
