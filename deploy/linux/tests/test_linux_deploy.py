import gzip
import hashlib
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_compose_keeps_data_on_opt_data_and_worker_opt_in():
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")

    assert "profiles: [worker]" in compose
    assert "${RAGFLOW_DATA_ROOT:?Run install.sh first}/database" in compose
    assert "${RAGFLOW_DATA_ROOT:?Run install.sh first}/files:/data" in compose
    assert "platform: linux/arm64" in compose
    assert "pull_policy: never" in compose
    assert "127.0.0.1" in compose


def test_linux_defaults_keep_remote_access_closed_and_domains_explicit():
    config = (ROOT / "config.env.example").read_text(encoding="utf-8")

    assert "OPS_ALLOWED_ORIGINS=http://127.0.0.1:15173,http://localhost:15173" in config
    assert "OPS_COOKIE_SECURE=false" in config
    assert "OPS_DOWNLOAD_ALLOWED_HOSTS=__OPS_DOWNLOAD_ALLOWED_HOSTS__" in config
    assert "OPS_DOWNLOAD_ALLOWED_NETWORKS=\n" in config
    assert "OPS_GAUSSDB_VENDOR_DRIVER=jdbc" in config


def test_install_never_starts_worker_and_never_deletes_data():
    install = (ROOT / "install.sh").read_text(encoding="utf-8")
    manage = (ROOT / "manage.sh").read_text(encoding="utf-8")

    assert "compose up -d --no-build postgres" in install
    assert "compose up -d --no-build api" in install
    assert "compose up -d --no-build frontend" in install
    assert "compose --profile worker up -d --no-build worker" not in install
    assert 'gzip -dc "$IMAGES_DIR/application-images.tar.gz" | docker image load' in install
    assert "down -v" not in install
    assert "down -v" not in manage
    assert "start-worker" in manage


def test_upgrade_only_recreates_api_and_frontend_and_leaves_worker_stopped():
    upgrade = (ROOT / "upgrade.sh").read_text(encoding="utf-8")

    assert "compose --profile worker stop worker" in upgrade
    assert "compose up -d --no-build --force-recreate api frontend" in upgrade
    assert "up -d --no-build --force-recreate postgres" not in upgrade
    assert "down -v" not in upgrade
    assert "app.deployment.probe schema" in upgrade
    assert 'grep -Fq \'"ok":true\'' in upgrade
    assert "compose --profile worker up" not in upgrade
    assert "rollback" in upgrade


def test_upgrade_builder_excludes_database_config_and_private_keys():
    builder = (ROOT / "build-upgrade.ps1").read_text(encoding="utf-8")

    assert "application-images.tar.gz" in builder
    assert "upgrade.sh" in builder
    assert "SHA256SUMS" in builder
    assert "RagflowCenterSetup.exe" not in builder
    assert "backups\\database" not in builder
    assert "master.key" not in builder
    assert "Get-FileHash" in builder


def test_frontend_build_stage_uses_the_native_build_platform():
    dockerfile = (ROOT.parents[1] / "deploy/frontend/Dockerfile").read_text(encoding="utf-8")

    assert "FROM --platform=$BUILDPLATFORM node:" in dockerfile


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux Bash and coreutils")
def test_fresh_install_copies_configure_script_before_running_it(tmp_path):
    bundle = tmp_path / "bundle"
    data = tmp_path / "data"
    commands = tmp_path / "bin"
    (bundle / "scripts").mkdir(parents=True)
    (bundle / "images").mkdir()
    commands.mkdir()
    for name in ("install.sh", "compose.yaml", "config.env.example", "scripts/configure.py"):
        shutil.copyfile(ROOT / name, bundle / name)
    (bundle / "gsjdbc4-1.1.jar").touch()
    (bundle / "compose.env").write_text(
        f"RAGFLOW_DATA_ROOT={shlex.quote(str(data))}\n"
        "COMPOSE_PROJECT_NAME=fixture\nRAGFLOW_FRONTEND_PORT=15173\nRAGFLOW_API_PORT=18000\n"
        "RAGFLOW_BACKEND_IMAGE=fixture-backend\nRAGFLOW_FRONTEND_IMAGE=fixture-frontend\n"
        "RAGFLOW_POSTGRES_IMAGE=fixture-postgres\n",
        encoding="utf-8",
    )
    (bundle / "images/image-identities.env").write_text(
        "RAGFLOW_BACKEND_ID=fixture\nRAGFLOW_FRONTEND_ID=fixture\nRAGFLOW_POSTGRES_ID=fixture\n",
        encoding="utf-8",
    )
    (bundle / "images/application-images.tar.gz").write_bytes(gzip.compress(b"fixture"))

    def executable(path, body):
        path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        path.chmod(0o755)

    executable(bundle / "docker-compose", '[ "$1" = version ]')
    executable(commands / "id", "echo 0")
    executable(commands / "uname", "echo aarch64")
    executable(commands / "ss", "exit 0")
    executable(commands / "df", "printf 'Filesystem Blocks Used Available\nfixture 20000000 0 20000000\n'")
    executable(commands / "docker", '''
case "$1 $2" in
  'info --format') echo / ;;
  'info ') ;;
  'image load') cat >/dev/null ;;
  'image inspect') echo 'fixture|linux/arm64' ;;
  'run --rm') echo 'configure reached'; exit 42 ;;
  *) exit 99 ;;
esac
''')
    checksums = [
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.relative_to(bundle)}\n"
        for path in bundle.rglob("*") if path.is_file()
    ]
    (bundle / "SHA256SUMS").write_text("".join(checksums), encoding="utf-8")

    result = subprocess.run(
        ["bash", str(bundle / "install.sh")],
        env={**os.environ, "PATH": f"{commands}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=15,
    )
    # Stop at the first configuration container so the filesystem copy uses real install(1).
    assert result.returncode == 42, result.stdout + result.stderr
    assert "configure reached" in result.stdout
    assert (data / "config/scripts/configure.py").read_bytes() == (ROOT / "scripts/configure.py").read_bytes()
