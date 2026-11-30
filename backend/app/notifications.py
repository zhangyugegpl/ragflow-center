"""Transactional notification outbox; delivery is deliberately outside business sessions."""
import hashlib
import logging
from copy import deepcopy
from contextlib import contextmanager
from datetime import timedelta

from sqlalchemy import or_, select, text

from .core import AppError, CURRENT_BUSINESS_OPERATIONS, as_utc, redact
from .models import NotificationChannel, NotificationDelivery, NotificationTask, Operation, Run, new_id, now
from .notification_rendering import (COUNT_STATUSES, DEFAULT_TEMPLATE, markdown_value, render_notification,
                                     snapshot_run, validate_template)


log = logging.getLogger(__name__)
TERMINAL_RUNS = {'SUCCEEDED', 'PARTIAL_FAILED', 'FAILED', 'NEEDS_REVIEW', 'SKIPPED', 'STOPPED'}
TERMINAL_DELIVERIES = {'SUCCEEDED', 'FAILED', 'UNKNOWN', 'CANCELLED'}


def active(item):
    return item is not None and item.enabled and item.deleted_at is None and not (item.config or {}).get('deleted_at')


def task_matches(task, run):
    config = task.config or {}
    return (active(task) and run.instance_id in config.get('instance_ids', [])
        and run.kind in config.get('kinds', [])
        and (not config.get('workflow_ids') or run.workflow_id in config['workflow_ids']))


def _enqueue(session, task, channel, run, event_type, snapshot, current):
    key = hashlib.sha256(f'{task.id}:{channel.id}:{run.id}:{run.notification_cycle or 1}:{event_type}'.encode()).hexdigest()
    if session.scalar(select(NotificationDelivery.id).where(NotificationDelivery.event_key == key)):
        return
    identifier = new_id()
    snapshot = {**snapshot, 'notification_id': identifier, 'endpoint_fingerprint': channel.endpoint_fingerprint}
    error = None
    try:
        rendered = render_notification(snapshot, task.config.get('template'), task.config.get('base_url', ''))
    except (AppError, ValueError, TypeError, KeyError):
        # Bad stored presentation settings cannot roll back a successful business transaction.
        error = '通知模板无法渲染，请修改任务模板后重发'
        rendered = render_notification(snapshot)
    values = dict(id=identifier, task_id=task.id, channel_id=channel.id, run_id=run.id,
        instance_id=run.instance_id, notification_cycle=run.notification_cycle or 1, event_type=event_type,
        event_key=key, snapshot=deepcopy(snapshot), content=rendered['content'], title=rendered['title'],
        task_name=task.name, channel_name=channel.name, run_name=snapshot['run_name'], event_at=current,
        status='FAILED' if error else 'PENDING', error=error, next_attempt_at=current)
    # Parallel file completions may race on the first anomaly: dedupe without aborting either business commit.
    if session.get_bind().dialect.name == 'postgresql':
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    session.execute(insert(NotificationDelivery).values(**values).on_conflict_do_nothing(index_elements=['event_key']))


