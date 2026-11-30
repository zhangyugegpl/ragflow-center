import re
import unicodedata
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator

from app.schemas import Input


Name = Annotated[str, Field(min_length=1, max_length=200)]
Identifier = Annotated[str, Field(min_length=1, max_length=64)]
Kind = Literal['WORKFLOW', 'IMPORT', 'METADATA', 'PARSE_ROUND', 'RECONCILE', 'ANALYSIS']
RunStatus = Literal['RECEIVING', 'AWAITING_CONFIRMATION', 'QUEUED', 'RUNNING', 'SUCCEEDED', 'PARTIAL_FAILED', 'FAILED', 'NEEDS_REVIEW', 'SKIPPED', 'STOPPED']
DeliveryStatus = Literal['PENDING', 'SENDING', 'SUCCEEDED', 'FAILED', 'UNKNOWN', 'CANCELLED']
VARIABLES = {'instance_name', 'run_name', 'run_id', 'status', 'event_name', 'cycle', 'succeeded', 'failed',
             'running', 'pending', 'unknown', 'started_at', 'finished_at', 'event_at', 'error', 'link'}


class NamedInput(Input):
    @field_validator('name', check_fields=False)
    @classmethod
    def nonblank_name(cls, value):
        if value is not None and not value.strip():
            raise ValueError('名称不能为空白')
        return value


class ChannelConfig(Input):
    verify_tls: bool = True
    ca_bundle_name: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    timeout_seconds: int = Field(default=10, ge=1, le=120)

    @field_validator('ca_bundle_name')
    @classmethod
    def safe_ca_name(cls, value):
        if value is not None and (value in {'.', '..'} or any(char in value for char in '/\\:')):
            raise ValueError('CA 名称须为管理员挂载的单个文件名')
        return value


class ChannelSecrets(Input):
    webhook_url: Annotated[str, Field(max_length=2048)] | None = None


class ChannelWrite(NamedInput):
    name: Name
    type: Literal['wecom']
    enabled: bool = True
    config: ChannelConfig = Field(default_factory=ChannelConfig)
    secrets: ChannelSecrets


class ChannelPatch(NamedInput):
    name: Name | None = None
    type: Literal['wecom'] | None = None
    enabled: bool | None = None
    config: ChannelConfig | None = None
    secrets: ChannelSecrets | None = None


class MessageTemplate(Input):
    title: Annotated[str, Field(max_length=500)] = '{{instance_name}}｜{{run_name}}'
    body: Annotated[str, Field(max_length=4000)] = '通知原因：{{event_name}}'
    fields: list[Literal['step_counts', 'error', 'time', 'link']] = Field(default_factory=lambda: ['step_counts', 'error', 'time', 'link'])

    @model_validator(mode='after')
    def variables(self):
        for value in (self.title, self.body):
            if set(re.findall(r'\{\{\s*([^{}]+?)\s*\}\}', value)) - VARIABLES:
                raise ValueError('模板包含不支持的变量')
            if '{{' in re.sub(r'\{\{\s*[^{}]+?\s*\}\}', '', value) or '}}' in re.sub(r'\{\{\s*[^{}]+?\s*\}\}', '', value):
                raise ValueError('模板变量格式无效')
        if len(self.title.encode()) + len(self.body.encode()) > 3000:
            raise ValueError('模板过长，请为运行身份与统计保留正文空间')
        if len(self.fields) != len(set(self.fields)):
            raise ValueError('消息字段不能重复')
        return self


class TaskWrite(NamedInput):
    name: Name
    enabled: bool = True
    channel_ids: list[Identifier] = Field(min_length=1, max_length=100)
    instance_ids: list[Identifier] = Field(min_length=1, max_length=100)
    workflow_ids: list[Identifier] = Field(default_factory=list, max_length=1000)
    kinds: list[Kind] = Field(min_length=1, max_length=6)
    statuses: list[RunStatus] = Field(max_length=10)
    child_anomalies: bool = False
    parse_mode: Literal['final', 'submission', 'both'] = 'final'
    template: MessageTemplate = Field(default_factory=MessageTemplate)
    base_url: Annotated[str, Field(max_length=2000)] = ''

    @model_validator(mode='after')
    def trigger_required(self):
        if not self.statuses and not self.child_anomalies:
            raise ValueError('至少选择一个运行状态或开启子任务异常提醒')
        return self

    @field_validator('channel_ids', 'instance_ids', 'workflow_ids', 'kinds', 'statuses')
    @classmethod
    def unique(cls, value):
        if len(value) != len(set(value)) or any(not entry.strip() for entry in value):
            raise ValueError('筛选值不能为空白或重复')
        return value

    @field_validator('base_url')
    @classmethod
    def valid_base_url(cls, value):
        if not value:
            return value
        try:
            parsed = urlsplit(value)
            valid = (parsed.scheme in {'http', 'https'} and parsed.hostname and not parsed.username
                     and not parsed.password and '?' not in value and '#' not in value
                     and not any(char.isspace() or unicodedata.category(char) == 'Cc' for char in value))
            parsed.port
        except ValueError:
            valid = False
        if not valid:
            raise ValueError('系统地址须为无凭据和查询参数的 HTTP/HTTPS 地址')
        return value.rstrip('/')


class TaskPatch(NamedInput):
    name: Name | None = None
    enabled: bool | None = None
    channel_ids: list[Identifier] | None = None
    instance_ids: list[Identifier] | None = None
    workflow_ids: list[Identifier] | None = None
    kinds: list[Kind] | None = None
    statuses: list[RunStatus] | None = None
    child_anomalies: bool | None = None
    parse_mode: Literal['final', 'submission', 'both'] | None = None
    template: MessageTemplate | None = None
    base_url: Annotated[str, Field(max_length=2000)] | None = None


class TaskFilters(Input):
    name: Annotated[str, Field(max_length=200)] | None = None
    enabled: bool | None = None
    instance_id: Identifier | None = None


class DeliveryFilters(Input):
    task_id: Identifier | None = None
    channel_id: Identifier | None = None
    run_id: Identifier | None = None
    status: DeliveryStatus | None = None


class Selection(Input):
    all_matching: bool = False

    @model_validator(mode='after')
    def one_scope(self):
        ids = getattr(self, 'task_ids', None) if hasattr(self, 'task_ids') else self.delivery_ids
        if bool(ids) == self.all_matching:
            raise ValueError('必须选择明确 ID 或全部匹配，且不能同时使用')
        if ids is not None and len(ids) != len(set(ids)):
            raise ValueError('选择 ID 不能重复')
        if ids and self.filters.model_fields_set:
            raise ValueError('明确 ID 不能混用全部匹配筛选')
        return self


class TaskBulk(Selection):
    action: Literal['enable', 'disable', 'delete']
    task_ids: list[Identifier] | None = Field(default=None, min_length=1, max_length=1000)
    filters: TaskFilters = Field(default_factory=TaskFilters)


class DeliveryRetry(Selection):
    delivery_ids: list[Identifier] | None = Field(default=None, min_length=1, max_length=1000)
    filters: DeliveryFilters = Field(default_factory=DeliveryFilters)


class NotificationPreview(Input):
    task: TaskWrite
    run_id: Identifier | None = None
