"""Run names come from frozen snapshots without exposing list configuration."""
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models import Base, Connection, Run, Workflow, now
from app.routes.common import run_json


@pytest.fixture
def saved_run():
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as db:
        db.add(Connection(id='rf', type='ragflow', name='instance'))
        workflow = Workflow(id='workflow', instance_id='rf', name='renamed workflow')
        db.add(workflow)
        run = Run(kind='WORKFLOW', instance_id='rf', workflow_id='workflow', config_snapshot={
            'name': 'Frozen monthly report',
            'source': {'sql': 'SELECT private_column FROM internal_table',
                       'parameters': {'tenant': 'private-tenant-marker'}},
            'credentials': {'api_key': 'test-only-credential-marker'},
        })
        db.add(run)
        db.commit()
        yield db, run, workflow
    engine.dispose()


@pytest.mark.parametrize('detail', [False, True])
def test_run_list_and_detail_use_frozen_workflow_name(saved_run, detail):
    db, run, _ = saved_run
    result = run_json(db if detail else None, run, detail=detail)
    assert result['workflow_name'] == 'Frozen monthly report'


@pytest.mark.parametrize('detail', [False, True])
def test_deleted_workflow_keeps_historical_run_name(saved_run, detail):
    db, run, workflow = saved_run
    workflow.config = {'deleted_at': now().isoformat()}
    db.commit()
    result = run_json(db if detail else None, run, detail=detail)
    assert result['workflow_name'] == 'Frozen monthly report'


@pytest.mark.parametrize('detail', [False, True])
def test_run_without_snapshot_name_returns_none(saved_run, detail):
    db, run, _ = saved_run
    run.config_snapshot = {'steps': ['upload']}
    result = run_json(db if detail else None, run, detail=detail)
    assert result['workflow_name'] is None


def test_run_list_adds_only_name_without_snapshot_configuration(saved_run):
    _, run, _ = saved_run
    result = run_json(None, run)
    assert result['workflow_name'] == 'Frozen monthly report'
    assert 'config_snapshot' not in result and 'input_snapshot' not in result
    encoded = json.dumps(result)
    assert 'private_column' not in encoded
    assert 'private-tenant-marker' not in encoded
    assert 'test-only-credential-marker' not in encoded