def record_notifications(session, changes, settings):
    """Called after business flush, before commit; never owns the transaction or network."""
    if not changes:
        return
    current = now()
    tasks = list(session.scalars(select(NotificationTask).where(NotificationTask.enabled.is_(True),
                                                              NotificationTask.deleted_at.is_(None))))
    if not tasks:
        return
    # Business rows may already be locked in their own order; serialize only the derived event decisions.
    if session.get_bind().dialect.name == 'postgresql':
        for run_id in sorted(changes):
            key = int.from_bytes(hashlib.sha256(('notification-event:' + run_id).encode()).digest()[:8],
                                 'big', signed=True)
            session.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': key})
    runs = {run.id: run for run in session.scalars(select(Run).where(Run.id.in_(sorted(changes)))
        .order_by(Run.id).execution_options(populate_existing=True))}
    for run_id in sorted(changes):
        change = changes[run_id]
        run = runs.get(run_id)
        if run is None:
            continue
        from .run_control import state
        control = state(session, run.id)
        if control.get('deleted_at') or control.get('state') in {'PAUSING', 'PAUSED', 'STOPPING'}:
            continue
        matched = [task for task in tasks if task_matches(task, run)
            and task.enabled_since is not None and as_utc(task.enabled_since) <= current]
        if not matched:
            continue
        interested = [task for task in matched if
            change.get('status_changed') and run.status in task.config.get('statuses', [])
            or change.get('operations_changed') and task.config.get('child_anomalies')
            or (change.get('status_changed') or change.get('operations_changed'))
                and run.kind == 'PARSE_ROUND' and run.status in TERMINAL_RUNS
                and task.config.get('parse_mode', 'final') in {'final', 'both'}
                and (run.status in task.config.get('statuses', []) or task.config.get('child_anomalies'))]
        if not interested:
            continue
        has_anomaly = None
        snap = None
        retry_in_progress = (run.kind in {'WORKFLOW', 'IMPORT', 'METADATA'}
            and run.status in {'QUEUED', 'RUNNING'}
            and ('stage_retry_limit' in run.config_snapshot or 'stage_retry_limit' in run.input_snapshot))
        if run.kind == 'PARSE_ROUND':
            from .parsing import parse_retry_in_progress
            retry_in_progress = parse_retry_in_progress(session, run)
        for task in interested:
            config = task.config or {}
            status_match = change.get('status_changed') and run.status in config.get('statuses', [])
            if config.get('child_anomalies') and has_anomaly is None:
                has_anomaly = session.scalar(select(Operation.id).where(Operation.run_id == run.id,
                    CURRENT_BUSINESS_OPERATIONS, Operation.status.in_(['FAILED', 'UNKNOWN'])).limit(1)) is not None
            anomaly = (change.get('operations_changed') and config.get('child_anomalies')
                       and has_anomaly and not retry_in_progress)
            previous = list(session.scalars(select(NotificationDelivery).where(NotificationDelivery.task_id == task.id,
                NotificationDelivery.run_id == run.id, NotificationDelivery.notification_cycle == (run.notification_cycle or 1))))
            previous_anomaly = any('child_anomaly' in (item.snapshot or {}).get('reasons', []) for item in previous)
            if anomaly and previous_anomaly:
                anomaly = False
            events = []
            if run.kind != 'PARSE_ROUND':
                if status_match:
                    events.append('status:' + run.status)
            else:
                mode = config.get('parse_mode', 'final')
                # Active statuses can still be subscribed; terminal runs get explicit parse semantics.
                if status_match and run.status not in TERMINAL_RUNS:
                    events.append('status:' + run.status)
                if status_match and run.status in TERMINAL_RUNS and mode in {'submission', 'both'}:
                    events.append('parse_submission')
                if (change.get('status_changed') or change.get('operations_changed')) and mode in {'final', 'both'}:
                    if run.status in TERMINAL_RUNS and (run.status in config.get('statuses', [])
                        or config.get('child_anomalies') and (has_anomaly or previous_anomaly)):
                        unsettled = session.scalar(select(Operation.id).where(Operation.run_id == run.id,
                            CURRENT_BUSINESS_OPERATIONS, Operation.step == 'parse', or_(
                                Operation.accepted_at.is_not(None) & Operation.status.not_in(['SUCCEEDED', 'FAILED']),
                                Operation.sent_at.is_not(None) & (Operation.status == 'UNKNOWN'))).limit(1))
                        if unsettled is None and not retry_in_progress:
                            events.append('parse_final')
            if anomaly and not events:
                events.append('child_anomaly')
            for event_type in events:
                if snap is None:
                    snap = snapshot_run(session, run, 'status:' + run.status, current)
                snapshot = deepcopy(snap)
                snapshot.update(event_type=event_type,
                    event_name={'parse_submission': '解析提交结果', 'parse_final': '最终解析结果',
                        'child_anomaly': '子任务异常'}.get(event_type, '运行状态变更'))
                reasons = [event_type]
                if anomaly:
                    reasons.append('child_anomaly')
                    if event_type != 'child_anomaly':
                        snapshot['event_name'] += '；子任务异常'
                snapshot['reasons'] = list(dict.fromkeys(reasons))
                for channel_id in dict.fromkeys(task.channel_ids or []):
                    channel = session.get(NotificationChannel, channel_id)
                    if active(channel):
                        _enqueue(session, task, channel, run, event_type, snapshot, current)


