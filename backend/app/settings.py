import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit


def _csv(name, default=''):
    return tuple(part.strip() for part in os.getenv(name, default).split(',') if part.strip())


def _sql_length_env():
    try:
        raw = os.getenv('OPS_MAX_SQL_LENGTH', '100000').strip()
        if not raw.isascii() or not raw.isdecimal():
            raise ValueError()
        value = int(raw)
    except ValueError:
        raise ValueError('OPS_MAX_SQL_LENGTH 必须为正整数') from None
    if value <= 0:
        raise ValueError('OPS_MAX_SQL_LENGTH 必须为正整数')
    return value


@dataclass
class Settings:
    database_url: str = field(default_factory=lambda: os.getenv('OPS_DATABASE_URL', 'postgresql+psycopg://ops:ops@localhost:5432/ops'))
    data_dir: Path = field(default_factory=lambda: Path(os.getenv('OPS_DATA_DIR', './data')))
    ca_dir: Path = field(default_factory=lambda: Path(os.getenv('OPS_CA_DIR', './certificates')))
    download_ca_bundle_name: str | None = field(default_factory=lambda: os.getenv('OPS_DOWNLOAD_CA_BUNDLE_NAME') or None)
    master_key: str = field(default_factory=lambda: os.getenv('OPS_MASTER_KEY', ''))
    master_key_file: str = field(default_factory=lambda: os.getenv('OPS_MASTER_KEY_FILE', ''))
    operator_username: str = field(default_factory=lambda: os.getenv('OPS_OPERATOR_USERNAME', 'admin'))
    operator_password: str = field(default_factory=lambda: os.getenv('OPS_OPERATOR_PASSWORD', ''))
    allowed_origins: tuple = field(default_factory=lambda: _csv('OPS_ALLOWED_ORIGINS', 'http://localhost:18000,http://127.0.0.1:18000,http://localhost:8000,http://127.0.0.1:8000,http://localhost:5173,http://127.0.0.1:5173,http://localhost:15173,http://127.0.0.1:15173'))
    cookie_secure: bool = field(default_factory=lambda: os.getenv('OPS_COOKIE_SECURE', 'false').lower() == 'true')
    session_hours: int = 12
    max_file_bytes: int = field(default_factory=lambda: int(os.getenv('OPS_MAX_FILE_BYTES', str(512 * 1024 * 1024))))
    max_request_bytes: int = field(default_factory=lambda: int(os.getenv('OPS_MAX_REQUEST_BYTES', str(513 * 1024 * 1024))))
    max_manifest_entries: int = field(default_factory=lambda: int(os.getenv('OPS_MAX_MANIFEST_ENTRIES', '100000')))
    max_parallel_receives: int = 2
    max_csv_bytes: int = 20 * 1024 * 1024
    min_free_bytes: int = field(default_factory=lambda: int(os.getenv('OPS_MIN_FREE_BYTES', str(1024 * 1024 * 1024))))
    allowed_download_hosts: tuple = field(default_factory=lambda: _csv('OPS_DOWNLOAD_ALLOWED_HOSTS'))
    allowed_download_networks: tuple = field(default_factory=lambda: _csv('OPS_DOWNLOAD_ALLOWED_NETWORKS'))
    download_total_timeout: int = field(default_factory=lambda: int(os.getenv('OPS_DOWNLOAD_TOTAL_TIMEOUT', '3600')))
    sql_timeout_seconds: int = field(default_factory=lambda: int(os.getenv('OPS_SQL_TIMEOUT_SECONDS', '60')))
    max_sql_length: int = field(default_factory=_sql_length_env)
    gaussdb_sslmode: str = field(default_factory=lambda: os.getenv('OPS_GAUSSDB_SSLMODE', 'verify-full'))
    worker_tick_seconds: int = 3
    worker_concurrency: int = field(default_factory=lambda: int(os.getenv('OPS_WORKER_CONCURRENCY', '3')))
    file_concurrency: int = field(default_factory=lambda: int(os.getenv('OPS_FILE_CONCURRENCY', '4')))

    def validate(self):
        from cryptography.fernet import Fernet
        if type(self.max_sql_length) is not int or self.max_sql_length <= 0:
            raise ValueError('OPS_MAX_SQL_LENGTH 必须为正整数')
        if not 1 <= self.worker_concurrency <= 4:
            raise ValueError('OPS_WORKER_CONCURRENCY 必须在 1 到 4 之间')
        if not 1 <= self.file_concurrency <= 8:
            raise ValueError('OPS_FILE_CONCURRENCY 必须在 1 到 8 之间')
        if self.gaussdb_sslmode not in {'verify-full', 'disable'}:
            raise ValueError('OPS_GAUSSDB_SSLMODE 只能为 verify-full 或 disable')
        if len(self.operator_password) < 12:
            raise ValueError('OPS_OPERATOR_PASSWORD 至少 12 位，部署时设置；已有账号不会被自动重置')
        Fernet(self.encryption_key())
        if not self.cookie_secure:
            for origin in self.allowed_origins:
                if urlsplit(origin).hostname not in {'localhost', '127.0.0.1', '::1'}:
                    raise ValueError('非本机访问必须使用 HTTPS 和 OPS_COOKIE_SECURE=true')
        for origin in self.allowed_origins:
            url = urlsplit(origin)
            if url.scheme not in {'http', 'https'} or not url.hostname or url.path not in {'', '/'}:
                raise ValueError('OPS_ALLOWED_ORIGINS 必须是完整的来源地址')
            if url.hostname not in {'localhost', '127.0.0.1', '::1'} and url.scheme != 'https':
                raise ValueError('非本机来源必须使用 HTTPS')
        if min(self.max_file_bytes, self.max_request_bytes, self.max_manifest_entries, self.sql_timeout_seconds) <= 0:
            raise ValueError('部署限额必须为正整数')
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def encryption_key(self):
        return Path(self.master_key_file).read_bytes().strip() if self.master_key_file else self.master_key.encode()


@lru_cache
def get_settings():
    return Settings()


sql_length_override = ContextVar('sql_length_override', default=None)


def get_sql_max_length():
    maximum = sql_length_override.get()
    return maximum if maximum is not None else get_settings().max_sql_length


@contextmanager
def sql_length_scope(settings=None):
    token = sql_length_override.set(settings.max_sql_length) if settings is not None else None
    try:
        yield
    finally:
        if token is not None:
            sql_length_override.reset(token)
