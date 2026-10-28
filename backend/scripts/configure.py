"""Create local deployment configuration once; never reset existing credentials."""
import secrets
from pathlib import Path

from cryptography.fernet import Fernet


def configure(root):
    root = Path(root).resolve()
    env_path = root / '.env'
    if env_path.exists():
        raise FileExistsError('.env 已存在，已初始化，无需重复运行；修改配置见 docs/启动与配置说明.md，不自动覆盖凭据')
    key_path = root / 'secrets' / 'master.key'
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.parent.chmod(0o700)
    if key_path.exists():
        Fernet(key_path.read_bytes().strip())
    else:
        with key_path.open('xb') as stream:
            stream.write(Fernet.generate_key())
    # Compose mounts the file for UID 10001; its private parent protects host access.
    key_path.chmod(0o444)
    config = (root / '.env.example').read_text(encoding='utf-8')
    lines = []
    for line in config.splitlines():
        if line.startswith('OPS_DB_PASSWORD='):
            line = 'OPS_DB_PASSWORD=' + secrets.token_hex(24)
        elif line.startswith('OPS_OPERATOR_PASSWORD='):
            line = 'OPS_OPERATOR_PASSWORD=' + secrets.token_urlsafe(24)
        lines.append(line)
    with env_path.open('x', encoding='utf-8') as stream:
        stream.write('\n'.join(lines) + '\n')
    env_path.chmod(0o600)
    (root / 'certificates').mkdir(exist_ok=True)
    print('配置已保存到 backend/.env，账号密码请从该文件读取。请独立备份 secrets/master.key。')


if __name__ == '__main__':
    configure(Path(__file__).resolve().parents[1])
