"""Persistent demand parsing; policies are templates, sessions own their library scope."""
from copy import deepcopy
from datetime import datetime, timedelta

from sqlalchemy import select

from .core import AppError, CURRENT_BUSINESS_OPERATIONS, as_utc, public_value
from .db import advisory_lock, advisory_locks
from .models import Connection, Operation, ParsePolicy, ParseSession, ParseWakeup, Run, now

OPEN = ('ACTIVE', 'DRAINING', 'PAUSED', 'BLOCKED')
UNCERTAIN = {'STATE_QUERY_INCOMPLETE', 'UNKNOWN_REMOTE_STATE', 'UNKNOWN_OPERATION'}


def policy_json(db, item, instance_id):
    fields = ('instance_id', 'dataset_ids', 'enabled', 'interval_minutes', 'running_threshold',
              'round_limit', 'parse_retry_limit', 'last_run_id')
    value = ({key: getattr(item, key) for key in fields} if item else {
        'instance_id': instance_id, 'dataset_ids': [], 'enabled': False, 'interval_minutes': 30,
        'running_threshold': 20, 'round_limit': 60, 'parse_retry_limit': 2, 'last_run_id': None})
    sessions = list(db.scalars(select(ParseSession).where(ParseSession.instance_id == instance_id)
                              .order_by(ParseSession.created_at.desc(), ParseSession.id)))
    value['sessions'] = [{key: getattr(session, key) for key in (
        'id', 'status', 'generation', 'config_snapshot', 'next_due_at', 'last_run_id', 'error', 'read_failures',
        'created_at', 'updated_at', 'finished_at')} | {'dataset_ids': [session.dataset_id]} for session in sessions]
    due = [as_utc(session.next_due_at) for session in sessions
           if session.status in {'ACTIVE', 'DRAINING'} and session.next_due_at]
    return public_value(value | {'configured': item is not None, 'next_due_at': min(due) if due else None})


def lock_instance(db, instance_id):
    return db.scalar(select(Connection).where(Connection.id == instance_id).with_for_update()
                     .execution_options(populate_existing=True))


def mark_ready(db, run, op):
    # The event is committed with readiness; legacy successful operations have no event.
    if db.get(ParseWakeup, op.id) is None:
        db.add(ParseWakeup(operation_id=op.id, run_id=run.id, instance_id=run.instance_id))


def wake_finished_run(db, run):
    if run.kind not in {'WORKFLOW', 'IMPORT', 'METADATA'}:
        return
    if not db.scalar(select(ParseWakeup.operation_id).where(ParseWakeup.run_id == run.id,
                                                           ParseWakeup.consumed_at.is_(None)).limit(1)):
        return
    lock_instance(db, run.instance_id)
    events = list(db.scalars(select(ParseWakeup).where(ParseWakeup.run_id == run.id,
        ParseWakeup.consumed_at.is_(None)).execution_options(populate_existing=True)))
    if not events:
        return
    policy = db.get(ParsePolicy, run.instance_id, populate_existing=True)
    datasets = list(dict.fromkeys(run.config_snapshot.get('dataset_ids', [])))
    if policy is None and datasets:
        policy = ParsePolicy(instance_id=run.instance_id, dataset_ids=datasets, enabled=True,
                                 interval_minutes=30, running_threshold=20, round_limit=60,
                                 parse_retry_limit=2)
        db.add(policy)
        db.flush()
    if policy is not None and policy.enabled and datasets:
        start_sessions(db, policy, datasets, 'WORKFLOW')
    for event in events:
        event.consumed_at = now()


def _queue_round(db, policy, sessions, trigger, current):
    first = None
    for session in sessions:
        previous = db.get(Run, session.last_run_id, populate_existing=True) if session.last_run_id else None
        if previous is not None and previous.status in {'QUEUED', 'RUNNING'}:
            first = first or previous
            continue
        run = Run(kind='PARSE_ROUND', instance_id=policy.instance_id, trigger=trigger,
                  config_snapshot={**session.config_snapshot, 'dataset_ids': [session.dataset_id],
                    'parse_session_generations': {session.id: session.generation}})
        db.add(run)
        db.flush()
        session.last_run_id = run.id
        session.next_due_at = current + timedelta(minutes=session.config_snapshot['interval_minutes'])
        policy.last_run_id, policy.next_due_at = run.id, None
        first = first or run
    return first


