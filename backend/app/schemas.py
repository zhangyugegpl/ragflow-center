from typing import Any, Annotated, Literal
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator

from .settings import get_sql_max_length


def sql_length(value):
    maximum = get_sql_max_length()
    if len(value) > maximum:
        raise ValueError(f'SQL 长度不能超过 {maximum} 个字符')
    return value

Text = Annotated[str, Field(min_length=1, max_length=4096)]
SQLText = Annotated[str, Field(min_length=1), AfterValidator(sql_length)]
ConnectionType = Literal['ragflow', 'mysql', 'postgresql', 'gaussdb', 'model']
Step = Literal['download', 'upload', 'map', 'metadata', 'parse_ready']
StageRetryLimit = Annotated[int, Field(strict=True, ge=0, le=5)]


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Login(Input):
    username: Annotated[str, Field(min_length=1, max_length=128)]
    password: Text


class ConnectionWrite(Input):
    name: Annotated[str, Field(min_length=1, max_length=200)]
    type: ConnectionType
    config: dict[str, Any]
    secrets: dict[str, str]


class ConnectionPatch(Input):
    name: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    type: ConnectionType | None = None
    config: dict[str, Any] | None = None
    secrets: dict[str, str] | None = None


class WorkflowWrite(Input):
    name: Annotated[str, Field(min_length=1, max_length=200)]
    instance_id: Text
    steps: list[Step] = Field(min_length=1)
    source: dict[str, Any]
    folder: dict[str, Any] | None = None
    dataset_ids: list[Text] = Field(default_factory=list)
    schedule: dict[str, Any] | None = None
    stage_retry_limit: StageRetryLimit = 2


class WorkflowPatch(Input):
    name: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    instance_id: Text | None = None
    steps: list[Step] | None = None
    source: dict[str, Any] | None = None
    folder: dict[str, Any] | None = None
    dataset_ids: list[Text] | None = None
    schedule: dict[str, Any] | None = None
    stage_retry_limit: StageRetryLimit | None = None


class WorkflowRun(Input):
    file_ids: list[Text] | None = None
    remote_file_ids: list[Text] | None = None
    start_at_override: Text | None = None


class ImportEntry(Input):
    relative_path: Text
    size_bytes: int = Field(ge=0)
    last_modified_ms: int = Field(ge=0)


class ImportWrite(Input):
    workflow_id: Text
    entries: list[ImportEntry]


class ImportResume(Input):
    entries: list[ImportEntry]


class SQLPreview(Input):
    connection_id: Text
    sql: SQLText
    parameters: dict[str, Any] = Field(default_factory=dict)
    mapping: dict[str, Any]
    purpose: Literal['download', 'metadata']
    limit: int = Field(default=100, ge=1, le=100)
    time_parameter: Text | None = None
    timezone: Text = 'Asia/Shanghai'


class MetadataInput(Input):
    instance_id: Text
    dataset_ids: list[Text] = Field(min_length=1)
    mapping: dict[str, Any]
    timezone: Text = 'Asia/Shanghai'
    workflow_id: Text | None = None


class MetadataSQL(MetadataInput):
    connection_id: Text
    sql: SQLText
    parameters: dict[str, Any] = Field(default_factory=dict)


class OperationSelection(Input):
    operation_ids: list[Text] = Field(min_length=1, max_length=1000)

    @field_validator('operation_ids')
    @classmethod
    def unique(cls, value):
        if len(value) != len(set(value)):
            raise ValueError('操作 ID 不能重复')
        return value


class OperationFilters(Input):
    step: str | None = None
    status: str | None = None
    file_id: str | None = None
    document_id: str | None = None


class OperationRetry(Input):
    operation_ids: list[Text] | None = Field(default=None, min_length=1, max_length=1000)
    all_matching: bool = False
    filters: OperationFilters = Field(default_factory=OperationFilters)
    force_metadata_overwrite: bool = False
    confirm_metadata_overwrite: bool = False
    stage_retry_limit: StageRetryLimit | None = None

    @field_validator('stage_retry_limit')
    @classmethod
    def retry_limit_not_null(cls, value):
        if value is None:
            raise ValueError('阶段重试次数不能为 null')
        return value

    @field_validator('operation_ids')
    @classmethod
    def unique(cls, value):
        if value is not None and len(value) != len(set(value)):
            raise ValueError('操作 ID 不能重复')
        return value


class ParsePolicyWrite(Input):
    dataset_ids: list[Text] = Field(min_length=1)
    enabled: bool
    interval_minutes: int = Field(gt=0, le=10080)
    running_threshold: int = Field(gt=0, le=10000)
    round_limit: int = Field(gt=0, le=1000)
    parse_retry_limit: int = Field(default=2, ge=0, le=5)


class DocumentTarget(Input):
    dataset_id: Text
    document_id: Text


class AnalysisWrite(Input):
    instance_id: Text
    model_connection_id: Text
    documents: list[DocumentTarget] = Field(min_length=1, max_length=1000)
