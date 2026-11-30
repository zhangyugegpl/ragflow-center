"""Keep stopped, unresolved metadata writes reserved without blocking unrelated work."""

from sqlalchemy import and_, exists, func, or_, select

from .core import AppError, CURRENT_BUSINESS_OPERATIONS
from .models import Document, File, Operation, Run


def uncertain_predicate():
    return CURRENT_BUSINESS_OPERATIONS & (
        (Operation.status == 'UNKNOWN') | (
            Operation.status.in_(['FAILED', 'RUNNING'])
            & Operation.result['write_uncertain'].as_boolean().is_(True)))


def _stopped_owner(instance_id=None):
    conditions = [Run.id == Operation.run_id, Run.status == 'STOPPED']
    if instance_id is not None:
        conditions.append(Run.instance_id == instance_id)
    return exists(select(Run.id).where(*conditions).correlate(Operation))


def isolated_metadata_predicate():
    file_matches = exists(select(File.id).where(
        File.id == Operation.file_id, File.id == Document.file_id,
        File.instance_id == Run.instance_id).correlate(Operation, Document, Run))
    owner_and_target = exists(select(Run.id).join(Document, and_(
        Document.id == Operation.document_ref_id,
        Document.instance_id == Run.instance_id,
        Document.dataset_id == Operation.dataset_id,
        Document.document_id == Operation.document_id)).where(
            Run.id == Operation.run_id, Run.status == 'STOPPED',
            func.length(func.trim(Run.instance_id)) > 0,
            or_(Operation.file_id.is_(None), file_matches)).correlate(Operation))
    return and_(uncertain_predicate(), Operation.step == 'metadata',
                Operation.sent_at.is_not(None),
                func.length(func.trim(Operation.dataset_id)) > 0,
                func.length(func.trim(Operation.document_id)) > 0, owner_and_target)


def stopped_metadata_target_predicate(instance_id, dataset_id, document_id):
    return and_(uncertain_predicate(), Operation.step == 'metadata',
                _stopped_owner(instance_id), Operation.dataset_id == dataset_id,
                Operation.document_id == document_id)


def metadata_target_isolated(db, instance_id, dataset_id, document_id):
    return db.scalar(select(Operation.id).where(
        stopped_metadata_target_predicate(instance_id, dataset_id, document_id)).limit(1)) is not None


def assert_metadata_target_available(db, instance_id, dataset_id, document_id):
    if metadata_target_isolated(db, instance_id, dataset_id, document_id):
        raise AppError('METADATA_TARGET_ISOLATED', '该文档属于已停止任务的未决元数据目标，保留隔离，未发起读写', 409)


def assert_file_available(db, instance_id, file):
    linked_document = exists(select(Document.id).where(
        Document.instance_id == instance_id, Document.file_id == file.id,
        or_(Document.id == Operation.document_ref_id, and_(
            Document.dataset_id == Operation.dataset_id,
            Document.document_id == Operation.document_id))).correlate(Operation))
    held = db.scalar(select(Operation.id).where(
        uncertain_predicate(), Operation.step == 'metadata', _stopped_owner(instance_id),
        or_(Operation.file_id == file.id, linked_document)).limit(1))
    if held is not None:
        raise AppError('FILE_TARGET_ISOLATED', '该文件关联已停止任务的未决元数据目标，保留原源值和扫描进度', 409)