def start_sessions(db, policy, dataset_ids, trigger='MANUAL'):
    lock_instance(db, policy.instance_id)
    current, sessions = now(), []
    for dataset in dict.fromkeys(dataset_ids):
        session = db.scalar(select(ParseSession).where(ParseSession.instance_id == policy.instance_id,
            ParseSession.dataset_id == dataset, ParseSession.status.in_(OPEN)).with_for_update()
            .execution_options(populate_existing=True))
        if session is None:
            session = ParseSession(instance_id=policy.instance_id, dataset_id=dataset, generation=1,
                                  config_snapshot={key: getattr(policy, key) for key in (
                                      'interval_minutes', 'running_threshold', 'round_limit',
                                      'parse_retry_limit')})
            db.add(session)
        else:
            session.generation += 1
        session.status, session.error, session.read_failures = 'ACTIVE', None, 0
        session.next_due_at, session.finished_at = current, None
        sessions.append(session)
    db.flush()
    return _queue_round(db, policy, sessions, trigger, current), sessions


def schedule_sessions(db, current):
    identifiers = list(db.scalars(select(ParseSession.instance_id).where(
        ParseSession.status == 'ACTIVE', ParseSession.read_failures == 0,
        ParseSession.next_due_at <= current).distinct()))
    for identifier in identifiers:
        lock_instance(db, identifier)
        policy = db.get(ParsePolicy, identifier)
        sessions = list(db.scalars(select(ParseSession).where(ParseSession.instance_id == identifier,
            ParseSession.status == 'ACTIVE', ParseSession.read_failures == 0,
            ParseSession.next_due_at <= current).with_for_update().execution_options(populate_existing=True)))
        if policy is not None and sessions:
            _queue_round(db, policy, sessions, 'POLL', current)
        db.commit()


def _uncertain(session, policy, current, code, error=None):
    session.read_failures += 1
    session.error = error or {'code': code, 'message': '解析状态未能完整确认；保留占位，等待只读重试或手动重启'}
    session.status = 'BLOCKED' if session.read_failures >= 3 else session.status
    session.next_due_at = None if session.status == 'BLOCKED' else current + timedelta(minutes=session.config_snapshot['interval_minutes'])


def _settle(session, policy, stats, current):
    session.read_failures, session.error = 0, None
    session.had_errors = bool(stats.get('failed_count'))
    if stats.get('unstarted_count', 0):
        session.status = 'ACTIVE'
    elif stats.get('load_count', 0):
        session.status = 'DRAINING'
    else:
        session.status = 'COMPLETED_WITH_ERRORS' if session.had_errors else 'COMPLETED'
    if session.status in {'ACTIVE', 'DRAINING'}:
        session.next_due_at = current + timedelta(minutes=session.config_snapshot['interval_minutes'])
    else:
        session.next_due_at, session.finished_at = None, current


def finish_round(db, run):
    generations = run.config_snapshot.get('parse_session_generations', {})
    if not generations:
        return
    lock_instance(db, run.instance_id)
    policy = db.get(ParsePolicy, run.instance_id)
    if policy is None:
        return
    summary = run.result.get('round_summary', {})
    reason = summary.get('blocked_reason')
    for identifier, generation in generations.items():
        session = db.get(ParseSession, identifier, populate_existing=True)
        if session is None or session.status not in {'ACTIVE', 'DRAINING'}:
            continue
        if session.generation != generation:
            # A newer readiness event wins over this older round's empty result.
            continue
        if reason in UNCERTAIN or run.status == 'FAILED':
            _uncertain(session, policy, now(), reason or 'STATE_QUERY_INCOMPLETE', run.error)
        elif reason == 'INSTANCE_BUSY':
            session.next_due_at = now() + timedelta(minutes=session.config_snapshot['interval_minutes'])
        else:
            stats = summary.get('dataset_stats', {}).get(session.dataset_id)
            if stats is not None:
                _settle(session, policy, stats, now())
    db.commit()


