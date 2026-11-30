"""The deployed activation diagnostic only reads and emits a bounded safe report."""

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.models import Base, Operation, Run
from app.settings import Settings
from test_deployment import initialized, settings


def load_diagnostics():
    script = Path(__file__).resolve().parents[2] / 'deploy/windows/activation-diagnostics.py'
    assert script.is_file(), 'The standalone activation diagnostic has not been implemented'
    spec = importlib.util.spec_from_file_location('activation_diagnostics', script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def snapshot(engine):
    with engine.connect() as connection:
        return {
            'operations': connection.execute(select(Operation.__table__).order_by(Operation.id)).all(),
            'runs': connection.execute(select(Run.__table__).order_by(Run.id)).all(),
        }


def test_collect_matches_activation_blockers_and_preserves_all_stored_data(settings, monkeypatch):
    diagnostics = load_diagnostics()
    engine = initialized(settings)
    sent = datetime(2026, 11, 2, tzinfo=timezone.utc)
    private = 'private-marker https://private.invalid/path SELECT secret FROM private_table'
    with Session(engine) as db:
        db.add_all([
            Run(id='run-a', kind='WORKFLOW', status='FAILED',
                input_snapshot={'values': private}, error={'message': private}),
            Run(id='run-b', kind='IMPORT', status='RUNNING'),
        ])
        db.flush()
        db.add_all([
            Operation(id='unknown-a', run_id='run-a', step='upload', status='UNKNOWN',
                      input_data={'values': private}, result={'secret': private},
                      error={'code': 'REMOTE_TIMEOUT', 'message': private}),
            Operation(id='unknown-b', run_id='run-a', step='upload', status='UNKNOWN',
                      error={'code': 'REMOTE_TIMEOUT', 'message': private}),
            Operation(id='failed-uncertain', run_id='run-a', step='metadata', status='FAILED', sent_at=sent,
                      result={'write_uncertain': True, 'requires_metadata_overwrite': True,
                              'metadata_mode': 'initial', 'secret': private},
                      input_data={'values': private}, error={'code': 'WRITE_UNCERTAIN', 'message': private}),
            Operation(id='running-uncertain', run_id='run-b', step='metadata', status='RUNNING', sent_at=sent,
                      result={'write_uncertain': True, 'metadata_mode': 'force_metadata_overwrite'},
                      error={'code': 'VERIFY_PENDING'}),
            Operation(id='superseded', run_id='run-a', step='upload', status='UNKNOWN',
                      result={'superseded_by': 'unknown-a'}),
            Operation(id='request', run_id='run-a', step='_request', status='UNKNOWN'),
            Operation(id='control', run_id='run-a', step='_run_control', status='FAILED',
                      result={'write_uncertain': True}),
            Operation(id='rejected', run_id='run-a', step='metadata', status='FAILED',
                      result={'write_uncertain': False, 'requires_metadata_overwrite': True}),
            Operation(id='confirmed', run_id='run-a', step='metadata', status='SUCCEEDED',
                      result={'write_uncertain': True}),
            Operation(id='running-clear', run_id='run-a', step='upload', status='RUNNING'),
        ])
        db.commit()
    before = snapshot(engine)

    def forbidden(*args, **kwargs):
        pytest.fail('The read-only diagnostic attempted initialization or an ORM session')

    monkeypatch.setattr('app.db.init_db', forbidden)
    monkeypatch.setattr('app.db.session_factory', forbidden)
    monkeypatch.setattr(Base.metadata, 'create_all', forbidden)
    monkeypatch.setattr(Settings, 'validate', forbidden)
    monkeypatch.setattr(Session, '__init__', forbidden)

    def prohibit_writes(connection, cursor, statement, parameters, context, executemany):
        assert statement.lstrip().upper().startswith(('SELECT', 'PRAGMA')), 'Diagnostic attempted a database write'

    event.listen(engine, 'before_cursor_execute', prohibit_writes)
    try:
        report = diagnostics.collect(settings)
        assert snapshot(engine) == before
    finally:
        event.remove(engine, 'before_cursor_execute', prohibit_writes)

    assert set(report) == {'queues', 'blocker_count', 'groups', 'runs', 'samples', 'sample_limit'}
    assert report['queues'] == {
        'ok': True, 'code': 'OK', 'active_runs': 1, 'queued_runs': 0,
        'unknown_operations': 4, 'active_parse_sessions': 0, 'pending_notifications': 0,
        'isolated_metadata_operations': 0, 'activation_blockers': 4,
        'metadata_isolation_policy': 'stopped-metadata-v1',
    }
    assert report['blocker_count'] == 4
    assert report['sample_limit'] == 20
    assert sorted(report['runs'], key=lambda item: item['run_id']) == [
        {'run_id': 'run-a', 'run_status': 'FAILED', 'run_kind': 'WORKFLOW', 'count': 3},
        {'run_id': 'run-b', 'run_status': 'RUNNING', 'run_kind': 'IMPORT', 'count': 1},
    ]
    assert sorted(report['groups'], key=lambda item: (item['step'], item['status'])) == [
        {'step': 'metadata', 'status': 'FAILED', 'error_code': 'WRITE_UNCERTAIN',
         'has_sent': True, 'write_uncertain': True, 'requires_metadata_overwrite': True, 'count': 1},
        {'step': 'metadata', 'status': 'RUNNING', 'error_code': 'VERIFY_PENDING',
         'has_sent': True, 'write_uncertain': True, 'requires_metadata_overwrite': False, 'count': 1},
        {'step': 'upload', 'status': 'UNKNOWN', 'error_code': 'REMOTE_TIMEOUT',
         'has_sent': False, 'write_uncertain': False, 'requires_metadata_overwrite': False, 'count': 2},
    ]
    samples = {sample['operation_id']: sample for sample in report['samples']}
    assert set(samples) == {'unknown-a', 'unknown-b', 'failed-uncertain', 'running-uncertain'}
    assert samples['failed-uncertain'] == {
        'operation_id': 'failed-uncertain', 'run_id': 'run-a', 'step': 'metadata', 'status': 'FAILED',
        'error_code': 'WRITE_UNCERTAIN', 'has_sent': True, 'write_uncertain': True,
        'requires_metadata_overwrite': True, 'metadata_mode': 'initial',
    }
    assert samples['unknown-a']['metadata_mode'] == ''
    assert samples['running-uncertain']['metadata_mode'] == 'force_metadata_overwrite'
    encoded = json.dumps(report)
    for secret in ('private-marker', 'https://', 'SELECT secret', 'private_table', 'values', 'message', 'secret'):
        assert secret not in encoded
    assert not settings.data_dir.exists()


@pytest.mark.parametrize(('error_code', 'safe_code', 'metadata_mode', 'safe_mode'), [
    ('CODE_123', 'CODE_123', 'initial', 'initial'),
    ('A' * 80, 'A' * 80, 'force_metadata_overwrite', 'force_metadata_overwrite'),
    ('A' * 81, 'OTHER', 'merge', 'merge'),
    ('lowercase', 'OTHER', 'update', 'update'),
    ('UNICODE_错误', 'OTHER', '', ''),
    ('CODE\n', 'OTHER', 'private-marker https://private.invalid', 'other'),
    ('', 'OTHER', None, 'other'),
    (None, 'OTHER', {'private-marker': 'secret'}, 'other'),
])
def test_collect_sanitizes_error_codes_and_metadata_modes(
        settings, error_code, safe_code, metadata_mode, safe_mode):
    diagnostics = load_diagnostics()
    engine = initialized(settings)
    with Session(engine) as db:
        db.add(Run(id='run', kind='WORKFLOW', status='NEEDS_REVIEW'))
        db.flush()
        db.add(Operation(id='op', run_id='run', step='metadata', status='UNKNOWN',
                         error={'code': error_code, 'message': 'private-marker'},
                         result={'metadata_mode': metadata_mode}))
        db.commit()
    report = diagnostics.collect(settings)
    assert report['blocker_count'] == 1
    assert report['samples'][0]['error_code'] == safe_code
    assert report['groups'][0]['error_code'] == safe_code
    assert report['samples'][0]['metadata_mode'] == safe_mode
    assert 'private-marker' not in json.dumps(report)


def test_collect_limits_samples_and_runs_without_truncating_total_or_small_group_list(settings):
    diagnostics = load_diagnostics()
    engine = initialized(settings)
    with Session(engine) as db:
        db.add_all(Run(id=f'run-{index:02}', kind='WORKFLOW', status='NEEDS_REVIEW') for index in range(25))
        db.flush()
        db.add_all(Operation(id=f'op-{index:02}', run_id=f'run-{index:02}', step='upload', status='UNKNOWN',
                             error={'code': f'CODE_{index:02}'}) for index in range(25))
        db.commit()
    report = diagnostics.collect(settings)
    assert report['blocker_count'] == report['queues']['unknown_operations'] == 25
    assert len(report['samples']) == len(report['runs']) == report['sample_limit'] == 20
    assert len({sample['operation_id'] for sample in report['samples']}) == 20
    assert len({run['run_id'] for run in report['runs']}) == 20
    assert len(report['groups']) == 25
    assert sum(group['count'] for group in report['groups']) == 25


def test_collect_limits_group_list_to_fifty(settings):
    diagnostics = load_diagnostics()
    engine = initialized(settings)
    with Session(engine) as db:
        db.add(Run(id='run', kind='WORKFLOW', status='NEEDS_REVIEW'))
        db.flush()
        db.add_all(Operation(id=f'op-{index:02}', run_id='run', step='upload', status='UNKNOWN',
                             error={'code': f'CODE_{index:02}'}) for index in range(55))
        db.commit()
    report = diagnostics.collect(settings)
    assert report['blocker_count'] == 55
    assert len(report['groups']) == 50
    assert report['runs'] == [{'run_id': 'run', 'run_status': 'NEEDS_REVIEW', 'run_kind': 'WORKFLOW', 'count': 55}]
