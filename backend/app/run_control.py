"""Run controls have their own durable row so progress commits cannot erase a request."""
from sqlalchemy import exists, select

from .core import AppError, CURRENT_BUSINESS_OPERATIONS
from .models import Operation, Run, now


STEP = '_run_control'
HELD = {'PAUSING', 'PAUSED', 'STOPPING'}
TERMINAL = {'SUCCEEDED', 'FAILED', 'PARTIAL_FAILED', 'SKIPPED', 'STOPPED'}


class RunControlInterrupt(BaseException):
    # Business error handlers must never turn an operator request into a failed retry.
    pass


def record(db, run_id):
    return db.get(Operation, 'control_' + run_id, populate_existing=True)


def state(db, run_id):
    return db.scalar(select(Operation.result).where(Operation.id == 'control_' + run_id)) or {}


def put(db, run, **values):
    item = record(db, run.id)
    if item is None:
        item = Operation(id='control_' + run.id, run_id=run.id, step=STEP, status='SUCCEEDED', result={})
        db.add(item)
    item.result = {**item.result, **values, 'updated_at': now().isoformat()}
    db.flush()
    return item.result


def check(db):
    run_id = db.info.get('control_run_id')
    if run_id and state(db, run_id).get('state') in HELD | {'STOPPED'}:
        raise RunControlInterrupt()


def unresolved(db, run):
    return db.scalar(select(Operation.id).where(Operation.run_id == run.id, CURRENT_BUSINESS_OPERATIONS,
        ((Operation.status.in_(['RUNNING', 'UNKNOWN'])) |
         (Operation.result['write_uncertain'].as_boolean().is_(True)))).limit(1)) is not None


def describe(db, run):
    control = state(db, run.id)
    shown = 'DELETED' if control.get('deleted_at') else control.get('state') or run.status
    actions = []
    if not control.get('deleted_at'):
        if shown == 'PAUSED':
            actions = ['start', 'stop']
        elif shown in {'QUEUED', 'RUNNING'}:
            actions = (['start'] if shown == 'QUEUED' else []) + ['pause', 'stop']
        elif shown == 'PAUSING':
            actions = ['stop']
        elif run.status in TERMINAL and not unresolved(db, run):
            actions = ['delete']
    return {'status': shown, 'control_state': control.get('state'),
            'control_actions': actions, 'deleted_at': control.get('deleted_at')}


def visible_query(query, status=None):
    deleted = exists(select(Operation.id).where(Operation.run_id == Run.id, Operation.step == STEP,
                     Operation.result['deleted_at'].as_string().is_not(None)))
    if status == 'DELETED':
        return query.where(deleted)
    query = query.where(~deleted)
    held = exists(select(Operation.id).where(Operation.run_id == Run.id, Operation.step == STEP,
                  Operation.result['state'].as_string().in_(HELD)))
    if status in HELD:
        return query.where(exists(select(Operation.id).where(Operation.run_id == Run.id, Operation.step == STEP,
                          Operation.result['state'].as_string() == status)))
    return query.where(Run.status == status, ~held) if status else query


def settle(db, run, *, commit=True):
    with db.no_autoflush:
        db.execute(select(Run.id).where(Run.id == run.id).with_for_update())
        control = state(db, run.id)
    requested = control.get('state')
    if requested not in HELD:
        return False
    for op in db.scalars(select(Operation).where(Operation.run_id == run.id,
                          CURRENT_BUSINESS_OPERATIONS, Operation.status == 'RUNNING')):
        if op.step == 'parse' and op.accepted_at:
            continue  # Remote parsing continues to be observed, including after a local stop.
        if op.sent_at is not None and op.step in {'upload', 'map', 'metadata', 'parse'}:
            op.status = 'UNKNOWN'
            op.result = {**op.result, 'write_uncertain': True}
            op.error = {'code': 'WRITE_RESULT_UNCONFIRMED', 'message': '运行已中断，写入结果需先核实，已保留防重复写保护'}
        else:
            op.status = 'PENDING'
    stopped = requested == 'STOPPING'
    put(db, run, state='STOPPED' if stopped else 'PAUSED')
    run.status = 'STOPPED' if stopped else 'QUEUED'
    run.finished_at = now() if stopped else None
    if stopped:
        run.error = {'code': 'RUN_STOPPED', 'message': '运营人员已停止本次运行，已完成结果和未决保护保留'}
    db.commit() if commit else db.flush()
    return True


def change(db, run, action, idle, *, commit=True):
    control = state(db, run.id)
    current = describe(db, run)
    repeated = (action == 'pause' and current['status'] in {'PAUSED', 'PAUSING'} or
                action == 'stop' and current['status'] in {'STOPPED', 'STOPPING'})
    if repeated and not control.get('deleted_at'):
        return
    if action not in current['control_actions']:
        raise AppError('RUN_CONTROL_NOT_ALLOWED', '当前运行状态不允许此操作，请刷新查看可用动作', 409)
    if action == 'start':
        put(db, run, state=None)
        run.status, run.finished_at = 'QUEUED', None
    elif action == 'delete':
        put(db, run, deleted_at=now().isoformat())
    else:
        put(db, run, state='PAUSING' if action == 'pause' else 'STOPPING')
        if idle:
            settle(db, run, commit=False)
    db.commit() if commit else db.flush()
