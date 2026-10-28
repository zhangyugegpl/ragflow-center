import hashlib
import os
import shutil
import tempfile
from contextlib import ExitStack
from pathlib import Path

from fastapi import APIRouter, Depends, File as Upload, Query, Request, UploadFile
from sqlalchemy import func, select

from app.core import AppError
from app.db import advisory_lock, engine_for
from app.integrations.downloads import safe_relative_path, stable_upload_name
from app.models import File, Operator, Run, Workflow, new_id, now
from app.schemas import ImportResume, ImportWrite
from .common import accepted, busy, database, get, paginate, receipt
from .validation import invalid

router = APIRouter()


def recover_receives(settings, factory):
    engine = engine_for(settings.database_url)
    with factory() as db:
        interrupted = db.execute(select(File.id, File.import_run_id).join(Run, File.import_run_id == Run.id)
                                 .where(File.receive_status == 'RECEIVING', Run.kind == 'IMPORT')).all()
    for file_id, run_id in interrupted:
        with advisory_lock(engine, 'receive:' + file_id) as (file_locked, _):
            if not file_locked:
                continue
            with advisory_lock(engine, 'import:' + run_id) as (run_locked, _):
                if not run_locked:
                    continue
                with factory() as db:
                    item = db.get(File, file_id)
                    if item.receive_status == 'RECEIVING':
                        item.receive_status, item.received_bytes = 'PENDING', 0
                        db.commit()


def discard_import(db, run, settings):
    engine = engine_for(settings.database_url)
    with advisory_lock(engine, 'import:' + run.id) as (run_locked, _):
        if not run_locked:
            raise AppError('RUN_NOT_DISCARDABLE', '导入输入正在改变，请稍后重试', 409)
        db.refresh(run)
        if run.status != 'RECEIVING':
            raise AppError('RUN_NOT_DISCARDABLE', '导入已完成或放弃', 409)
        with ExitStack() as locks:
            files = db.scalars(select(File).where(File.import_run_id == run.id, File.receive_status == 'RECEIVING')).all()
            for item in files:
                locked, _ = locks.enter_context(advisory_lock(engine, 'receive:' + item.id))
                if not locked:
                    raise AppError('RUN_NOT_DISCARDABLE', '导入仍有文件正在传输，请稍后重试', 409)
            for item in files:
                item.receive_status, item.received_bytes = 'PENDING', 0
            run.status, run.finished_at = 'SKIPPED', now()
            run.error = {'code': 'INPUT_DISCARDED', 'message': '用户已放弃尚未执行的输入'}
            db.commit()
            return accepted(run)


def limits(settings):
    return {name: getattr(settings, name) for name in ['max_file_bytes', 'max_request_bytes', 'max_manifest_entries', 'max_parallel_receives']}


def manifest(entries, settings):
    if not entries:
        invalid('所选目录没有文件', 'EMPTY_IMPORT')
    if len(entries) > settings.max_manifest_entries or any(item['size_bytes'] > settings.max_file_bytes for item in entries):
        raise AppError('INPUT_TOO_LARGE', '目录文件数或单文件大小超过部署限额', 413)
    paths = [safe_relative_path(item['relative_path']) for item in entries]
    if len(paths) != len(set(paths)):
        invalid('清单不能包含重复相对路径')
    return sorted(entries, key=lambda item: item['relative_path'])


def import_run(db, identifier):
    item = get(db, Run, identifier)
    if item.kind != 'IMPORT':
        raise AppError('NOT_FOUND', '目录导入不存在', 404)
    return item


def summary(db, run, settings):
    files = db.scalars(select(File).where(File.import_run_id == run.id)).all()
    received = [file for file in files if file.receive_status == 'RECEIVED']
    return {'run_id': run.id, 'status': run.status, 'file_count': len(files),
            'received_count': len(received), 'total_bytes': sum(item.size_bytes for item in files),
            'received_bytes': sum(item.received_bytes for item in received), 'limits': limits(settings)}


def manifest_file(item):
    return {'file_id': item.id, **{name: getattr(item, name) for name in ['relative_path', 'size_bytes',
        'last_modified_ms', 'upload_name', 'receive_status', 'received_bytes', 'error']}}


