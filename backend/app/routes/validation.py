from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter

from app.core import AppError
from app.integrations.sources import parse_source_time, validate_sql


def invalid(message, code='INVALID_INPUT'):
    raise AppError(code, message, 422)


def nonempty(value, field):
    if not isinstance(value, str) or not value.strip():
        invalid(f'{field} 必须为非空字符串')


def identifiers(value, field, required=True):
    if not isinstance(value, list) or (required and not value):
        invalid(f'{field} 必须为非空字符串数组')
    for entry in value:
        nonempty(entry, field)
    if len(value) != len(set(value)):
        invalid(f'{field} 不能重复')


def timezone(value):
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        invalid('时区无效')


def timestamp(value, timezone_name='Asia/Shanghai'):
    try:
        return parse_source_time(value, timezone_name)
    except AppError as error:
        invalid(error.message)


def connection_config(kind, config, secrets, settings):
    allowed = {'ca_bundle_name'}
    if kind == 'ragflow':
        allowed.add('is_default')
        if type(config.get('is_default', False)) is not bool:
            invalid('默认实例设置必须为布尔值')
    if kind in {'mysql', 'postgresql', 'gaussdb'}:
        allowed.add('sslmode')
        mode = config.get('sslmode', 'disable')
        if not isinstance(mode, str) or mode not in {'disable', 'require', 'verify-ca', 'verify-full'}:
            invalid('TLS/SSL 模式无效')
        verify_certificate = config.get('sslmode', 'disable') in {'verify-ca', 'verify-full'}
    else:
        allowed.add('verify_tls')
        if type(config.get('verify_tls', True)) is not bool:
            invalid('证书校验设置必须为布尔值')
        verify_certificate = config.get('verify_tls', True)
    required = {'base_url'} if kind == 'ragflow' else {'base_url', 'model'} if kind == 'model' else {'host', 'port', 'database', 'username'}
    allowed |= required
    if kind == 'model':
        allowed.add('timeout_seconds')
    if set(config) - allowed or required - set(config):
        invalid('连接配置字段缺失或不允许')
    ca = config.get('ca_bundle_name')
    if ca is not None and (not isinstance(ca, str) or not ca or any(char in ca for char in '/\\:') or ca in {'.', '..'} or verify_certificate and not (settings.ca_dir / ca).is_file()):
        invalid('CA 名称未在部署目录中挂载')
    for key in required - {'port'}:
        nonempty(config[key], key)
    if 'base_url' in config:
        url = urlsplit(config['base_url'])
        if url.scheme not in {'http', 'https'} or not url.hostname or url.username or url.password or url.query or url.fragment:
            invalid('服务根地址必须为不含凭据或查询参数的 HTTP/HTTPS URL')
    if 'port' in config and (type(config['port']) is not int or not 1 <= config['port'] <= 65535):
        invalid('端口必须为 1～65535 的整数')
    if 'timeout_seconds' in config and (type(config['timeout_seconds']) is not int or not 1 <= config['timeout_seconds'] <= 600):
        invalid('模型超时必须为 1～600 秒')
    secret_name = 'password' if kind in {'mysql', 'postgresql', 'gaussdb'} else 'api_key'
    if set(secrets) != {secret_name} or not isinstance(secrets.get(secret_name), str) or not secrets[secret_name]:
        invalid('连接凭据缺失或包含非法字段')


def parameters(value):
    if not isinstance(value, dict) or any(not isinstance(k, str) or isinstance(v, (dict, list)) for k, v in value.items()):
        invalid('绑定参数只允许标量或 null')


def metadata_mapping(mapping):
    if not isinstance(mapping, dict) or set(mapping) != {'locator', 'metadata'}:
        invalid('元数据映射需要 locator 与 metadata')
    locator, metadata = mapping['locator'], mapping['metadata']
    if not isinstance(locator, dict) or set(locator) - {'document_id', 'dataset_id', 'local_file_id', 'file_name'}:
        invalid('文档定位字段非法')
    if not set(locator) & {'document_id', 'local_file_id', 'file_name'}:
        invalid('必须配置明确文档定位字段')
    if not isinstance(metadata, dict) or not metadata:
        invalid('必须配置元数据字段映射')
    for key, value in {**locator, **metadata}.items():
        nonempty(key, '目标字段')
        nonempty(value, '源列名')


def source_sql(source, kind):
    nonempty(source.get('sql'), 'sql')
    nonempty(source.get('connection_id'), 'connection_id')
    parameters(source.get('parameters', {}))
    validate_sql(source['sql'], 'mysql' if kind == 'mysql' else 'postgres')
    if source.get('time_parameter'):
        from app.integrations.sources import validate_time_parameter
        validate_time_parameter(source, kind)


