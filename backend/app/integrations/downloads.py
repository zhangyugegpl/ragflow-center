import hashlib
import ipaddress
import os
import re
import shutil
import socket
import tempfile
import time
import unicodedata
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from ..core import AppError
from ..settings import get_settings
from .common import tls_context


_RESERVED = re.compile(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', re.I)
_METADATA_ADDRESSES = {'169.254.169.254', '169.254.170.2', '100.100.100.200', 'fd00:ec2::254'}


def safe_relative_path(path):
    if not isinstance(path, str) or not path or '\\' in path or path.startswith('/'):
        raise AppError('INVALID_PATH', '相对路径非法')
    parts = path.split('/')
    for part in parts:
        if not part or part in {'.', '..'} or part.rstrip(' .') != part or _RESERVED.match(part) or any(ord(char) < 32 or char in ':<>"|?*' for char in part):
            raise AppError('INVALID_PATH', '相对路径包含穿越或系统保留名称')
    if len(path.encode('utf-8')) > 4096:
        raise AppError('INVALID_PATH', '相对路径过长')
    return path


def _byte_prefix(value, limit):
    return value.encode('utf-8')[:limit].decode('utf-8', errors='ignore')


def stable_upload_name(original_name, file_id, *, unique=True):
    name = unicodedata.normalize('NFC', str(original_name).replace('\\', '/').rsplit('/', 1)[-1])
    name = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]', '_', name).strip(' .') or 'file'
    suffix = Path(name).suffix
    if len(suffix.encode('utf-8')) > 24:
        suffix = ''
    stem = name[:-len(suffix)] if suffix else name
    if _RESERVED.match(stem):
        stem = '_' + stem
    marker = '__' + hashlib.sha256(str(file_id).encode()).hexdigest()[:20] if unique else ''
    return _byte_prefix(stem, 255 - len((marker + suffix).encode('utf-8'))) + marker + suffix


def _download_target(url, settings):
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    except (ValueError, TypeError):
        raise AppError('UNSAFE_URL', '文件 URL 非法') from None
    if parsed.scheme not in {'http', 'https'} or not host or parsed.username is not None or parsed.password is not None or parsed.fragment or any(ord(char) < 32 for char in url):
        raise AppError('UNSAFE_URL', '仅允许无认证信息的 HTTP/HTTPS 文件 URL')
    host = host.rstrip('.').encode('idna').decode('ascii').lower()
    hosts = {value.rstrip('.').lower() for value in settings.allowed_download_hosts}
    try:
        networks = [ipaddress.ip_network(value) for value in settings.allowed_download_networks]
        addresses = list(dict.fromkeys(info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))
    except (ValueError, OSError):
        raise AppError('DOWNLOAD_DNS_FAILED', '文件主机解析失败或部署允许范围配置非法', 502) from None
    if not addresses:
        raise AppError('DOWNLOAD_DNS_FAILED', '文件主机没有可用地址', 502)
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        network_allowed = any(ip in network for network in networks)
        if str(ip) in _METADATA_ADDRESSES or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or (not ip.is_global and not network_allowed):
            raise AppError('UNSAFE_URL', '文件主机解析为禁止的地址')
        if host not in hosts and not network_allowed:
            raise AppError('UNSAFE_URL', '文件主机不在部署允许范围内')
    original = httpx.URL(url)
    pinned = original.copy_with(host=addresses[0])
    host_header = f'[{host}]' if ':' in host else host
    if parsed.port is not None:
        host_header += ':' + str(port)
    return pinned, host_header, host


