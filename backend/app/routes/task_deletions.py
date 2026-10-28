from fastapi import APIRouter, Depends
from sqlalchemy import and_, or_, select

from app.core import ACTIVE_RUNS, AppError
from app.models import Connection, File, ParsePolicy, Run, Workflow, now
from .common import database, get
from .validation import invalid

router = APIRouter()


@router.delete('/workflows/{id}')
def delete_workflow(id: str, db=Depends(database, scope='function')):
    item = get(db, Workflow, id)
    owned_runs = select(Run.id).where(Run.workflow_id == id)
    active = db.scalar(select(Run.id).where(Run.status.in_(ACTIVE_RUNS), or_(
        Run.workflow_id == id,
        and_(Run.kind == 'RECONCILE', Run.input_snapshot['source_run_id'].as_string().in_(owned_runs)),
    )).limit(1))
    if active:
        raise AppError('WORKFLOW_BUSY', '工作流有未结束或待核对运行，暂不能删除', 409)
    if (not item.identity_locked
            and not db.scalar(select(Run.id).where(Run.workflow_id == id).limit(1))
            and not db.scalar(select(File.id).where(File.workflow_id == id).limit(1))):
        db.delete(item)
    else:
        item.config = {**item.config, 'deleted_at': now().isoformat(),
                       'schedule': {**(item.config.get('schedule') or {}), 'enabled': False}}
        item.next_due_at = None
    db.flush()
    return {'id': id, 'deleted': True}


@router.delete('/connections/{id}/parse-policy')
def delete_parse_policy(id: str, db=Depends(database, scope='function')):
    # The connection also serializes policy creation when no policy row exists.
    connection = db.scalar(select(Connection).where(Connection.id == id).with_for_update())
    if connection is None:
        raise AppError('NOT_FOUND', '资源不存在', 404)
    if connection.type != 'ragflow':
        invalid('连接类型与所需资源不符')
    item = db.scalar(select(ParsePolicy).where(ParsePolicy.instance_id == id).with_for_update())
    if item is None:
        raise AppError('NOT_FOUND', '资源不存在', 404)
    # Legacy standalone rounds retain the existing deletion guard.
    active = list(db.scalars(select(Run).where(Run.instance_id == id, Run.kind == 'PARSE_ROUND',
                                              Run.status.in_(ACTIVE_RUNS))))
    if any(not run.config_snapshot.get('parse_session_generations') for run in active):
        raise AppError('PARSE_POLICY_BUSY', '解析策略有未结束或待核对轮次，暂不能删除', 409)
    from app.parsing import stop_sessions
    db.delete(item)
    stop_sessions(db, id)
    db.flush()
    return {'id': id, 'deleted': True}
