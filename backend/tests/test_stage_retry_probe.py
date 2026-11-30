from sqlalchemy import select
from sqlalchemy.orm import Session

from app.deployment.probe import queues_probe
from app.models import Operation, now
from test_deployment import initialized, settings


def test_activation_probe_ignores_superseded_unknown_and_internal_receipt(settings):
    engine = initialized(settings)
    with Session(engine) as db:
        db.add_all([
            Operation(id='old', step='metadata', status='UNKNOWN', result={'superseded_by': 'current'}),
            Operation(id='current', step='metadata', status='SUCCEEDED'),
            Operation(step='_request', status='UNKNOWN'),
        ])
        db.commit()
    result = queues_probe(settings)
    assert result['ok'] and result['unknown_operations'] == 0
    with Session(engine) as db:
        assert db.get(Operation, 'old').status == 'UNKNOWN'
        assert db.get(Operation, 'old').result == {'superseded_by': 'current'}


def test_activation_probe_counts_current_technical_uncertainty_even_after_failed_finalization(settings):
    engine = initialized(settings)
    with Session(engine) as db:
        db.add_all([
            Operation(step='upload', status='UNKNOWN'),
            Operation(step='map', status='FAILED', sent_at=now(), result={'write_uncertain': True}),
            Operation(step='metadata', status='RUNNING', sent_at=now(), result={'write_uncertain': True}),
            Operation(step='metadata', status='FAILED', result={'write_uncertain': True, 'superseded_by': 'later'}),
        ])
        db.commit()
    result = queues_probe(settings)
    assert result['ok'] and result['unknown_operations'] == 3
    with Session(engine) as db:
        assert [op.status for op in db.scalars(select(Operation).where(Operation.step == 'map'))] == ['FAILED']


def test_activation_probe_does_not_count_rejected_writes_or_confirmed_success(settings):
    engine = initialized(settings)
    with Session(engine) as db:
        db.add_all([
            Operation(step='upload', status='FAILED', sent_at=now(), result={'write_uncertain': False},
                      error={'http_status': 429, 'request_rejected': True, 'request_method': 'POST'}),
            Operation(step='metadata', status='FAILED', sent_at=now(),
                      error={'http_status': 403, 'request_rejected': True, 'request_method': 'PUT'}),
            Operation(step='parse', status='RUNNING', sent_at=now(), accepted_at=now()),
            Operation(step='metadata', status='SUCCEEDED', result={'write_uncertain': True}),
        ])
        db.commit()
    result = queues_probe(settings)
    assert result['ok'] and result['unknown_operations'] == 0