def download_file(url, destination, settings=None):
    settings = settings or get_settings()
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise AppError('FILE_ALREADY_EXISTS', '目标文件已存在，先核对已保存结果', 409)
    if shutil.disk_usage(destination.parent).free < settings.min_free_bytes:
        raise AppError('DISK_FULL', '磁盘剩余空间不足，已停止新下载', 507)
    started = time.monotonic()
    temporary = None
    try:
        context = tls_context({'ca_bundle_name': getattr(settings, 'download_ca_bundle_name', None)}, settings)
        with httpx.Client(trust_env=False, verify=context, follow_redirects=False, timeout=httpx.Timeout(60, connect=10)) as client:
            for redirect in range(6):
                remaining = settings.download_total_timeout - (time.monotonic() - started)
                if remaining <= 0:
                    raise AppError('DOWNLOAD_TIMEOUT', '文件下载超过总时限', 504)
                pinned, host_header, host = _download_target(url, settings)
                with client.stream('GET', pinned, headers={'Host': host_header, 'Accept-Encoding': 'identity'}, extensions={'sni_hostname': host}, timeout=httpx.Timeout(min(60, remaining), connect=min(10, remaining))) as response:
                    if response.is_redirect:
                        location = response.headers.get('location')
                        if not location or redirect == 5:
                            raise AppError('UNSAFE_URL', '文件重定向缺少目标或超过五次')
                        url = urljoin(url, location)
                        continue
                    if response.status_code != 200:
                        raise AppError('DOWNLOAD_HTTP_ERROR', f'文件服务返回 HTTP {response.status_code}', 502,
                                       http_status=response.status_code, retry_after=response.headers.get('Retry-After'),
                                       request_rejected=400 <= response.status_code < 500, request_method='GET')
                    if response.headers.get('content-encoding', 'identity').lower() != 'identity':
                        raise AppError('DOWNLOAD_ENCODING_UNSUPPORTED', '文件服务返回了未请求的压缩传输', 502)
                    try:
                        expected = int(response.headers['content-length']) if 'content-length' in response.headers else None
                    except ValueError:
                        raise AppError('DOWNLOAD_LENGTH_INVALID', '文件服务长度声明非法', 502) from None
                    if expected is not None and (expected < 0 or expected > settings.max_file_bytes):
                        raise AppError('INPUT_TOO_LARGE', '文件大小超过部署限额', 413)
                    if expected is not None and shutil.disk_usage(destination.parent).free - expected < settings.min_free_bytes:
                        raise AppError('DISK_FULL', '磁盘空间不足以保存文件', 507)
                    digest = hashlib.sha256()
                    size = 0
                    # Final names may already use the full 255-byte filename budget.
                    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix='.download-', suffix='.part', delete=False) as output:
                        temporary = Path(output.name)
                        for chunk in response.iter_raw():
                            if time.monotonic() - started > settings.download_total_timeout:
                                raise AppError('DOWNLOAD_TIMEOUT', '文件下载超过总时限', 504)
                            size += len(chunk)
                            if size > settings.max_file_bytes:
                                raise AppError('INPUT_TOO_LARGE', '文件大小超过部署限额', 413)
                            if shutil.disk_usage(destination.parent).free - len(chunk) < settings.min_free_bytes:
                                raise AppError('DISK_FULL', '磁盘空间不足，已停止下载', 507)
                            output.write(chunk)
                            digest.update(chunk)
                        if expected is not None and size != expected:
                            raise AppError('DOWNLOAD_LENGTH_MISMATCH', '文件传输长度与声明不一致', 502)
                        output.flush()
                        os.fsync(output.fileno())
                    os.replace(temporary, destination)
                    temporary = None
                    return {'size_bytes': size, 'checksum': digest.hexdigest()}
    except httpx.TimeoutException:
        raise AppError('DOWNLOAD_TIMEOUT', '文件下载超时', 504) from None
    except httpx.HTTPError:
        raise AppError('DOWNLOAD_FAILED', '文件下载失败，请核对文件服务和 TLS', 502) from None
    except OSError as error:
        code = 'DISK_FULL' if error.errno == 28 else 'DOWNLOAD_STORAGE_FAILED'
        raise AppError(code, '文件落盘失败，请检查磁盘空间与权限', 507) from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