def preview_notification(session, task_config, run_id=None, settings=None):
    config = task_config.get('config', task_config)
    run = session.get(Run, run_id) if run_id else None
    if run_id and run is None:
        from .core import AppError
        raise AppError('NOT_FOUND', '运行不存在', 404)
    if run is not None:
        snapshot = snapshot_run(session, run, 'status:' + run.status)
    else:
        snapshot = {'run_id': '示例运行ID', 'instance_id': (config.get('instance_ids') or [''])[0],
            'instance_name': '示例实例', 'run_name': '示例工作流', 'status': 'SUCCEEDED', 'status_name': '已完成',
            'cycle': 1, 'event_type': 'status:SUCCEEDED', 'event_name': '运行状态变更',
            'trigger': '手动触发', 'current_step': '元数据', 'duration': '1小时',
            'event_time': '2026-10-27 12:00:00', 'started_at': '2026-10-27 11:00:00',
            'finished_at': '2026-10-27 12:00:00', 'counts': dict(zip(COUNT_STATUSES, [12, 0, 0, 0, 0])),
            'step_counts': {}, 'error': ''}
    return {**render_notification(snapshot, config.get('template'), config.get('base_url', '')), 'sample': run is None}


def queue_test_notification(session, channel, settings=None):
    current, identifier = now(), new_id()
    snapshot = {'event_type': 'test', 'event_name': '渠道测试', 'event_at': current.isoformat(),
                'channel_name': channel.name, 'notification_id': identifier,
                'endpoint_fingerprint': channel.endpoint_fingerprint}
    delivery = NotificationDelivery(id=identifier, channel_id=channel.id, event_type='test', event_key=identifier,
        status='PENDING', channel_name=channel.name, title='通知渠道测试', snapshot=snapshot,
        content=f'【通知渠道测试】\n渠道：{markdown_value(channel.name)}\n这是一条显式测试消息。\n通知编号：{identifier}',
        event_at=current, next_attempt_at=current)
    session.add(delivery)
    session.flush()
    return delivery


create_test_delivery = queue_test_notification


def cancel_pending_deliveries(session, task_ids=None, channel_ids=None):
    if task_ids is None and channel_ids is None:
        return 0
    query = select(NotificationDelivery).where(NotificationDelivery.status.in_(['PENDING', 'SENDING']))
    if task_ids is not None:
        query = query.where(NotificationDelivery.task_id.in_(task_ids))
    if channel_ids is not None:
        query = query.where(NotificationDelivery.channel_id.in_(channel_ids))
    count = 0
    for delivery in session.scalars(query.with_for_update()):
        delivery.status, delivery.error = 'CANCELLED', '通知任务或渠道已停用或删除'
        if delivery.lease_token and delivery.attempt_log:
            history = deepcopy(delivery.attempt_log)
            history[-1].update(status='CANCELLED', error='发送前已取消', finished_at=now().isoformat())
            delivery.attempt_log = history
        delivery.lease_token, delivery.lease_expires_at = None, None
        count += 1
    return count


def retry_deliveries(session, deliveries):
    updated = skipped = 0
    for delivery in deliveries:
        if delivery.status not in TERMINAL_DELIVERIES or _eligible(session, delivery) is None:
            skipped += 1
            continue
        delivery.status, delivery.attempt_count = 'PENDING', 0
        delivery.retry_count = (delivery.retry_count or 0) + 1
        delivery.next_attempt_at, delivery.sent_at = now(), None
        delivery.lease_token, delivery.lease_expires_at, delivery.error, delivery.provider_code = None, None, None, None
        updated += 1
    return {'updated_count': updated, 'skipped_count': skipped}


def _eligible(session, delivery):
    channel = session.get(NotificationChannel, delivery.channel_id) if delivery.channel_id else None
    task = session.get(NotificationTask, delivery.task_id) if delivery.task_id else None
    snapshot = delivery.snapshot or {}
    if (channel is None or 'endpoint_fingerprint' not in snapshot
        or snapshot['endpoint_fingerprint'] != channel.endpoint_fingerprint):
        return None
    test_allowed = (delivery.event_type == 'test' and channel is not None and channel.deleted_at is None
                    and not (channel.config or {}).get('deleted_at'))
    allowed = test_allowed or (active(channel) and (not delivery.task_id or (active(task) and channel.id in (task.channel_ids or []))))
    return channel if allowed else None