def round_allowed(db, run, dataset_id=None):
    generations = run.config_snapshot.get('parse_session_generations', {})
    if not generations:
        return True
    return any((session := db.get(ParseSession, identifier, populate_existing=True)) is not None
               and session.status == 'ACTIVE' and (dataset_id is None or session.dataset_id == dataset_id)
               for identifier in generations)


def stop_sessions(db, instance_id):
    lock_instance(db, instance_id)
    for session in db.scalars(select(ParseSession).where(ParseSession.instance_id == instance_id,
                                                        ParseSession.status.in_(OPEN)).with_for_update()):
        session.status, session.next_due_at = 'PAUSED', None
        session.generation += 1
    for run in db.scalars(select(Run).where(Run.instance_id == instance_id, Run.kind == 'PARSE_ROUND',
                                           Run.status == 'QUEUED')):
        if run.config_snapshot.get('parse_session_generations'):
            run.status, run.finished_at = 'SKIPPED', now()
            run.error = {'code': 'PARSE_SESSION_PAUSED', 'message': '按需解析会话已暂停'}
    db.flush()
    # Publish the pause before waiting so the sender cannot start another batch.
    db.commit()
    with advisory_locks(db.get_bind(), ['parse-send:' + instance_id], wait=True):
        pass


def _document_status_page(remote, dataset_id, status, page=1, page_size=100):
    documents = getattr(remote, 'documents', None)
    if callable(documents):
        return documents(dataset_id, page=page, page_size=page_size, parse_status=status)
    rows = [item for item in remote.iter_documents(dataset_id)
            if item.get('parse_status') == status]
    start = (page - 1) * page_size
    items = rows[start:start + page_size]
    return {'items': items, 'total': len(rows), 'page': page, 'page_size': page_size,
            'has_more': page * page_size < len(rows)}


def gather_status_documents(remote, dataset_id, status):
    items, page, total = [], 1, None
    seen = set()
    while True:
        result = _document_status_page(remote, dataset_id, status, page)
        if total is None:
            total = result.get('total')
        elif result.get('total') != total:
            raise AppError('REMOTE_PAGINATION_CHANGED', '远端文档总数在解析状态查询中变化', 502)
        for item in result.get('items', []):
            identifier = item.get('document_id')
            if identifier in seen:
                raise AppError('REMOTE_PAGINATION_CHANGED', '远端解析状态分页出现重复文档', 502)
            seen.add(identifier)
            items.append(item)
        if not result.get('has_more'):
            return items, total if total is not None else len(items)
        page += 1


def status_document_total(remote, dataset_id, status):
    result = _document_status_page(remote, dataset_id, status, 1, 1)
    return result.get('total') if type(result.get('total')) is int else 0


def bounded_unstarted_documents(remote, dataset_id, limit):
    items, page, total = [], 1, None
    while len(items) < limit:
        result = _document_status_page(remote, dataset_id, 'UNSTART', page)
        if total is None:
            total = result.get('total')
        elif result.get('total') != total:
            raise AppError('REMOTE_PAGINATION_CHANGED', '远端文档总数在候选查询中变化', 502)
        items.extend(result.get('items', []))
        if not result.get('has_more'):
            break
        page += 1
    return items[:limit], total if total is not None else len(items)


def parse_retry_marker(op):
    marker = op.input_data.get('parse_retry')
    if not isinstance(marker, dict):
        return None
    limit = marker.get('limit')
    used = marker.get('used')
    root = marker.get('root_operation_id')
    if type(limit) is not int or not 0 <= limit <= 5 or type(used) is not int or used < 0 or not root:
        return None
    return marker


def initialize_parse_retry(run, op):
    limit = run.config_snapshot.get('parse_retry_limit', 0)
    if type(limit) is not int or not 0 <= limit <= 5:
        limit = 0
    marker = {'limit': limit, 'used': 0, 'root_operation_id': op.id}
    op.input_data = {**(op.input_data or {}), 'parse_retry': deepcopy(marker)}
    op.result = {**(op.result or {}), 'parse_retry': deepcopy(marker)}


