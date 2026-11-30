import pytest
from sqlalchemy import func, select

from app.core import AppError, workflow_file
from app.models import Connection, File, Workflow
from test_worker import store


@pytest.mark.parametrize('target_instance', ['rf', 'other'])
def test_file_reuse_reloads_a_deleted_source_instead_of_using_its_cached_local_path(store, target_instance):
    settings, factory = store
    with factory() as db:
        db.add(Connection(id='other', name='Other', type='ragflow'))
        db.flush()
        db.add(Workflow(id='target', name='Reuse', instance_id=target_instance))
        db.add(File(id='source', instance_id='rf', original_name='report.txt', upload_name='report.txt',
                    local_path='downloads/batch/report.txt', receive_status='RECEIVED',
                    remote_file_id='remote-existing', size_bytes=4))
        db.commit()
        cached = db.get(File, 'source')
        with factory() as deletion:
            source = deletion.get(File, 'source')
            source.local_path, source.receive_status = None, 'DELETED'
            deletion.commit()
        assert cached.receive_status == 'RECEIVED'
        with pytest.raises(AppError) as error:
            workflow_file(db, cached, 'target', target_instance)
        assert error.value.code == 'LOCAL_FILE_INCOMPLETE'
        assert cached.receive_status == 'DELETED' and cached.local_path is None
        assert cached.remote_file_id == 'remote-existing'
        assert db.scalar(select(func.count()).select_from(File)) == 1
