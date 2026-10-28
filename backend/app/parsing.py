"""Persistent demand parsing; policies are templates, sessions own their library scope."""
from datetime import timedelta

from sqlalchemy import select

from .core import AppError, as_utc, public_value
from .db import advisory_lock, advisory_locks
from .models import Connection, Operation, ParsePolicy, ParseSession, ParseWakeup, Run, now

OPEN = ('ACTIVE', 'DRAINING', 'PAUSED', 'BLOCKED')
UNCERTAIN = {'STATE_QUERY_INCOMPLETE', 'UNKNOWN_REMOTE_STATE', 'UNKNOWN_OPERATION'}


def policy_json(db, item, instance_id):
    fields = ('instance_id', 'dataset_ids', 'enabled', 'interval_minutes', 'running_threshold', 'round_limit', 'last_run_id')
    value = ({key: getattr(item, key) for key in fields} if item else {
        'instance_id': instance_id, 'dataset_ids': [], 'enabled': False, 'interval_minutes': 30,
        'running_threshold': 20, 'round_limit': 60, 'last_run_id': None})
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
                             interval_minutes=30, running_threshold=20, round_limit=60)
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
                                      'interval_minutes', 'running_threshold', 'round_limit')})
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
    session.had_errors = session.had_errors or bool(stats.get('failed_count'))
    if stats.get('unstarted_count', 0) and stats.get('unready_count', 0) >= stats['unstarted_count']:
        session.status, session.next_due_at = 'BLOCKED', None
        session.error = {'code': 'LOCAL_NOT_READY', 'message': '未开始文档尚未就绪，等待上游完成或手动重启'}
        return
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
        elif reason == 'UPSTREAM_PENDING':
            session.status, session.next_due_at = 'BLOCKED', None
            session.error = {'code': reason, 'message': '上游写入尚未确认，等待上游就绪事件或手动重启'}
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
                for item in remote.iter_documents(session.dataset_id):
                    key = item['document_id']
                    if key in states:
                        raise ValueError('远端分页出现重复文档')
                    states[key] = item
                ops = list(db.scalars(select(Operation).join(Run, Run.id == Operation.run_id).where(
                    Run.instance_id == session.instance_id, Operation.dataset_id == session.dataset_id,
                    Operation.step == 'parse', Operation.status.in_(['PENDING', 'RUNNING', 'UNKNOWN']))))
                for op in ops:
                    observe_parse(db, op, states.get(op.document_id))
                uncertain = any(item.get('parse_status') not in {'UNSTART', 'RUNNING', 'SCHEDULE', 'DONE', 'FAIL', 'CANCEL'}
                                for item in states.values()) or any(op.document_id not in states or op.status == 'UNKNOWN' for op in ops)
                occupying = {op.document_id for op in ops if op.status in {'PENDING', 'RUNNING'}}
                stats = {'unstarted_count': sum(item.get('parse_status') == 'UNSTART' and key not in occupying
                                                for key, item in states.items()),
                    'load_count': len(occupying | {key for key, item in states.items() if item.get('parse_status') in {'RUNNING', 'SCHEDULE'}}),
                    'failed_count': sum(item.get('parse_status') in {'FAIL', 'CANCEL'} for item in states.values())}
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
