"""Only explicit, public run fields can enter a notification."""
import re
from datetime import timezone, timedelta
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

from sqlalchemy import func, select

from .core import AppError, CURRENT_BUSINESS_OPERATIONS, as_utc, redact
from .models import Connection, Operation, now


STATUSES = {'RECEIVING': '接收中', 'AWAITING_CONFIRMATION': '待确认', 'QUEUED': '已排队',
    'RUNNING': '进行中', 'SUCCEEDED': '已完成', 'PARTIAL_FAILED': '部分失败', 'FAILED': '失败',
    'NEEDS_REVIEW': '待核对', 'SKIPPED': '已跳过', 'STOPPED': '已停止', 'PENDING': '待处理', 'UNKNOWN': '待核对'}
KINDS = {'WORKFLOW': '工作流', 'IMPORT': '导入', 'METADATA': '元数据', 'PARSE_ROUND': '解析轮次',
    'RECONCILE': '核对', 'ANALYSIS': '错误分析'}
STEPS = {'source_scan': '读取来源', 'download': '下载', 'upload': '上传', 'map': '首次映射', 'metadata': '元数据',
         'parse_ready': '解析候选就绪', 'parse': '解析', 'analyze': '错误分析', 'reconcile': '核对'}
TRIGGERS = {'MANUAL': '手动触发', 'CRON': '定时触发', 'SCHEDULE': '定时触发',
            'POLL': '自动检查', 'WORKFLOW': '工作流触发'}
COUNT_STATUSES = ('SUCCEEDED', 'FAILED', 'RUNNING', 'PENDING', 'UNKNOWN')
VARIABLES = {'instance_name', 'run_name', 'run_id', 'status', 'event_name', 'cycle', 'succeeded',
    'failed', 'running', 'pending', 'unknown', 'started_at', 'finished_at', 'event_at', 'error', 'link',
    'trigger', 'current_step', 'duration'}
DEFAULT_TEMPLATE = {'title': '{{instance_name}}｜{{run_name}}', 'body': '通知原因：{{event_name}}',
                    'fields': ['step_counts', 'error', 'time', 'link']}
TOKEN = re.compile(r'{{\s*([^{}]+?)\s*}}')


