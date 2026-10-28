import importlib.util
import os
from pathlib import Path

import pytest
from cryptography.fernet import Fernet


def load_module():
    script = Path(__file__).parents[1] / 'scripts' / 'configure.py'
    spec = importlib.util.spec_from_file_location('configure', script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_configure_creates_credentials_and_refuses_to_overwrite(tmp_path):
    module = load_module()
    (tmp_path / '.env.example').write_text('OPS_DB_PASSWORD=placeholder\nOPS_OPERATOR_PASSWORD=placeholder\n', encoding='utf-8')
    module.configure(tmp_path)
    env = (tmp_path / '.env').read_text()
    key = (tmp_path / 'secrets' / 'master.key').read_bytes()
    assert 'placeholder' not in env
    Fernet(key)
    if os.name == 'posix':
        assert (tmp_path / 'secrets').stat().st_mode & 0o777 == 0o700
        assert (tmp_path / 'secrets' / 'master.key').stat().st_mode & 0o777 == 0o444
    with pytest.raises(FileExistsError):
        module.configure(tmp_path)
    assert (tmp_path / '.env').read_text() == env
    assert (tmp_path / 'secrets' / 'master.key').read_bytes() == key
