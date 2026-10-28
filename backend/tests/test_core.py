import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import AppError, decrypt_secrets, encrypt_secrets, idempotent, password_hash, verify_password
from app.models import Base, Operation, Run, Workflow, Connection
from app.settings import Settings


def test_password_and_authenticated_encryption(tmp_path):
    from cryptography.fernet import Fernet
    settings = Settings(data_dir=tmp_path, master_key=Fernet.generate_key().decode())
    value = password_hash('correct-password')
    assert verify_password('correct-password', value)
    assert not verify_password('wrong-password', value)
    token = encrypt_secrets({'api_key': 'sensitive-key'}, settings)
    assert 'sensitive-key' not in token
    assert decrypt_secrets(token, settings) == {'api_key': 'sensitive-key'}
    with pytest.raises(AppError):
        decrypt_secrets(token[:-3] + 'abc', settings)


def test_idempotency_is_persistent_and_conflicting_body_is_rejected():
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        def create():
            run = Run(kind='ANALYSIS', status='QUEUED', input_snapshot={})
            db.add(run)
            db.flush()
            return {'run_id': run.id, 'status': run.status}, 202
        first = idempotent(db, 'unique-key', '/analyses', {'document': 'x'}, create)
        db.commit()
    with Session(engine) as db:
        second = idempotent(db, 'unique-key', '/analyses', {'document': 'x'}, lambda: pytest.fail('must not repeat'))
        assert second == first
        with pytest.raises(AppError) as caught:
            idempotent(db, 'unique-key', '/analyses', {'document': 'different'}, lambda: None)
        assert caught.value.status == 409
        assert len(db.scalars(select(Run)).all()) == 1


def test_database_prevents_two_active_runs_for_same_workflow():
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        connection = Connection(id='instance', type='ragflow', name='test', config={}, secrets_encrypted='encrypted')
        db.add(connection)
        db.add(Workflow(id='workflow', name='test', instance_id='instance', config={}))
        db.commit()
        db.add(Run(workflow_id='workflow', kind='WORKFLOW', status='RECEIVING'))
        db.commit()
        db.add(Run(workflow_id='workflow', kind='WORKFLOW', status='QUEUED'))
        with pytest.raises(IntegrityError):
            db.commit()