def parse_retry_recoverable(op):
    if op.status != 'FAILED':
        return False
    error = op.error or {}
    code, status = str(error.get('code') or ''), error.get('http_status')
    if code in {'PARSE_CANCEL', 'CREDENTIAL_DECRYPTION_FAILED'} or code.startswith(('INVALID_', 'UNSAFE_')):
        return False
    if status in {400, 401, 403, 404, 405, 409, 422}:
        return False
    return (error.get('retryable') is True or status == 429
            or type(status) is int and status >= 500
            or code in {'RAGFLOW_TIMEOUT', 'RAGFLOW_RESPONSE_INVALID', 'RAGFLOW_HTTP_ERROR',
                        'RAGFLOW_BUSINESS_ERROR', 'PARSE_FAIL', 'PARSE_NOT_ACCEPTED',
                        'PARSE_ACCEPTANCE_UNKNOWN', 'INTERRUPTED_WRITE'})


def parse_operation_pending(op):
    if op.result.get('superseded_by'):
        return False
    if op.status in {'PENDING', 'RUNNING', 'UNKNOWN'}:
        return True
    marker = parse_retry_marker(op)
    return (op.status == 'FAILED' and marker is not None
            and marker['used'] < marker['limit'] and parse_retry_recoverable(op))


def parse_retry_in_progress(db, run):
    for op in db.scalars(select(Operation).where(Operation.run_id == run.id, Operation.step == 'parse')):
        marker = parse_retry_marker(op)
        if marker is not None and parse_operation_pending(op):
            return True
    return False


def _retry_session_allowed(db, run, dataset_id):
    generations = run.config_snapshot.get('parse_session_generations', {})
    if not generations:
        return True
    return any((session := db.get(ParseSession, identifier, populate_existing=True)) is not None
               and session.status in {'ACTIVE', 'DRAINING'}
               and session.dataset_id == dataset_id for identifier in generations)


def _retry_due(marker, op):
    value = marker.get('next_attempt_at')
    if value:
        try:
            return as_utc(datetime.fromisoformat(value)) <= now()
        except (TypeError, ValueError):
            return False
    delay = (op.error or {}).get('retry_after')
    if not delay:
        return True
    failure = op.result.get('failure_at')
    try:
        return as_utc(datetime.fromisoformat(failure)) + timedelta(seconds=delay) <= now()
    except (TypeError, ValueError):
        return False


def retry_parse_operation(db, run, op, remote, remote_item=None):
    """Retry one failed parse action in the same round after a read-before-write check."""
    marker = parse_retry_marker(op)
    if marker is None or marker['used'] >= marker['limit'] or not _retry_due(marker, op):
        return False
    if op.status != 'PENDING' and not parse_retry_recoverable(op):
        return False
    if not _retry_session_allowed(db, run, op.dataset_id):
        return False
    if remote_item is None:
        remote_item = remote.get_document(op.dataset_id, op.document_id)
    status = remote_item.get('parse_status') if remote_item else 'UNKNOWN'
    from .executor import check_guard, failed, observe_parse, send_intent, succeeded
    if status == 'DONE':
        succeeded(op)
        db.commit()
        return True
    if status in {'RUNNING', 'SCHEDULE'}:
        observe_parse(db, op, remote_item)
        db.commit()
        return True
    if status == 'CANCEL':
        return False
    if status not in {'UNSTART', 'FAIL'}:
        return False
    check_guard(db)
    attempt = op
    if op.status != 'PENDING':
        next_marker = {**marker, 'used': marker['used'] + 1, 'next_attempt_at': None}
        attempt = Operation(
            run_id=op.run_id, file_id=op.file_id, document_ref_id=op.document_ref_id,
            dataset_id=op.dataset_id, document_id=op.document_id, step='parse',
            attempt=op.attempt + 1, status='PENDING',
            input_data={**deepcopy(op.input_data), 'parse_retry': deepcopy(next_marker)},
            result={'parse_retry': deepcopy(next_marker), 'submitted': False},
        )
        db.add(attempt)
        db.flush()
        op.result = {**op.result, 'superseded_by': attempt.id}
        db.commit()
    try:
        send_intent(db, [attempt])
        response = remote.submit_parse(attempt.dataset_id, [attempt.document_id])
        accepted = response.get('accepted_ids') if isinstance(response, dict) else None
        if accepted is not None and attempt.document_id not in accepted:
            failed(attempt, AppError('PARSE_ACCEPTANCE_UNKNOWN', '解析重试缺少逐项受理结果'), True)
        else:
            attempt.status, attempt.accepted_at = 'RUNNING', now()
            attempt.result = {**attempt.result, 'submitted': True, 'parse_status': 'UNSTART'}
        db.commit()
    except Exception as error:
        failed(attempt, error, uncertain=attempt.sent_at is not None)
        db.commit()
    return True


