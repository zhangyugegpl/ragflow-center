import hashlib
import logging
import re
from urllib.parse import parse_qsl, urlsplit

import httpx

from app.core import AppError, decrypt_secrets
from .common import tls_context


class _WebhookLogFilter(logging.Filter):
    def filter(self, record):
        # HTTPX logs the request URL at INFO, including a robot's credential.
        message = record.getMessage()
        if 'qyapi.weixin.qq.com' in message:
            record.msg = re.sub(r'(https://qyapi\.weixin\.qq\.com/cgi-bin/webhook/send\?)[^\s\"\']+', r'\1key=[REDACTED]', message)
            record.args = ()
        return True


logging.getLogger('httpx').addFilter(_WebhookLogFilter())


def webhook_identity(value):
    try:
        parsed = urlsplit(value)
        pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
        valid = (isinstance(value, str) and not any(char.isspace() or ord(char) < 32 for char in value)
                 and parsed.scheme == 'https' and parsed.netloc == 'qyapi.weixin.qq.com'
                 and parsed.path == '/cgi-bin/webhook/send' and not parsed.fragment
                 and len(pairs) == 1 and pairs[0][0] == 'key'
                 and bool(re.fullmatch(r'[A-Za-z0-9_-]{1,512}', pairs[0][1])))
    except (ValueError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise AppError('INVALID_WEBHOOK', '企业微信 Webhook 必须为官方 HTTPS 地址并且仅含一个有效 key', 422)
    return hashlib.sha256(pairs[0][1].encode()).hexdigest()


def _result(status, retryable=False, error=None, provider_code=None):
    return {'status': status, 'retryable': retryable, 'error': error, 'provider_code': provider_code}


def _wecom(channel, settings, content):
    try:
        webhook = decrypt_secrets(channel.secrets_encrypted, settings).get('webhook_url')
        webhook_identity(webhook)
        timeout = channel.config.get('timeout_seconds', 10)
        if type(timeout) is not int or not 1 <= timeout <= 120:
            return _result('FAILED', error='通知渠道超时配置无效')
        if not isinstance(content, str) or not content or len(content.encode('utf-8')) > 4096:
            return _result('FAILED', error='通知正文须为不超过4096 UTF-8字节的非空文本')
        with httpx.Client(trust_env=False, follow_redirects=False,
                          verify=tls_context(channel.config, settings), timeout=timeout) as client:
            response = client.post(webhook, json={'msgtype': 'markdown', 'markdown': {'content': content}})
    except httpx.TimeoutException:
        return _result('UNKNOWN', True, '企业微信响应超时，消息可能已送达，重试可能重复')
    except httpx.HTTPError:
        return _result('FAILED', True, '企业微信网络连接失败，请检查网络和证书配置')
    except AppError:
        return _result('FAILED', error='企业微信渠道凭据或证书配置无效')
    if response.status_code != 200:
        return _result('FAILED', response.status_code == 429 or response.status_code >= 500,
                       f'企业微信返回 HTTP {response.status_code}', str(response.status_code))
    try:
        payload = response.json() if len(response.content) <= 65536 else None
        code = payload.get('errcode') if isinstance(payload, dict) else None
        if type(code) is not int:
            raise ValueError()
    except (ValueError, TypeError):
        return _result('UNKNOWN', True, '企业微信响应格式无法确认，消息可能已送达，重试可能重复')
    if code == 0:
        return _result('SUCCEEDED', provider_code='0')
    return _result('FAILED', code in {-1, 45009, 45011},
                   f'企业微信拒绝通知（错误码 {code}），请检查渠道配置或限流', str(code))


_ADAPTERS = {'wecom': _wecom}


def send_notification(channel, settings, content):
    adapter = _ADAPTERS.get(channel.type)
    if adapter is None:
        return _result('FAILED', error='不支持的通知渠道类型')
    return adapter(channel, settings, content)
