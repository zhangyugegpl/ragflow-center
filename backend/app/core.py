import hashlib
import hmac
import json
import re
import secrets
from copy import deepcopy
from datetime import datetime, timezone

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select

from .models import File, Operation, new_id
from .settings import get_settings


class AppError(Exception):
    def __init__(self, code, message, status=422, fields=None):
        self.code, self.message, self.status = code, message, status
        self.fields = fields or []
        super().__init__(message)


def workflow_file(db, original, workflow_id, instance_id):
    if original.instance_id == instance_id:
        return original
    if not workflow_id or original.receive_status != 'RECEIVED' or not original.local_path:
        raise AppError('LOCAL_FILE_INCOMPLETE', '跨实例复用需要已落盘文件及明确工作流')
    key = 'local:' + original.id
    clone = db.scalar(select(File).where(File.workflow_id == workflow_id, File.instance_id == instance_id, File.business_key == key))
    if clone is None:
        from .integrations.downloads import stable_upload_name
        identifier = new_id()
        clone = File(id=identifier, instance_id=instance_id, workflow_id=workflow_id, business_key=key,
                     original_name=original.original_name, relative_path=original.relative_path,
                     upload_name=stable_upload_name(original.original_name, identifier),
                     local_path=original.local_path, checksum=original.checksum, size_bytes=original.size_bytes,
                     last_modified_ms=original.last_modified_ms, receive_status='RECEIVED', received_bytes=original.size_bytes,
                     source_version=original.source_version, source_values=deepcopy(original.source_values),
                     metadata_values=deepcopy(original.metadata_values))
        db.add(clone)
        db.flush()
    return clone


def password_hash(password):
    salt = secrets.token_bytes(16)
    value = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, 600000)
    return f'pbkdf2_sha256$600000${salt.hex()}${value.hex()}'


def verify_password(password, encoded):
    try:
        algorithm, rounds, salt, value = encoded.split('$')
        return algorithm == 'pbkdf2_sha256' and hmac.compare_digest(hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), int(rounds)).hex(), value)
    except (ValueError, TypeError):
        return False


def encrypt_secrets(value, settings=None):
    settings = settings or get_settings()
    return Fernet(settings.encryption_key()).encrypt(json.dumps(value, ensure_ascii=False).encode()).decode()


def decrypt_secrets(value, settings=None):
    settings = settings or get_settings()
    try:
        return json.loads(Fernet(settings.encryption_key()).decrypt(value.encode())) if value else {}
    except (InvalidToken, ValueError, TypeError):
        raise AppError('CREDENTIAL_DECRYPTION_FAILED', '凭据无法解密，请核对部署主密钥', 503) from None


def as_utc(value):
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def redact(value):
    text_value = str(value or '')
    text_value = re.sub(r'(?i)(authorization|api[_-]?key|password|token|secret)\s*[:=]\s*[^\s,;]+', r'\1=[REDACTED]', text_value)
    text_value = re.sub(r'(?i)Bearer\s+\S+', 'Bearer [REDACTED]', text_value)
    text_value = re.sub(r'https?://[^\s]+', '[URL]', text_value)
    return text_value[:2000]


def public_value(value):
    if isinstance(value, dict):
        return {key: public_value(item) for key, item in value.items() if not key.startswith('_') and key not in {'secrets', 'password', 'api_key', 'source_url', 'local_path', 'secrets_encrypted'}}
    if isinstance(value, list):
        return [public_value(item) for item in value]
    if isinstance(value, datetime):
        return as_utc(value).isoformat()
    return value


def idempotent(db, key, scope, payload, create):
    if not key or len(key) > 200:
        raise AppError('IDEMPOTENCY_KEY_REQUIRED', '必须提供 Idempotency-Key，长度不超过 200', 422)
    receipt_id = 'request_' + hashlib.sha256(key.encode()).hexdigest()
    fingerprint = hashlib.sha256(json.dumps({'scope': scope, 'payload': payload}, sort_keys=True, ensure_ascii=False, default=str, separators=(',', ':')).encode()).hexdigest()
    previous = db.get(Operation, receipt_id)
    if previous:
        if previous.input_data.get('fingerprint') != fingerprint:
            raise AppError('IDEMPOTENCY_CONFLICT', '同一请求键不能用于不同接口或输入', 409)
        return previous.result['body'], previous.result['status_code']
    response, status = create()
    db.flush()
    db.add(Operation(id=receipt_id, run_id=response.get('run_id'), step='_request', status='SUCCEEDED', input_data={'fingerprint': fingerprint}, result={'body': response, 'status_code': status}))
    db.flush()
    return response, status


def connection_data(connection, settings=None):
    settings = settings or get_settings()
    return {'id': connection.id, 'name': connection.name, 'type': connection.type, 'config': connection.config, 'secrets': decrypt_secrets(connection.secrets_encrypted, settings), '_settings': settings}


ACTIVE_RUNS = ('RECEIVING', 'AWAITING_CONFIRMATION', 'QUEUED', 'RUNNING', 'NEEDS_REVIEW')
BUSINESS_OPERATIONS = Operation.step != '_request'
CURRENT_BUSINESS_OPERATIONS = BUSINESS_OPERATIONS & Operation.result['superseded_by'].as_string().is_(None)