@contextmanager
def notification_guard(settings, task_ids=None, channel_ids=None):
    """Management mutations and physical sends share these gates, through commit."""
    from .db import advisory_locks, engine_for
    names = ['notification-task:' + str(value) for value in (task_ids or [])]
    names.extend('notification-channel:' + str(value) for value in (channel_ids or []))
    with advisory_locks(engine_for(settings.database_url), names, wait=True) as (locked, _):
        if not locked:
            raise RuntimeError('Notification management gate unavailable')
        yield


def _claim(session, current):
    # A recovered lease was counted before the network call; it must not be counted again.
    stale = session.scalars(select(NotificationDelivery).where(NotificationDelivery.status == 'SENDING',
        NotificationDelivery.lease_expires_at <= current).with_for_update(skip_locked=True))
    for delivery in stale:
        history = deepcopy(delivery.attempt_log or [])
        if history:
            history[-1].update(status='UNKNOWN', error='发送进程中断，送达结果不明，后续重试可能重复', finished_at=current.isoformat())
        delivery.attempt_log, delivery.error = history, '发送进程中断，送达结果不明，后续重试可能重复'
        delivery.status = 'PENDING' if delivery.attempt_count < 3 else 'UNKNOWN'
        delivery.lease_token, delivery.lease_expires_at = None, None
        delivery.next_attempt_at = current
    session.flush()
    rows = session.scalars(select(NotificationDelivery).where(NotificationDelivery.status == 'PENDING',
        NotificationDelivery.next_attempt_at <= current).order_by(NotificationDelivery.next_attempt_at,
        NotificationDelivery.created_at).limit(100).with_for_update(skip_locked=True))
    for delivery in rows:
        channel = _eligible(session, delivery)
        if channel is None:
            delivery.status, delivery.error = 'CANCELLED', '通知任务或渠道已停用或删除'
            continue
        # This is only a queue hint; the sender reserves the authoritative budget inside its gate.
        timestamps = [float(value) for value in (channel.rate_timestamps or []) if float(value) > current.timestamp() - 60]
        if len(timestamps) >= 20:
            delivery.next_attempt_at = current + timedelta(seconds=max(0.1, min(timestamps) + 60 - current.timestamp()))
            continue
        if delivery.attempt_count >= 3:
            delivery.status, delivery.error = 'FAILED', '已达到自动投递尝试上限'
            continue
        delivery.status, delivery.lease_token = 'SENDING', new_id()
        delivery.lease_expires_at = current + timedelta(seconds=max(60, float((channel.config or {}).get('timeout_seconds', 10)) + 30))
        delivery.attempt_count += 1
        delivery.attempt_log = [*(delivery.attempt_log or []), {'attempt': delivery.attempt_count,
            'retry': delivery.retry_count, 'started_at': current.isoformat(), 'status': 'SENDING'}]
        session.flush()
        return delivery.id, delivery.lease_token, delivery.task_id, channel.id
    return None


def dispatch_once(settings, guard=None, sender=None, current=None):
    """One bounded iteration; injectable sender and clock keep tests fully offline."""
    from .db import advisory_lock, engine_for, session_factory
    if guard is not None and not guard():
        return False
    fixed_time = current
    current = current or now()
    # SQLite's local harness has no row locks; the advisory mutex also keeps claim tests deterministic.
    with advisory_lock(engine_for(settings.database_url), 'notification-dispatch-claim') as (locked, _):
        if not locked:
            return False
        with session_factory(settings)() as session:
            claim = _claim(session, current)
            session.commit()
    if claim is None:
        return False
    identifier, token, task_id, channel_id = claim
    with notification_guard(settings, task_ids=[task_id] if task_id else [], channel_ids=[channel_id]):
        return _send_claimed(settings, identifier, token, sender, fixed_time, guard)


def _defer_unsent(delivery, current, reason, next_attempt_at=None):
    history = deepcopy(delivery.attempt_log or [])
    if history:
        history[-1].update(status='CANCELLED', outcome='NOT_SENT', error=reason, finished_at=current.isoformat())
    delivery.attempt_log, delivery.error = history, reason
    delivery.status, delivery.next_attempt_at = 'PENDING', next_attempt_at or current
    delivery.attempt_count = max(0, delivery.attempt_count - 1)
    delivery.lease_token, delivery.lease_expires_at = None, None


