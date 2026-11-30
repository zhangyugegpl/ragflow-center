"""Stopped metadata sampling may observe remote state but never recover a write."""

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from app.models import Connection, Document, Operation, Run
from test_deployment import initialized, settings


PRIVATE = 'private-marker https://private.invalid SELECT secret FROM private_table'
FROZEN = {'title': PRIVATE, 'count': 0, 'active': False}


def load_check():
    script = Path(__file__).resolve().parents[2] / 'deploy/windows/stopped-metadata-check.py'
    assert script.is_file(), 'The stopped metadata read-only sampler has not been implemented'
    spec = importlib.util.spec_from_file_location('stopped_metadata_check', script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeRemote:
    def __init__(self, responses=None, method='GET', repeated=False):
        self.responses = responses or {}
        self.method = method
        self.repeated = repeated
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def close(self):
        pass

    def _request(self, method, path, **kwargs):
        self.calls.append((method, path))
        return {}

    def read_metadata(self, dataset_id, document_id):
        self._request(self.method, '/datasets/' + dataset_id + '/documents/' + document_id)
        if self.repeated:
            self._request('GET', '/second-request')
        return self.responses.get(document_id, (FROZEN.copy(), True))


@pytest.fixture
def stopped_store(settings, monkeypatch):
    engine = initialized(settings)
    with Session(engine) as db:
        db.add(Connection(id='instance', name=PRIVATE, type='ragflow', config={'base_url': PRIVATE}))
        db.flush()
        db.add(Run(id='run', kind='WORKFLOW', status='STOPPED', instance_id='instance',
                   input_snapshot={'values': PRIVATE}))
        db.add(Document(id='local-doc', instance_id='instance', dataset_id='later-dataset',
                        document_id='later-doc', ready_to_parse=False))
        db.commit()

    def forbidden(*args, **kwargs):
        pytest.fail('Read-only sampling attempted recovery, success, downstream, or parse eligibility changes')

    for target in ('app.executor.reconcile_operation', 'app.metadata.mark_metadata_success',
                   'app.executor.register_downstream', 'app.executor.parse_ready_step', 'app.parsing.mark_ready',
                   'app.db.init_db'):
        monkeypatch.setattr(target, forbidden)
    return engine


def add_operation(db, id, *, frozen=True, dataset_id='original-dataset', duplicate=False):
    db.add(Operation(id=id, run_id='run', document_ref_id='local-doc', step='metadata', status='UNKNOWN',
                     dataset_id=dataset_id, document_id=id,
                     sent_at=datetime(2026, 11, 2, tzinfo=timezone.utc),
                     input_data={'merged_metadata': FROZEN.copy(), 'values': PRIVATE} if frozen else {'values': PRIVATE},
                     result={'write_uncertain': True, 'requires_metadata_overwrite': True,
                             **({'duplicate_of': 'owner'} if duplicate else {})},
                     error={'code': 'AUTOMATIC_RECOVERY_EXHAUSTED', 'message': PRIVATE}))


def collect_unchanged(module, settings, remote, **kwargs):
    database = Path(settings.database_url.removeprefix('sqlite:///'))
    before = database.read_bytes()

    def factory(db, instance_id, actual_settings):
        assert db.autoflush is False
        assert instance_id == 'instance'
        assert actual_settings is settings
        return remote

    report = module.collect(settings=settings, run_id='run', client_factory=factory, **kwargs)
    assert database.read_bytes() == before
    assert report['changes_applied'] is False
    assert report['run_id'] == 'run'
    assert isinstance(report['payload_counts'], dict)
    encoded = json.dumps(report)
    for marker in ('private-marker', 'https://', 'SELECT secret', 'private_table', 'title'):
        assert marker not in encoded
    return report


def test_stopped_check_requires_verified_whole_frozen_object_without_changing_database(settings, stopped_store):
    module = load_check()
    with Session(stopped_store) as db:
        for id in ('match', 'mismatch', 'unverified'):
            add_operation(db, id)
        db.commit()
    remote = FakeRemote({'match': (FROZEN.copy(), True),
                         'mismatch': ({**FROZEN, 'extra': PRIVATE}, True),
                         'unverified': (FROZEN.copy(), False)})
    report = collect_unchanged(module, settings, remote, limit=3)
    assert report['run_status'] == 'STOPPED'
    assert report['blocker_count'] == report['queues']['unknown_operations'] == 3
    assert {sample['operation_id']: sample['code'] for sample in report['samples']} == {
        'match': 'FROZEN_MATCH', 'mismatch': 'FROZEN_MISMATCH', 'unverified': 'READ_UNVERIFIED',
    }
    assert report['remote_requests'] == len(remote.calls) == 3
    assert all(method == 'GET' and '/original-dataset/' in path for method, path in remote.calls)


def test_stopped_check_does_not_read_missing_frozen_target_or_duplicate_owner(settings, stopped_store):
    module = load_check()
    with Session(stopped_store) as db:
        add_operation(db, 'missing-frozen', frozen=False)
        add_operation(db, 'missing-target', dataset_id=None)
        add_operation(db, 'duplicate', duplicate=True)
        db.commit()
    remote = FakeRemote()
    report = collect_unchanged(module, settings, remote, limit=3)
    assert {sample['operation_id']: sample['code'] for sample in report['samples']} == {
        'missing-frozen': 'FROZEN_EXPECTATION_MISSING', 'missing-target': 'FROZEN_EXPECTATION_MISSING',
        'duplicate': 'DUPLICATE_REQUIRES_OWNER',
    }
    assert report['remote_requests'] == 0
    assert remote.calls == []


def test_stopped_check_rejects_an_active_run_before_any_remote_request(settings, stopped_store):
    module = load_check()
    with Session(stopped_store) as db:
        db.get(Run, 'run').status = 'RUNNING'
        add_operation(db, 'active')
        db.commit()
    remote = FakeRemote()
    database = Path(settings.database_url.removeprefix('sqlite:///'))
    before = database.read_bytes()
    try:
        report = collect_unchanged(module, settings, remote)
    except ValueError:
        pass
    else:
        assert report['samples'] == []
        assert report['run_status'] == 'RUNNING'
    assert database.read_bytes() == before
    assert remote.calls == []


def test_stopped_check_blocks_put_even_if_read_metadata_attempts_it(settings, stopped_store):
    module = load_check()
    with Session(stopped_store) as db:
        add_operation(db, 'put-attempt')
        db.commit()
    remote = FakeRemote(method='PUT')
    report = collect_unchanged(module, settings, remote)
    assert report['samples'][0]['code'] == 'READ_UNVERIFIED'
    assert report['remote_requests'] == 0
    assert remote.calls == []


def test_stopped_check_enforces_request_budget_inside_one_read(settings, stopped_store):
    module = load_check()
    with Session(stopped_store) as db:
        add_operation(db, 'double-read')
        db.commit()
    remote = FakeRemote(repeated=True)
    report = collect_unchanged(module, settings, remote, limit=1)
    assert report['samples'][0]['code'] == 'READ_UNVERIFIED'
    assert report['remote_requests'] == len(remote.calls) == 1
    assert remote.calls[0][0] == 'GET'
