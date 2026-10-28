from copy import deepcopy
from datetime import timedelta, timezone

import pytest

from app.core import AppError
from app.models import Run, Workflow
from app.routes.validation import timestamp
from test_api import PREFIX, client, login
from test_run_watermark import create_timed_workflow, setup_run, empty_rows, FIRST, SECOND
from test_worker import Remote, bind_remote, store


@pytest.mark.parametrize('value', ['2026-10-01 00:00:00', '2026-10-01T00:00:00', '2026-10-01 00:00:00.123456'])
def test_plain_database_datetime_defaults_to_beijing(value):
    parsed = timestamp(value)
    assert parsed.utcoffset() == timedelta(hours=8)
    assert parsed.hour == 0
    assert parsed.astimezone(timezone.utc).date().isoformat() == '2026-09-30'


@pytest.mark.parametrize(('value', 'zone', 'offset'), [
    ('2026-10-01 00:00:00', 'UTC', 0),
    ('2026-10-01 00:00:00', 'Asia/Shanghai', 8),
    ('2026-10-01T00:00:00Z', 'Asia/Shanghai', 0),
    ('2026-10-01T00:00:00+08:00', 'UTC', 8),
])
def test_saved_source_zone_and_explicit_offset_remain_authoritative(value, zone, offset):
    assert timestamp(value, zone).utcoffset() == timedelta(hours=offset)


@pytest.mark.parametrize('value', ['', None, 1720000000, 'not-a-time', '2026-10-01',
                                  '2026-02-30 00:00:00', '2026-10-01 25:00:00',
                                  '2026-10-01 00:00:00.1234567'])
def test_invalid_or_unrepresentable_datetime_still_fails_validation(value):
    with pytest.raises(AppError) as failure:
        timestamp(value)
    assert failure.value.status == 422


@pytest.mark.parametrize('value', ['2026-10-01 00:00:00', '2026-10-01 00:00:00.123456', '2026-10-01T00:00:00Z'])
def test_backfill_api_accepts_datetime_without_rewriting_input_or_normal_watermark(client, value):
    login(client)
    response = create_timed_workflow(client)
    assert response.status_code == 201, response.text
    workflow = response.json()
    previous = {'last_run_at': SECOND.isoformat()}
    with client.app.state.session_factory() as db:
        db.get(Workflow, workflow['id']).cursor = previous
        db.commit()
    response = client.post(PREFIX + f'/workflows/{workflow["id"]}/runs', json={'start_at_override': value},
                           headers={'Idempotency-Key': 'plain-backfill'})
    assert response.status_code == 202, response.text
    with client.app.state.session_factory() as db:
        run = db.get(Run, response.json()['run_id'])
        assert run.input_snapshot['start_at_override'] == value
        assert run.config_snapshot['source']['timezone'] == 'Asia/Shanghai'
        assert db.get(Workflow, workflow['id']).cursor == previous


def test_legacy_initial_time_also_accepts_plain_datetime(client):
    login(client)
    response = create_timed_workflow(client)
    workflow = response.json()
    source = deepcopy(workflow['source'])
    source.pop('time_parameter')
    source.update(sql='SELECT id, filename, url, updated FROM docs', parameters={}, start_at='2026-10-01 00:00:00.123456')
    response = client.patch(PREFIX + '/workflows/' + workflow['id'], json={'source': source})
    assert response.status_code == 200, response.text
    assert response.json()['source']['start_at'] == source['start_at']


def test_plain_backfill_freezes_beijing_window_and_never_advances_normal_watermark(store, monkeypatch):
    from app.executor import process_run
    settings, factory = store
    bind_remote(monkeypatch, Remote())
    calls = []
    monkeypatch.setattr('app.integrations.sources.iter_source_rows', empty_rows(calls))
    with factory() as db:
        previous = {'last_run_at': FIRST.isoformat()}
        workflow, run = setup_run(db, started=SECOND, cursor=previous, override='2026-10-01 00:00:00.123456')
        process_run(db, run, settings)
        assert run.status == 'SUCCEEDED'
        assert run.input_snapshot['start_at_override'] == '2026-10-01 00:00:00.123456'
        assert run.input_snapshot['incremental_window']['start_at'] == '2026-10-01T00:00:00.123456+08:00'
        assert workflow.cursor == previous
