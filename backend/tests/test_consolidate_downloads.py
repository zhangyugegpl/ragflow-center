import hashlib
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.models import File, Operation, Run, Workflow
from test_worker import store


def legacy_batch(db, settings, count=3):
    workflow = Workflow(id='wf', name='工作刊物预发布', instance_id='rf', config={})
    db.add(workflow); db.flush()
    run = Run(id='batch', workflow_id='wf', instance_id='rf', kind='WORKFLOW', status='NEEDS_REVIEW',
              config_snapshot={'name': workflow.name},
              started_at=datetime(2026, 10, 23, 10, 29, 19, 595113, tzinfo=timezone.utc))
    db.add(run); db.flush()
    files = []
    for index in range(count):
        identifier = f'file-{index}'
        relative = f'downloads/{identifier}/report-{index}.txt'
        path = settings.data_dir / relative
        path.parent.mkdir(parents=True)
        data = f'body-{index}'.encode()
        path.write_bytes(data)
        file = File(id=identifier, instance_id='rf', workflow_id='wf', local_path=relative,
                    original_name=f'report-{index}.txt', upload_name=f'report-{index}.txt',
                    receive_status='RECEIVED', received_bytes=len(data), size_bytes=len(data),
                    checksum=hashlib.sha256(data).hexdigest(), remote_file_id=f'remote-{index}')
        db.add(file); db.flush()
        db.add(Operation(run_id=run.id, file_id=file.id, step='download', status='SUCCEEDED',
                         result={'size_bytes': len(data), 'checksum': file.checksum}))
        files.append(file)
    db.commit()
    return run, files


def test_consolidation_dry_run_is_read_only_then_moves_whole_batch_and_shared_references(store):
    from scripts.consolidate_downloads import consolidate
    settings, factory = store
    with factory() as db:
        run, files = legacy_batch(db, settings)
        clone = File(id='clone', instance_id='rf', original_name='clone.txt', upload_name='different-remote-name.txt',
                     local_path=files[0].local_path, receive_status='RECEIVED', size_bytes=files[0].size_bytes,
                     checksum=files[0].checksum, remote_file_id='kept-remote')
        db.add(clone); db.commit()
        original_paths = [file.local_path for file in files]
        preview = consolidate(db, run.id, settings)
        assert preview['file_count'] == 3 and preview['reference_count'] == 4
        assert preview['folder_name'] == '工作刊物预发布_20261023_182919_595113'
        assert not run.result.get('download_folder')
        assert all((settings.data_dir / path).is_file() for path in original_paths)
        done = consolidate(db, run.id, settings, apply=True)
        assert done['file_count'] == 3 and done['applied'] is True
        db.refresh(run); db.refresh(clone)
        assert run.status == 'NEEDS_REVIEW'
        paths = [db.get(File, file.id).local_path for file in files]
        assert len({path.rsplit('/', 1)[0] for path in paths}) == 1
        assert all((settings.data_dir / path).is_file() for path in paths)
        assert not any((settings.data_dir / path).exists() for path in original_paths)
        assert clone.local_path == paths[0] and clone.remote_file_id == 'kept-remote'
        assert clone.upload_name == 'different-remote-name.txt'
        assert all(op.status == 'SUCCEEDED' for op in db.scalars(select(Operation)))
        assert (settings.data_dir / done['manifest']).is_file()
        repeated = consolidate(db, run.id, settings, apply=True)
        assert repeated['file_count'] == 0 and repeated['folder_name'] == done['folder_name']


def test_consolidation_checks_all_hashes_before_creating_any_new_file(store):
    from scripts.consolidate_downloads import consolidate
    settings, factory = store
    with factory() as db:
        run, files = legacy_batch(db, settings)
        (settings.data_dir / files[-1].local_path).write_bytes(b'broken')
        with pytest.raises(Exception, match='校验|完整|checksum'):
            consolidate(db, run.id, settings, apply=True)
        db.rollback()
        assert all((settings.data_dir / file.local_path).is_file() for file in files)
        assert len(list((settings.data_dir / 'downloads').iterdir())) == 3


def test_consolidation_does_not_take_another_actual_download_batch(store):
    from scripts.consolidate_downloads import consolidate
    settings, factory = store
    with factory() as db:
        first, files = legacy_batch(db, settings, 1)
        db.scalar(select(Operation)).confirmed_at = datetime(2026, 10, 23, 10, tzinfo=timezone.utc)
        later = Run(id='later', kind='WORKFLOW', workflow_id='wf', instance_id='rf', status='FAILED',
                    config_snapshot={'name': 'later'}, started_at=datetime(2026, 10, 23, 11, tzinfo=timezone.utc))
        db.add(later); db.flush()
        db.add(Operation(run_id=later.id, file_id=files[0].id, step='download', status='SUCCEEDED',
                         confirmed_at=later.started_at))
        db.commit()
        preview = consolidate(db, later.id, settings)
        assert preview['file_count'] == 0
        assert consolidate(db, first.id, settings)['file_count'] == 1


def test_consolidation_link_failure_keeps_originals_and_database_paths(store, monkeypatch):
    from scripts.consolidate_downloads import consolidate
    import os
    settings, factory = store
    real_link = os.link
    called = 0
    def fail_second(source, target):
        nonlocal called
        called += 1
        if called == 2:
            raise OSError('simulated file staging failure')
        return real_link(source, target)
    with factory() as db:
        run, files = legacy_batch(db, settings)
        paths = [file.local_path for file in files]
        monkeypatch.setattr('scripts.consolidate_downloads.os.link', fail_second)
        with pytest.raises(OSError, match='simulated'):
            consolidate(db, run.id, settings, apply=True)
        assert [db.get(File, file.id).local_path for file in files] == paths
        assert all((settings.data_dir / path).is_file() for path in paths)
        monkeypatch.setattr('scripts.consolidate_downloads.os.link', real_link)
        assert consolidate(db, run.id, settings, apply=True)['applied'] is True


@pytest.mark.parametrize('after_commit', [False, True])
def test_consolidation_commit_error_never_leaves_dangling_file_paths(store, monkeypatch, after_commit):
    from scripts.consolidate_downloads import consolidate
    settings, factory = store
    with factory() as db:
        run, files = legacy_batch(db, settings)
        real_commit = db.commit
        def uncertain_commit():
            if after_commit:
                real_commit()
            raise RuntimeError('simulated commit response lost')
        monkeypatch.setattr(db, 'commit', uncertain_commit)
        with pytest.raises(RuntimeError, match='simulated'):
            consolidate(db, run.id, settings, apply=True)
        with factory() as verify:
            for file in verify.scalars(select(File)):
                assert (settings.data_dir / file.local_path).is_file()
                assert hashlib.sha256((settings.data_dir / file.local_path).read_bytes()).hexdigest() == file.checksum
