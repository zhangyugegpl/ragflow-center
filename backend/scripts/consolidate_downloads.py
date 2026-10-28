"""One-off legacy download consolidation. Stop API/worker before --apply."""
import argparse
from contextlib import nullcontext
from copy import deepcopy
import hashlib
import json
import os
from pathlib import PurePosixPath

from sqlalchemy import select, text

from app.core import AppError
from app.db import advisory_lock, session_factory
from app.local_storage import batch_folder_metadata, download_provenance, ensure_download_folder, storage_path
from app.models import File, Operation, Run, Workflow
from app.settings import get_settings


def digest(path):
    value = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest()


def save_manifest(path, value, *, create=False):
    data = json.dumps(value, ensure_ascii=False, indent=2)
    if create:
        with path.open('x', encoding='utf-8') as output:
            output.write(data); output.flush(); os.fsync(output.fileno())
    else:
        temporary = path.with_suffix('.tmp')
        with temporary.open('w', encoding='utf-8') as output:
            output.write(data); output.flush(); os.fsync(output.fileno())
        os.replace(temporary, path)


def consolidate(db, run_id, settings, *, apply=False):
    guard = advisory_lock(db.get_bind(), 'ragflow-center:worker') if apply else nullcontext((True, None))
    with guard as (locked, _):
        if not locked:
            raise AppError('WORKER_ACTIVE', '整理前请停止 API/worker，避免并发修改文件')
        run = db.get(Run, run_id)
        if run is None or run.kind != 'WORKFLOW':
            raise AppError('NOT_FOUND', '下载工作流运行不存在', 404)
        if db.scalar(select(Run.id).where(Run.status.in_(['QUEUED', 'RUNNING'])).limit(1)):
            raise AppError('RUN_ACTIVE', '仍有排队或执行中的运行，暂不整理')
        workflow = db.get(Workflow, run.workflow_id) if run.workflow_id else None
        folder = batch_folder_metadata(run, workflow.name if workflow else None)
        _, origins = download_provenance(db)
        candidates = {}
        for op in db.scalars(select(Operation).where(Operation.run_id == run_id, Operation.step == 'download',
                                                     Operation.status == 'SUCCEEDED', Operation.file_id.is_not(None))):
            if op.result.get('skipped') or op.result.get('superseded_by') or op.result.get('reason') == 'BODY_ALREADY_SAVED':
                continue
            item = db.get(File, op.file_id)
            if not item or not item.local_path:
                continue
            parts = PurePosixPath(item.local_path).parts
            if len(parts) == 3 and parts[:2] == ('downloads', item.id) and origins.get(item.local_path) == run_id:
                candidates.setdefault(item.local_path, (item, op))
        entries = []
        targets = set()
        for relative, (item, op) in candidates.items():
            source = storage_path(settings, relative)
            checksum = digest(source)
            expected = [value for value in [item.checksum, op.result.get('checksum')] if value]
            if item.receive_status != 'RECEIVED' or source.stat().st_size != item.size_bytes or any(checksum != value for value in expected):
                raise AppError('FILE_CHECKSUM_MISMATCH', '下载文件完整性校验不符，未整理任何文件')
            target = folder['path'] + '/' + source.name
            if target in targets or storage_path(settings, target).exists():
                raise AppError('FILE_EXISTS', '目标文件已存在或批次内同名，禁止覆盖')
            targets.add(target)
            references = select(File).where(File.local_path == relative)
            refs = list(db.scalars(references.with_for_update() if apply else references))
            entries.append({'old_path': relative, 'new_path': target, 'size_bytes': item.size_bytes,
                            'checksum': checksum, 'file_ids': [ref.id for ref in refs], 'operation_id': op.id})
        report = {'run_id': run_id, 'folder_name': folder['name'], 'file_count': len(entries),
                  'reference_count': sum(len(row['file_ids']) for row in entries),
                  'size_bytes': sum(row['size_bytes'] for row in entries), 'applied': False}
        if not apply or not entries:
            return report
        old_result = deepcopy(run.result)
        manifest_relative = f'maintenance/download-batch-{run_id}.json'
        manifest_path = storage_path(settings, manifest_relative)
        replace_manifest = manifest_path.exists()
        if replace_manifest:
            previous = json.loads(manifest_path.read_text(encoding='utf-8'))
            if previous.get('run_id') != run_id or previous.get('state') != 'rolled_back':
                raise AppError('MIGRATION_EXISTS', '已有整理清单，不能覆盖尚未确认的整理结果')
        allocated = ensure_download_folder(db, run, settings)
        if allocated['path'] != folder['path']:
            db.rollback()
            raise AppError('FOLDER_COLLISION', '批次目录发生碰撞，请重新预览后整理')
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest = {'run_id': run_id, 'folder': folder, 'old_run_result': old_result,
                    'state': 'prepared', 'entries': entries}
        save_manifest(manifest_path, manifest, create=not replace_manifest)
        staged = []
        try:
            for row in entries:
                source, target = [storage_path(settings, row[key]) for key in ['old_path', 'new_path']]
                # Exclusive hard links stage every file without overwriting or removing originals.
                os.link(source, target)
                staged.append(target)
                for identifier in row['file_ids']:
                    db.get(File, identifier).local_path = row['new_path']
            db.flush()
        except Exception:
            db.rollback()
            for target in reversed(staged):
                target.unlink()
            if not old_result.get('download_folder'):
                storage_path(settings, folder['path']).rmdir()
            save_manifest(manifest_path, {**manifest, 'state': 'rolled_back'})
            raise
        try:
            db.commit()
        except Exception:
            db.rollback()
            # Both names still exist: either commit outcome has valid, identical file bytes.
            save_manifest(manifest_path, {**manifest, 'state': 'commit_uncertain'})
            raise
        remaining = 0
        for row in entries:
            source, target = [storage_path(settings, row[key]) for key in ['old_path', 'new_path']]
            if db.scalar(select(File.id).where(File.local_path == row['old_path']).limit(1)):
                remaining += 1
                continue
            if source.exists() and os.path.samefile(source, target):
                source.unlink()
                try:
                    source.parent.rmdir()
                except OSError:
                    remaining += 1
        save_manifest(manifest_path, {**manifest, 'state': 'completed', 'remaining_old_directories': remaining})
        return {**report, 'applied': True, 'manifest': manifest_relative,
                'remaining_old_directories': remaining}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--apply', action='store_true')
    arguments = parser.parse_args()
    settings = get_settings()
    with session_factory(settings)() as db:
        if not arguments.apply and db.get_bind().dialect.name == 'postgresql':
            db.execute(text('SET TRANSACTION READ ONLY'))
        print(json.dumps(consolidate(db, arguments.run_id, settings, apply=arguments.apply), ensure_ascii=False))