def _send_claimed(settings, identifier, token, sender, current, guard=None):
    from .db import session_factory
    with session_factory(settings)() as session:
        delivery = session.scalar(select(NotificationDelivery).where(NotificationDelivery.id == identifier)
                                  .with_for_update().execution_options(populate_existing=True))
        if delivery is None or delivery.status != 'SENDING' or delivery.lease_token != token:
            return True
        channel = _eligible(session, delivery)
        if channel is None:
            delivery.status, delivery.error = 'CANCELLED', '发送前通知任务或渠道已停用或删除'
            delivery.lease_token, delivery.lease_expires_at = None, None
            session.commit()
            return True
        channel = session.scalar(select(NotificationChannel).where(NotificationChannel.id == channel.id)
            .with_for_update().execution_options(populate_existing=True))
        content = delivery.content
        permitted = guard is None or guard()
        checked_at = current or now()
        if (not permitted or delivery.lease_expires_at is None
            or as_utc(delivery.lease_expires_at) <= checked_at):
            reason = '发送前失去执行权限，本次未发送' if not permitted else '发送前领取租约已到期，本次未发送'
            _defer_unsent(delivery, checked_at, reason)
            session.commit()
            return True
        # Only actual request starts consume the shared minute budget; gate waits consume none.
        timestamps = [float(value) for value in (channel.rate_timestamps or []) if float(value) > checked_at.timestamp() - 60]
        if len(timestamps) >= 20:
            available = checked_at + timedelta(seconds=max(0.1, min(timestamps) + 60 - checked_at.timestamp()))
            _defer_unsent(delivery, checked_at, '共享Webhook已达到每分钟20条，本次未发送', available)
            session.commit()
            return True
        channel.rate_timestamps = timestamps + [checked_at.timestamp()]
        delivery.lease_expires_at = checked_at + timedelta(seconds=max(60, float((channel.config or {}).get('timeout_seconds', 10)) + 30))
        session.commit()
    if sender is None:
        from .integrations.notifications import send_notification
        sender = send_notification
    try:
        result = sender(channel, settings, content)
    except Exception:
        result = {'status': 'UNKNOWN', 'retryable': True, 'error': '通知传输异常，送达结果不明', 'provider_code': None}
    status = result.get('status') if result.get('status') in {'SUCCEEDED', 'FAILED', 'UNKNOWN'} else 'UNKNOWN'
    error = redact(result.get('error')) or None
    with session_factory(settings)() as session:
        delivery = session.scalar(select(NotificationDelivery).where(NotificationDelivery.id == identifier)
                                  .with_for_update().execution_options(populate_existing=True))
        if delivery is None or delivery.status != 'SENDING' or delivery.lease_token != token:
            return True
        completed = now() if current is None else current
        history = deepcopy(delivery.attempt_log or [])
        history[-1].update(status=status, error=error, provider_code=str(result.get('provider_code') or '')[:80],
                           finished_at=completed.isoformat())
        delivery.attempt_log, delivery.error = history, error
        delivery.provider_code = str(result['provider_code'])[:80] if result.get('provider_code') is not None else None
        delivery.lease_token, delivery.lease_expires_at = None, None
        delivery.status = status
        if status == 'SUCCEEDED':
            delivery.sent_at = completed
        elif result.get('retryable') and delivery.attempt_count < 3 and _eligible(session, delivery):
            delivery.status = 'PENDING'
            delivery.next_attempt_at = completed + timedelta(seconds=5 * delivery.attempt_count)
        channel = session.get(NotificationChannel, delivery.channel_id)
        if delivery.event_type == 'test' and channel:
            channel.last_test_at = completed
        session.commit()
    return True


def dispatch_notifications(settings, stop_event, guard=None):
    while not stop_event.is_set():
        try:
            worked = dispatch_once(settings, guard)
        except Exception:
            # Provider details and secret URLs never enter the worker log.
            log.error('通知投递循环暂时不可用，将自动重试')
            worked = False
        stop_event.wait(0.1 if worked else 1)
