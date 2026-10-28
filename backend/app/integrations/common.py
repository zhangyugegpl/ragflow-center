import os
import ssl
from pathlib import Path
from urllib.parse import urlsplit

from ..core import AppError
from ..settings import get_settings


def base_url(config):
    value = config.get('base_url', '')
    try:
        parsed = urlsplit(value)
        valid = parsed.scheme in {'http', 'https'} and parsed.hostname and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment
        parsed.port
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise AppError('INVALID_URL', '服务地址必须为无凭据、查询参数及片段的 HTTP/HTTPS 地址')
    return value.rstrip('/')


def ca_path(config, settings=None):
    name = config.get('ca_bundle_name')
    if name is None:
        return None
    if not isinstance(name, str) or not name or Path(name).name != name or any(char in name for char in '/\\:') or name in {'.', '..'}:
        raise AppError('INVALID_CA', 'CA 名称须为管理员挂载的单个文件名')
    root = (settings or get_settings()).ca_dir.resolve()
    path = (root / name).resolve()
    if path.parent != root or not path.is_file():
        raise AppError('INVALID_CA', '指定 CA 文件不存在或超出证书目录')
    return str(path)


def transport_config(kind, config, settings=None, *, new=False):
    result = dict(config)
    if kind in {'mysql', 'postgresql', 'gaussdb'}:
        # Old JDBC connections retain the deployment mode until explicitly saved in the UI.
        legacy = ((settings or get_settings()).gaussdb_sslmode
                  if kind == 'gaussdb' and os.getenv('OPS_GAUSSDB_VENDOR_DRIVER') == 'jdbc'
                  else 'verify-full')
        result.setdefault('sslmode', 'disable' if new else legacy)
        if not isinstance(result['sslmode'], str) or result['sslmode'] not in {'disable', 'require', 'verify-ca', 'verify-full'}:
            raise AppError('INVALID_TLS_MODE', 'TLS/SSL 模式无效')
    else:
        result.setdefault('verify_tls', True)
        if type(result['verify_tls']) is not bool:
            raise AppError('INVALID_TLS_MODE', '证书校验设置必须为布尔值')
    return result


def tls_context(config, settings=None):
    if config.get('verify_tls') is False or config.get('sslmode') == 'require':
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    try:
        context = ssl.create_default_context(cafile=ca_path(config, settings))
        context.check_hostname = config.get('sslmode') != 'verify-ca'
        return context
    except (OSError, ssl.SSLError):
        raise AppError('INVALID_CA', 'CA 文件无法加载') from None
