from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def new_id():
    return uuid4().hex


def now():
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Operator(Base):
    __tablename__ = 'operator_account'
    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    username: Mapped[str] = mapped_column(String(128))
    password_hash: Mapped[str] = mapped_column(Text)
    session_hash: Mapped[str | None] = mapped_column(String(64))
    csrf_token: Mapped[str | None] = mapped_column(String(128))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failed_count: Mapped[int] = mapped_column(default=0)
    blocked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Connection(Base):
    __tablename__ = 'connections'
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(200))
    type: Mapped[str] = mapped_column(String(30))
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    secrets_encrypted: Mapped[str] = mapped_column(Text, default='')
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class Workflow(Base):
    __tablename__ = 'workflows'
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(200))
    instance_id: Mapped[str] = mapped_column(ForeignKey('connections.id'))
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    cursor: Mapped[dict | None] = mapped_column(JSON)
    identity_locked: Mapped[bool] = mapped_column(Boolean, default=False)
    next_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class Run(Base):
    __tablename__ = 'runs'
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=new_id)
    kind: Mapped[str] = mapped_column(String(30))
    workflow_id: Mapped[str | None] = mapped_column(ForeignKey('workflows.id'), index=True)
    instance_id: Mapped[str | None] = mapped_column(ForeignKey('connections.id'), index=True)
    status: Mapped[str] = mapped_column(String(40), default='QUEUED', index=True)
    trigger: Mapped[str] = mapped_column(String(20), default='MANUAL')
    notification_cycle: Mapped[int] = mapped_column(Integer, default=1, server_default='1')
    current_step: Mapped[str | None] = mapped_column(String(40))
    config_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    input_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[dict | None] = mapped_column(JSON)
    folder_id: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


_active = text("workflow_id IS NOT NULL AND status IN ('RECEIVING','AWAITING_CONFIRMATION','QUEUED','RUNNING','NEEDS_REVIEW')")
Index('one_active_run_per_workflow', Run.workflow_id, unique=True, postgresql_where=_active, sqlite_where=_active)


class File(Base):
    __tablename__ = 'files'
    __table_args__ = (UniqueConstraint('workflow_id', 'business_key'), UniqueConstraint('import_run_id', 'relative_path'))
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=new_id)
    instance_id: Mapped[str] = mapped_column(ForeignKey('connections.id'), index=True)
    workflow_id: Mapped[str | None] = mapped_column(ForeignKey('workflows.id'), index=True)
    import_run_id: Mapped[str | None] = mapped_column(ForeignKey('runs.id'), index=True)
    business_key: Mapped[str | None] = mapped_column(Text)
    relative_path: Mapped[str | None] = mapped_column(Text)
    original_name: Mapped[str] = mapped_column(Text)
    upload_name: Mapped[str] = mapped_column(Text)
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    last_modified_ms: Mapped[int | None] = mapped_column(BigInteger)
    local_path: Mapped[str | None] = mapped_column(Text)
    checksum: Mapped[str | None] = mapped_column(String(64))
    receive_status: Mapped[str] = mapped_column(String(20), default='PENDING')
    received_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    folder_id: Mapped[str | None] = mapped_column(String(128))
    remote_file_id: Mapped[str | None] = mapped_column(String(128))
    source_url: Mapped[str | None] = mapped_column(Text)
    source_version: Mapped[str | None] = mapped_column(Text)
    metadata_values: Mapped[dict] = mapped_column(JSON, default=dict)
    source_values: Mapped[dict] = mapped_column(JSON, default=dict)
    mapping_targets: Mapped[list | None] = mapped_column(JSON)
    error: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Document(Base):
    __tablename__ = 'documents'
    __table_args__ = (UniqueConstraint('instance_id', 'dataset_id', 'document_id'),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=new_id)
    instance_id: Mapped[str] = mapped_column(ForeignKey('connections.id'), index=True)
    dataset_id: Mapped[str] = mapped_column(String(128))
    document_id: Mapped[str] = mapped_column(String(128))
    file_id: Mapped[str | None] = mapped_column(ForeignKey('files.id'), index=True)
    ready_to_parse: Mapped[bool] = mapped_column(Boolean, default=False)
    metadata_version: Mapped[str | None] = mapped_column(Text)
    metadata_source: Mapped[str | None] = mapped_column(Text)
    parse_status: Mapped[str] = mapped_column(String(20), default='UNKNOWN')
    raw_parse_status: Mapped[str | None] = mapped_column(String(30))
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Operation(Base):
    __tablename__ = 'operations'
    id: Mapped[str] = mapped_column(String(128), primary_key=True, default=new_id)
    run_id: Mapped[str | None] = mapped_column(ForeignKey('runs.id'), index=True)
    file_id: Mapped[str | None] = mapped_column(ForeignKey('files.id'), index=True)
    document_ref_id: Mapped[str | None] = mapped_column(ForeignKey('documents.id'), index=True)
    dataset_id: Mapped[str | None] = mapped_column(String(128))
    document_id: Mapped[str | None] = mapped_column(String(128))
    step: Mapped[str] = mapped_column(String(40), index=True)
    status: Mapped[str] = mapped_column(String(20), default='PENDING', index=True)
    attempt: Mapped[int] = mapped_column(default=1)
    input_data: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[dict | None] = mapped_column(JSON)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