def display_time(value):
    return as_utc(value).astimezone(timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S') if value else '—'


def summary_error(error):
    if isinstance(error, dict):
        error = error.get('message') or error.get('code') or ''
    return redact(error)[:500]


def display_duration(started, finished):
    if not started:
        return '—'
    seconds = max(0, int((as_utc(finished) - as_utc(started)).total_seconds()))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return (f'{hours}小时' if hours else '') + (f'{minutes}分' if minutes else '') + (f'{seconds}秒' if seconds or not (hours or minutes) else '')


def snapshot_run(session, run, event_type, event_at=None):
    current = event_at or now()
    instance = session.get(Connection, run.instance_id) if run.instance_id else None
    counts = dict.fromkeys(COUNT_STATUSES, 0)
    steps = {}
    totals = session.execute(select(Operation.step, Operation.status, func.count()).where(
        Operation.run_id == run.id, CURRENT_BUSINESS_OPERATIONS).group_by(Operation.step, Operation.status))
    for name, status, amount in totals:
        if status in counts:
            counts[status] += amount
            step = steps.setdefault(name, dict.fromkeys(COUNT_STATUSES, 0))
            step[status] += amount
    event_name = {'parse_submission': '解析提交结果', 'parse_final': '最终解析结果',
                  'child_anomaly': '子任务异常', 'test': '渠道测试'}.get(event_type, '运行状态变更')
    error = summary_error(run.error)
    if not error:
        error = summary_error(session.scalar(select(Operation.error).where(Operation.run_id == run.id,
            CURRENT_BUSINESS_OPERATIONS, Operation.status.in_(['FAILED', 'UNKNOWN']), Operation.error.is_not(None))
            .order_by(Operation.created_at, Operation.id).limit(1)))
    accepted, waiting, unsubmitted = session.execute(select(
        func.count().filter(Operation.accepted_at.is_not(None)),
        func.count().filter(Operation.accepted_at.is_not(None), Operation.status.in_(['PENDING', 'RUNNING', 'UNKNOWN'])),
        func.count().filter(Operation.accepted_at.is_(None), Operation.sent_at.is_(None)))
        .where(Operation.run_id == run.id, CURRENT_BUSINESS_OPERATIONS, Operation.step == 'parse')).one()
    recovery = (run.result or {}).get('retry_summary')
    retry_summary = {key: max(0, recovery.get(key, 0)) if type(recovery.get(key, 0)) is int else 0
                     for key in ('recovered', 'exhausted', 'manual_review')} if isinstance(recovery, dict) else None
    return {'run_id': run.id, 'instance_id': run.instance_id, 'instance_name': (instance.name if instance else '未指定实例')[:200],
        'run_name': str(run.config_snapshot.get('name') or KINDS.get(run.kind, run.kind))[:200],
        'kind': run.kind, 'workflow_id': run.workflow_id, 'status': run.status, 'status_name': STATUSES.get(run.status, run.status),
        'cycle': run.notification_cycle or 1, 'trigger': TRIGGERS.get(run.trigger, run.trigger) or '—',
        'current_step': STEPS.get(run.current_step, run.current_step) or '—',
        'duration': display_duration(run.started_at, run.finished_at or current),
        'event_type': event_type, 'event_name': event_name, 'event_at': current.isoformat(),
        'started_at': display_time(run.started_at), 'finished_at': display_time(run.finished_at),
        'event_time': display_time(current), 'counts': counts, 'step_counts': steps, 'error': error,
        'parse_accepted': accepted, 'parse_waiting': waiting, 'parse_unsubmitted': unsubmitted,
        'retry_summary': retry_summary}


def validate_template(template):
    template = template or DEFAULT_TEMPLATE
    for key in ('title', 'body'):
        value = template.get(key, DEFAULT_TEMPLATE[key])
        if not isinstance(value, str) or len(value.encode('utf-8')) > 4096:
            raise AppError('NOTIFICATION_TEMPLATE_TOO_LONG', '模板标题或正文不得超过4096字节')
        unknown = set(TOKEN.findall(value)) - VARIABLES
        if unknown:
            raise AppError('NOTIFICATION_TEMPLATE_VARIABLE', '模板包含不支持的变量：' + '、'.join(sorted(unknown)))
    fields = template.get('fields', DEFAULT_TEMPLATE['fields'])
    if not isinstance(fields, list) or set(fields) - {'step_counts', 'error', 'time', 'link'}:
        raise AppError('NOTIFICATION_TEMPLATE_FIELDS', '消息字段不合法')


def truncate_bytes(value, budget):
    raw = value.encode('utf-8')
    if len(raw) <= budget:
        return value
    suffix = '…（已截短）'
    return raw[:max(0, budget - len(suffix.encode()))].decode('utf-8', errors='ignore') + suffix


def markdown_value(value, *, plain=False):
    text = str(value or '').replace('<', '＜').replace('>', '＞')
    if not plain:
        for character in ('\\', '`', '*', '_', '[', ']', '(', ')'):
            text = text.replace(character, '\\' + character)
    return text


def render_notification(snapshot, template=None, base_url=''):
    template = template or DEFAULT_TEMPLATE
    validate_template(template)
    mention_all = any('<@all>' in template.get(key, DEFAULT_TEMPLATE[key]) for key in ('title', 'body'))
    limit = 2048 if mention_all else 4096
    def display(value):
        return markdown_value(value, plain=mention_all)
    counts = snapshot.get('counts') or dict.fromkeys(COUNT_STATUSES, 0)
    link = ''
    if base_url and snapshot.get('run_id'):
        parsed = urlsplit(base_url)
        base = urlunsplit((parsed.scheme, parsed.netloc, quote(parsed.path.rstrip('/'), safe='/%'), '', ''))
        link = base + '/#runs?' + urlencode({'run_id': snapshot['run_id'], 'instance_id': snapshot.get('instance_id') or ''})
    values = {key: display(snapshot.get(key)) for key in VARIABLES}
    values.update(status=display(snapshot.get('status_name', snapshot.get('status', ''))), event_at=snapshot.get('event_time', ''),
                  link=link, **{key.lower(): str(counts.get(key, 0)) for key in COUNT_STATUSES})
    recovery = snapshot.get('retry_summary') or {}
    def replace(value):
        if mention_all:
            value = value.replace('<@all>', '').strip()
        return TOKEN.sub(lambda match: values[match.group(1)], value)
    title = truncate_bytes(replace(template.get('title', DEFAULT_TEMPLATE['title'])), 500)
    # Identity and actual operation totals always precede optional template text.
    core = (f'【{title}】\n运行：{values["run_name"]} · {values["run_id"] or "测试"} · 第{snapshot.get("cycle", 1)}轮\n'
            f'运行状态：{snapshot.get("status_name", snapshot.get("status", ""))}\n'
            f'子任务（操作项）：已完成{counts.get("SUCCEEDED", 0)}｜失败{counts.get("FAILED", 0)}｜进行中{counts.get("RUNNING", 0)}｜待处理{counts.get("PENDING", 0)}｜待核对{counts.get("UNKNOWN", 0)}\n'
            f'事件时间：{snapshot.get("event_time", "")}')
    if snapshot.get('retry_summary') is not None:
        core += f'\n阶段重试：自动恢复{recovery.get("recovered", 0)}｜重试耗尽{recovery.get("exhausted", 0)}｜需人工处理{recovery.get("manual_review", 0)}'
    if snapshot.get('notification_id'):
        core += '\n通知编号：' + snapshot['notification_id']
    if snapshot.get('event_type') == 'parse_submission':
        core += f'\n已提交{snapshot.get("parse_accepted", 0)}项，仍有{snapshot.get("parse_waiting", 0)}项等待远端结果'
    elif snapshot.get('event_type') == 'parse_final':
        core += f'\n本轮已受理{snapshot.get("parse_accepted", 0)}项，未提交{snapshot.get("parse_unsubmitted", 0)}项'
    if mention_all:
        # Preserve the explicit reminder even when optional text is truncated.
        core = '<@all>\n' + core
    optional = [replace(template.get('body', DEFAULT_TEMPLATE['body']))]
    fields = template.get('fields', DEFAULT_TEMPLATE['fields'])
    if 'step_counts' in fields:
        optional.extend(f'{display(STEPS.get(step, step))}：已完成{amounts.get("SUCCEEDED", 0)}｜失败{amounts.get("FAILED", 0)}｜待核对{amounts.get("UNKNOWN", 0)}'
                        for step, amounts in snapshot.get('step_counts', {}).items())
    if 'error' in fields and snapshot.get('error'):
        optional.append('错误摘要：' + display(snapshot['error']))
    if 'time' in fields:
        optional.append(f'开始：{snapshot.get("started_at", "—")}\n结束：{snapshot.get("finished_at", "—")}\n耗时：{snapshot.get("duration", "—")}')
    if 'link' in fields and link:
        optional.append('查看运行详情：' + link if mention_all else '[查看运行详情](' + link + ')')
    extra = '\n'.join(optional)
    content = core + ('\n' + extra if extra else '')
    warnings = []
    if len(content.encode('utf-8')) > limit:
        warnings.append('可选消息内容过长，已截短')
        content = core + '\n' + truncate_bytes(extra, limit - len(core.encode('utf-8')) - 1)
    return {'title': title, 'content': content, 'warnings': warnings}