def submit_batch(db, run, dataset, batch, remote):
    from .executor import send_intent
    with advisory_locks(db.get_bind(), ['parse-send:' + run.instance_id], wait=True):
        if not round_allowed(db, run, dataset):
            raise AppError('PARSE_SESSION_PAUSED', '按需解析会话已暂停')
        send_intent(db, batch)
        return remote.submit_parse(dataset, [op.document_id for op in batch])


def poll_sessions(db, settings, current=None):
    from .executor import check_guard, client_for, observe_parse, error_value
    current = current or now()
    sessions = list(db.scalars(select(ParseSession).where(
        ParseSession.status.in_(['ACTIVE', 'DRAINING']), ParseSession.next_due_at <= current)))
    for session in sessions:
        if session.status == 'ACTIVE' and not session.read_failures:
            continue
        check_guard(db)
        generation = session.generation
        remote = None
        with advisory_lock(db.get_bind(), 'instance:' + session.instance_id) as (locked, _):
            if not locked:
                continue
            try:
                remote = client_for(db, session.instance_id, settings)
                if session.dataset_id not in {item['id'] for item in remote.iter_datasets()}:
                    raise ValueError('知识库可见性未能完整确认')
                states = {}
                for status in ('RUNNING', 'SCHEDULE'):
                    records, _ = gather_status_documents(remote, session.dataset_id, status)
                    states.update({item['document_id']: item for item in records})
                ops = list(db.scalars(select(Operation).join(Run, Run.id == Operation.run_id).where(
                    Run.instance_id == session.instance_id, Operation.dataset_id == session.dataset_id,
                    CURRENT_BUSINESS_OPERATIONS, Operation.step == 'parse',
                    Operation.status.in_(['PENDING', 'RUNNING', 'UNKNOWN']))))
                for op in ops:
                    item = states.get(op.document_id)
                    if item is None:
                        item = remote.get_document(op.dataset_id, op.document_id)
                    observe_parse(db, op, item)
                uncertain = any(op.status == 'UNKNOWN' for op in ops)
                occupying = {op.document_id for op in ops if op.status in {'PENDING', 'RUNNING'}}
                unstarted = status_document_total(remote, session.dataset_id, 'UNSTART')
                stats = {
                    'unstarted_count': max(0, unstarted - len(occupying)),
                    'load_count': len({item['document_id'] for item in states.values()
                                       if item.get('parse_status') in {'RUNNING', 'SCHEDULE'}} | occupying),
                    'failed_count': status_document_total(remote, session.dataset_id, 'FAIL')
                                    + status_document_total(remote, session.dataset_id, 'CANCEL'),
                }
                lock_instance(db, session.instance_id)
                db.refresh(session)
                policy = db.get(ParsePolicy, session.instance_id)
                if policy and session.generation == generation and session.status in {'ACTIVE', 'DRAINING'}:
                    if uncertain:
                        _uncertain(session, policy, current, 'UNKNOWN_REMOTE_STATE')
                    else:
                        _settle(session, policy, stats, current)
                db.commit()
            except Exception as error:
                db.rollback()
                lock_instance(db, session.instance_id)
                db.refresh(session)
                policy = db.get(ParsePolicy, session.instance_id)
                if policy and session.generation == generation and session.status in {'ACTIVE', 'DRAINING'}:
                    _uncertain(session, policy, current, 'STATE_QUERY_INCOMPLETE', error_value(error))
                db.commit()
            finally:
                if remote is not None and hasattr(remote, 'close'):
                    remote.close()