_parse_active = text("step = 'parse' AND status IN ('PENDING','RUNNING','UNKNOWN') AND document_ref_id IS NOT NULL")
Index('one_active_parse_per_document', Operation.document_ref_id, unique=True, postgresql_where=_parse_active, sqlite_where=_parse_active)


class ParsePolicy(Base):
    __tablename__ = 'parse_policies'
    instance_id: Mapped[str] = mapped_column(ForeignKey('connections.id'), primary_key=True)
    dataset_ids: Mapped[list] = mapped_column(JSON, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    interval_minutes: Mapped[int] = mapped_column(default=30)
    running_threshold: Mapped[int] = mapped_column(default=20)
    round_limit: Mapped[int] = mapped_column(default=60)
    parse_retry_limit: Mapped[int] = mapped_column(default=2)
    next_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_run_id: Mapped[str | None] = mapped_column(String(64))


class ParseSession(Base):
    __tablename__ = 'parse_sessions'
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=new_id)
    instance_id: Mapped[str] = mapped_column(ForeignKey('connections.id'), index=True)
    dataset_id: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(40), default='ACTIVE')
    generation: Mapped[int] = mapped_column(default=1)
    config_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    next_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_run_id: Mapped[str | None] = mapped_column(ForeignKey('runs.id'))
    read_failures: Mapped[int] = mapped_column(default=0)
    error: Mapped[dict | None] = mapped_column(JSON)
    had_errors: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


_session_open = text("status IN ('ACTIVE','DRAINING','PAUSED','BLOCKED')")
Index('one_open_parse_session_per_dataset', ParseSession.instance_id, ParseSession.dataset_id,
      unique=True, postgresql_where=_session_open, sqlite_where=_session_open)


class ParseWakeup(Base):
    __tablename__ = 'parse_wakeups'
    operation_id: Mapped[str] = mapped_column(ForeignKey('operations.id'), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey('runs.id'), index=True)
    instance_id: Mapped[str] = mapped_column(ForeignKey('connections.id'), index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class NotificationChannel(Base):
    __tablename__ = 'notification_channels'
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(200))
    type: Mapped[str] = mapped_column(String(30), default='wecom')
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    secrets_encrypted: Mapped[str] = mapped_column(Text, default='')
    endpoint_fingerprint: Mapped[str | None] = mapped_column(String(64), unique=True)
    rate_timestamps: Mapped[list] = mapped_column(JSON, default=list)
    last_test_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class NotificationTask(Base):
    __tablename__ = 'notification_tasks'
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(200))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    channel_ids: Mapped[list] = mapped_column(JSON, default=list)
    enabled_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=now)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class NotificationDelivery(Base):
    __tablename__ = 'notification_deliveries'
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=new_id)
    task_id: Mapped[str | None] = mapped_column(ForeignKey('notification_tasks.id'), index=True)
    channel_id: Mapped[str | None] = mapped_column(ForeignKey('notification_channels.id'), index=True)
    # Event recording must not acquire business row locks through foreign-key checks after operation writes.
    run_id: Mapped[str | None] = mapped_column(String(64), index=True)
    instance_id: Mapped[str | None] = mapped_column(String(64), index=True)
    notification_cycle: Mapped[int] = mapped_column(Integer, default=1)
    event_type: Mapped[str] = mapped_column(String(80))
    event_key: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(20), default='PENDING', index=True)
    snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    title: Mapped[str] = mapped_column(Text, default='')
    content: Mapped[str] = mapped_column(Text, default='')
    task_name: Mapped[str] = mapped_column(String(200), default='')
    channel_name: Mapped[str] = mapped_column(String(200), default='')
    run_name: Mapped[str] = mapped_column(String(200), default='')
    event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    attempt_log: Mapped[list] = mapped_column(JSON, default=list)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    lease_token: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(Text)
    provider_code: Mapped[str | None] = mapped_column(String(80))