@router.post('/imports', status_code=201)
def create_import(body: ImportWrite, request: Request, db=Depends(database, scope='function')):
    settings = request.app.state.settings
    entries = manifest([entry.model_dump() for entry in body.entries], settings)
    def create():
        workflow = get(db, Workflow, body.workflow_id)
        if workflow.config['source']['type'] != 'local_files' or workflow.config['steps'][0] != 'upload':
            invalid('目录导入必须使用从 upload 开始的本地文件工作流', 'INVALID_STEP_INPUT')
        if 'metadata' in workflow.config['steps']:
            invalid('目录导入没有元数据来源', 'INVALID_STEP_INPUT')
        busy(db, workflow.id)
        run = Run(kind='IMPORT', workflow_id=workflow.id, instance_id=workflow.instance_id,
                  status='RECEIVING', config_snapshot=workflow.config, input_snapshot={'entries': entries})
        db.add(run)
        db.flush()
        for entry in entries:
            identifier = new_id()
            item = File(id=identifier, instance_id=workflow.instance_id, workflow_id=workflow.id, import_run_id=run.id,
                        original_name=Path(entry['relative_path']).name, upload_name=stable_upload_name(entry['relative_path'], identifier),
                        local_path=f'imports/{run.id}/{identifier}', **entry)
            db.add(item)
        workflow.identity_locked = True
        db.flush()
        return summary(db, run, settings), 201
    return receipt(request, db, {'workflow_id': body.workflow_id, 'entries': entries}, create)


@router.get('/imports/{run_id}')
def read_import(run_id: str, request: Request, db=Depends(database, scope='function')):
    return summary(db, import_run(db, run_id), request.app.state.settings)


@router.get('/imports/{run_id}/files')
def import_files(run_id: str, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100), receive_status: str | None = None, db=Depends(database, scope='function')):
    import_run(db, run_id)
    query = select(File).where(File.import_run_id == run_id).order_by(File.relative_path)
    if receive_status:
        if receive_status not in {'PENDING', 'RECEIVING', 'RECEIVED', 'FAILED'}:
            invalid('接收状态非法')
        query = query.where(File.receive_status == receive_status)
    return paginate(db, query, manifest_file, page, page_size)


@router.post('/imports/{run_id}/resume')
def resume_import(run_id: str, body: ImportResume, request: Request, db=Depends(database, scope='function')):
    settings = request.app.state.settings
    entries = manifest([entry.model_dump() for entry in body.entries], settings)
    def create():
        run = import_run(db, run_id)
        if run.status != 'RECEIVING':
            raise AppError('IMPORT_NOT_RECEIVING', '导入已经完成或放弃', 409)
        if entries != run.input_snapshot['entries']:
            raise AppError('IMPORT_MANIFEST_CHANGED', '目录清单已变化，请新建导入', 409)
        for item in db.scalars(select(File).where(File.import_run_id == run.id)).all():
            with advisory_lock(engine_for(settings.database_url), 'receive:' + item.id) as (locked, _):
                if not locked:
                    continue
                path = settings.data_dir / item.local_path
                if item.receive_status != 'RECEIVED' and path.is_file() and path.stat().st_size == item.size_bytes:
                    with path.open('rb') as content:
                        item.checksum = hashlib.file_digest(content, 'sha256').hexdigest()
                    item.receive_status, item.received_bytes, item.error = 'RECEIVED', item.size_bytes, None
                elif item.receive_status == 'RECEIVING':
                    item.receive_status, item.received_bytes = 'PENDING', 0
                elif item.receive_status == 'RECEIVED' and (not path.is_file() or path.stat().st_size != item.size_bytes):
                    item.receive_status, item.received_bytes = 'FAILED', 0
                    item.error = {'code': 'LOCAL_FILE_MISSING', 'message': '已保存文件缺失或长度错误，请重传'}
        db.flush()
        return summary(db, run, settings), 200
    with advisory_lock(engine_for(settings.database_url), 'import:' + run_id) as (locked, _):
        if not locked:
            raise AppError('IMPORT_BUSY', '导入输入正在改变，请稍后重试', 409)
        return receipt(request, db, {'entries': entries}, create)