def workflow_structure(config):
    steps, source = config['steps'], config['source']
    order = ['download', 'upload', 'map', 'metadata', 'parse_ready']
    if not steps or steps != [step for step in order if step in steps]:
        invalid('步骤必须为固定顺序的非空子集', 'INVALID_STEP_INPUT')
    if not isinstance(source, dict):
        invalid('source 必须为对象')
    kind = source.get('type')
    source_fields = {
        'sql': {'type', 'connection_id', 'sql', 'parameters', 'mapping', 'start_at', 'timezone', 'time_parameter'},
        'local_files': {'type', 'file_ids'},
        'ragflow_files': {'type', 'folder_id', 'selection', 'remote_file_ids'},
        'metadata_sql': {'type', 'connection_id', 'sql', 'parameters', 'mapping', 'timezone'},
        'metadata_csv': {'type', 'mapping', 'timezone'},
        'datasets': {'type'},
    }
    if kind not in source_fields or set(source) - source_fields[kind]:
        invalid('来源类型或字段非法')
    if kind == 'sql':
        if steps[0] != 'download':
            invalid('SQL 入库必须从 download 开始', 'INVALID_STEP_INPUT')
        mapping = source.get('mapping')
        if not isinstance(mapping, dict) or set(mapping) - {'business_key', 'file_name', 'file_url', 'updated_at', 'metadata'}:
            invalid('下载映射非法')
        for key in ('file_name', 'file_url'):
            nonempty(mapping.get(key), key)
        for key in ('business_key', 'updated_at'):
            if mapping.get(key) not in (None, ''):
                nonempty(mapping[key], key)
        if 'time_parameter' in source:
            nonempty(source['time_parameter'], 'time_parameter')
        elif mapping.get('updated_at'):
            timestamp(source.get('start_at'), source.get('timezone', 'Asia/Shanghai'))
        timezone(source.get('timezone', 'Asia/Shanghai'))
        if 'upload' not in steps and 'map' in steps or 'map' not in steps and ('metadata' in steps or 'parse_ready' in steps):
            invalid('跳过步骤后缺少目标文档输入', 'INVALID_STEP_INPUT')
        if 'metadata' in steps and not mapping.get('metadata'):
            invalid('元数据步骤缺少来源映射', 'INVALID_STEP_INPUT')
    elif kind == 'local_files':
        identifiers(source.get('file_ids', []), 'file_ids', required=False)
        if 'download' in steps:
            invalid('本地文件来源不能执行 download', 'INVALID_STEP_INPUT')
    elif kind == 'ragflow_files':
        nonempty(source.get('folder_id'), 'folder_id')
        if source.get('selection') not in {'selected', 'unmapped_in_folder'}:
            invalid('远端文件选择方式非法')
        identifiers(source.get('remote_file_ids', []), 'remote_file_ids', required=False)
        if steps[0] != 'map' or 'metadata' in steps:
            invalid('远端文件缺少所选步骤输入', 'INVALID_STEP_INPUT')
    elif kind in {'metadata_sql', 'metadata_csv'}:
        if steps not in [['metadata'], ['metadata', 'parse_ready']]:
            invalid('独立元数据仅支持 metadata 和 parse_ready', 'INVALID_STEP_INPUT')
        metadata_mapping(source.get('mapping'))
        timezone(source.get('timezone', 'Asia/Shanghai'))
    elif steps != ['parse_ready']:
        invalid('知识库来源仅用于 parse_ready', 'INVALID_STEP_INPUT')
    if 'upload' in steps:
        folder = config.get('folder')
        if not isinstance(folder, dict):
            invalid('上传步骤需要文件夹', 'INVALID_STEP_INPUT')
        if 'filename_unique' in folder and type(folder['filename_unique']) is not bool:
            invalid('文件名唯一标识必须为布尔值')
        fields = set(folder) - {'filename_unique'}
        if folder.get('mode') == 'existing' and fields == {'mode', 'folder_id'}:
            nonempty(folder['folder_id'], 'folder_id')
        elif folder.get('mode') == 'create' and fields == {'mode', 'name'}:
            nonempty(folder['name'], 'folder.name')
        else:
            invalid('文件夹配置非法')
    need_datasets = 'map' in steps or kind in {'metadata_sql', 'metadata_csv', 'datasets'}
    identifiers(config.get('dataset_ids', []), 'dataset_ids', required=need_datasets)
    schedule = config.get('schedule')
    if schedule is not None:
        if not isinstance(schedule, dict) or set(schedule) - {'enabled', 'cron', 'timezone'}:
            invalid('调度字段非法')
        if type(schedule.get('enabled', False)) is not bool:
            invalid('enabled 必须为布尔值')
        timezone(schedule.get('timezone', 'Asia/Shanghai'))
        expression = schedule.get('cron')
        if not isinstance(expression, str) or len(expression.split()) != 5 or not croniter.is_valid(expression):
            invalid('Cron 必须为有效的五段表达式')
        if schedule.get('enabled'):
            if kind == 'metadata_csv' or kind == 'local_files' and not source.get('file_ids') or kind == 'ragflow_files' and source['selection'] == 'selected' and not source.get('remote_file_ids'):
                invalid('此来源缺少定时执行的已保存输入', 'INVALID_STEP_INPUT')