@router.put('/imports/{run_id}/files/{file_id}/content')
async def receive_file(run_id: str, file_id: str, request: Request, file: UploadFile = Upload(...), db=Depends(database, scope='function')):
    settings = request.app.state.settings
    run = import_run(db, run_id)
    item = get(db, File, file_id)
    if item.import_run_id != run_id:
        raise AppError('NOT_FOUND', '文件不属于本次导入', 404)
    if run.status != 'RECEIVING':
        raise AppError('IMPORT_NOT_RECEIVING', '导入已经完成或放弃', 409)
    with advisory_lock(engine_for(settings.database_url), 'receive:' + item.id) as (locked, _):
        if not locked:
            raise AppError('FILE_RECEIVING', '该文件正在接收', 409)
        with advisory_lock(engine_for(settings.database_url), 'import:' + run_id) as (run_locked, _):
            if not run_locked:
                raise AppError('IMPORT_BUSY', '导入输入正在改变，请稍后重试', 409)
            db.refresh(run)
            db.refresh(item)
            if run.status != 'RECEIVING':
                raise AppError('IMPORT_NOT_RECEIVING', '导入已经完成或放弃', 409)
            destination = settings.data_dir / item.local_path
            if item.receive_status == 'RECEIVED' and destination.is_file() and destination.stat().st_size == item.size_bytes:
                return {'file_id': item.id, 'receive_status': item.receive_status, 'received_bytes': item.received_bytes}
            db.scalar(select(Operator).where(Operator.id == 1).with_for_update())
            active = db.scalar(select(func.count()).select_from(File).join(Run, File.import_run_id == Run.id)
                               .where(File.receive_status == 'RECEIVING', File.id != item.id,
                                      Run.kind == 'IMPORT', Run.status == 'RECEIVING'))
            if active >= settings.max_parallel_receives:
                raise AppError('RECEIVE_LIMIT_REACHED', '并行接收数超过部署限制，请稍后重传', 429)
            item.receive_status, item.received_bytes, item.error = 'RECEIVING', 0, None
            db.commit()
        temporary = None
        size = 0
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            if shutil.disk_usage(destination.parent).free - item.size_bytes < settings.min_free_bytes:
                raise AppError('DISK_FULL', '磁盘空间不足', 507)
            digest = hashlib.sha256()
            with tempfile.NamedTemporaryFile(dir=destination.parent, suffix='.part', delete=False) as output:
                temporary = Path(output.name)
                while chunk := await file.read(64 * 1024):
                    size += len(chunk)
                    if size > settings.max_file_bytes:
                        raise AppError('INPUT_TOO_LARGE', '文件大小超过部署限额', 413)
                    if size > item.size_bytes:
                        invalid('文件长度与清单不一致', 'IMPORT_LENGTH_MISMATCH')
                    output.write(chunk)
                    digest.update(chunk)
                if size != item.size_bytes:
                    invalid('文件长度与清单不一致', 'IMPORT_LENGTH_MISMATCH')
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, destination)
            temporary = None
            item.checksum, item.receive_status, item.received_bytes = digest.hexdigest(), 'RECEIVED', size
            item.error = None
            db.commit()
            return {'file_id': item.id, 'receive_status': 'RECEIVED', 'received_bytes': size}
        except (AppError, OSError) as error:
            item.receive_status, item.received_bytes = 'FAILED', 0
            if isinstance(error, OSError):
                error = AppError('DISK_FULL' if error.errno == 28 else 'STORAGE_FAILED', '文件落盘失败，请检查空间与权限', 507)
            item.error = {'code': error.code, 'message': error.message}
            db.commit()
            raise error from None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            await file.close()


@router.post('/imports/{run_id}/complete', status_code=202)
def complete_import(run_id: str, request: Request, db=Depends(database, scope='function')):
    settings = request.app.state.settings
    def create():
        run = import_run(db, run_id)
        if run.status != 'RECEIVING':
            if run.status != 'SKIPPED':
                return accepted(run), 202
            raise AppError('IMPORT_NOT_RECEIVING', '导入已放弃', 409)
        files = db.scalars(select(File).where(File.import_run_id == run.id)).all()
        if not files or any(item.receive_status != 'RECEIVED' or not (settings.data_dir / item.local_path).is_file() or (settings.data_dir / item.local_path).stat().st_size != item.size_bytes for item in files):
            raise AppError('IMPORT_INCOMPLETE', '尚有文件未完整落盘', 409)
        run.input_snapshot = {**run.input_snapshot, 'file_ids': [item.id for item in files]}
        run.status = 'QUEUED'
        return accepted(run), 202
    with advisory_lock(engine_for(settings.database_url), 'import:' + run_id) as (locked, _):
        if not locked:
            raise AppError('IMPORT_BUSY', '导入输入正在改变，请稍后重试', 409)
        return receipt(request, db, {}, create)
