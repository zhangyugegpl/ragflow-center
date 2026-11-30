#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

BASE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_BIN="$BASE_DIR/docker-compose"
COMPOSE_FILE="$BASE_DIR/compose.yaml"
COMPOSE_ENV="$BASE_DIR/compose.env"
IMAGES_DIR="$BASE_DIR/images"

die() {
  printf '错误：%s\n' "$*" >&2
  exit 1
}

on_error() {
  local status=$?
  printf '\n安装未完成，未删除任何容器或数据。\n' >&2
  printf '请保留终端输出；修复后可用 bash ./install.sh 继续。\n' >&2
  exit "$status"
}
trap on_error ERR

[ "$(id -u)" -eq 0 ] || die "请使用 root 在 VNC 终端运行：sudo bash ./install.sh"
case "$(uname -m)" in
  aarch64|arm64) ;;
  *) die "本离线包仅支持 ARM64/aarch64；当前为 $(uname -m)" ;;
esac

for command_name in docker tar gzip sha256sum awk sed install df; do
  command -v "$command_name" >/dev/null 2>&1 || die "缺少命令：$command_name"
done
[ -f "$COMPOSE_BIN" ] || die "缺少离线 docker-compose"
[ -f "$COMPOSE_FILE" ] || die "缺少 compose.yaml"
[ -f "$IMAGES_DIR/application-images.tar.gz" ] || die "缺少 ARM64 镜像归档"
[ -f "$IMAGES_DIR/image-identities.env" ] || die "缺少镜像身份清单"

printf '1/7 校验离线包完整性...\n'
(
  cd "$BASE_DIR"
  sha256sum --quiet -c SHA256SUMS
)

chmod 0755 "$COMPOSE_BIN"
"$COMPOSE_BIN" version

if [ ! -f "$COMPOSE_ENV" ]; then
  install -m 0644 "$BASE_DIR/compose.env.example" "$COMPOSE_ENV"
fi
# The package builder writes only the known image and storage variables here.
# shellcheck disable=SC1090
source "$COMPOSE_ENV"

: "${COMPOSE_PROJECT_NAME:?compose.env 缺少 COMPOSE_PROJECT_NAME}"
: "${RAGFLOW_DATA_ROOT:?compose.env 缺少 RAGFLOW_DATA_ROOT}"
: "${RAGFLOW_BACKEND_IMAGE:?compose.env 缺少 RAGFLOW_BACKEND_IMAGE}"
: "${RAGFLOW_FRONTEND_IMAGE:?compose.env 缺少 RAGFLOW_FRONTEND_IMAGE}"
: "${RAGFLOW_POSTGRES_IMAGE:?compose.env 缺少 RAGFLOW_POSTGRES_IMAGE}"
: "${RAGFLOW_FRONTEND_PORT:?compose.env 缺少 RAGFLOW_FRONTEND_PORT}"
: "${RAGFLOW_API_PORT:?compose.env 缺少 RAGFLOW_API_PORT}"

config_dir="$RAGFLOW_DATA_ROOT/config"
files_dir="$RAGFLOW_DATA_ROOT/files"
database_dir="$RAGFLOW_DATA_ROOT/database"

command -v docker >/dev/null 2>&1 || die "Docker 不可用"
docker info >/dev/null 2>&1 || die "Docker Engine 未运行或当前账号无权访问"

port_in_use() {
  local port=$1
  if command -v ss >/dev/null 2>&1; then
    ss -H -ltn "sport = :$port" 2>/dev/null | awk 'NF {found=1} END {exit found ? 0 : 1}'
  else
    netstat -ltn 2>/dev/null | awk -v p=":$port" '$4 ~ p"$" {found=1} END {exit found ? 0 : 1}'
  fi
}

printf '2/7 检查端口和磁盘空间...\n'
port_in_use "$RAGFLOW_FRONTEND_PORT" && die "端口 $RAGFLOW_FRONTEND_PORT 已被占用，请先停止冲突服务或修改 compose.env"
port_in_use "$RAGFLOW_API_PORT" && die "端口 $RAGFLOW_API_PORT 已被占用，请先停止冲突服务或修改 compose.env"

mkdir -p "$RAGFLOW_DATA_ROOT" "$config_dir" "$files_dir" "$database_dir" \
  "$config_dir/certificates" "$config_dir/drivers" "$config_dir/secrets" "$config_dir/scripts"

docker_root="$(docker info --format '{{.DockerRootDir}}')"
docker_free_kb="$(df -Pk "$docker_root" | awk 'NR==2 {print $4}')"
data_free_kb="$(df -Pk "$RAGFLOW_DATA_ROOT" | awk 'NR==2 {print $4}')"
(( docker_free_kb >= 5*1024*1024 )) || die "Docker 数据目录可用空间不足 5 GiB：$docker_root"
(( data_free_kb >= 10*1024*1024 )) || die "应用数据目录可用空间不足 10 GiB：$RAGFLOW_DATA_ROOT"

printf '3/7 导入并核对 linux/arm64 镜像...\n'
# shellcheck disable=SC1091
source "$IMAGES_DIR/image-identities.env"
gzip -dc "$IMAGES_DIR/application-images.tar.gz" | docker image load

check_image() {
  local image=$1
  local expected_id=$2
  local config_id=$3
  local actual
  actual="$(docker image inspect "$image" --format '{{.Id}}|{{.Os}}/{{.Architecture}}')"
  if [ "$actual" != "$expected_id|linux/arm64" ] &&
     { [ -z "$config_id" ] || [ "$actual" != "$config_id|linux/arm64" ]; }; then
    die "镜像身份不一致：$image，实际 $actual，期望清单中的 ARM64 镜像"
  fi
}

check_image "$RAGFLOW_BACKEND_IMAGE" "$RAGFLOW_BACKEND_ID" "${RAGFLOW_BACKEND_CONFIG_ID:-}"
check_image "$RAGFLOW_FRONTEND_IMAGE" "$RAGFLOW_FRONTEND_ID" "${RAGFLOW_FRONTEND_CONFIG_ID:-}"
check_image "$RAGFLOW_POSTGRES_IMAGE" "$RAGFLOW_POSTGRES_ID" "${RAGFLOW_POSTGRES_CONFIG_ID:-}"

printf '4/7 准备首次配置和 GaussDB 驱动...\n'
if [ -f "$database_dir/PG_VERSION" ] && [ ! -f "$config_dir/.env" ]; then
  die "发现已有数据库但缺少 config/.env；不得生成新密码覆盖旧库，请先恢复原配置"
fi

install -m 0644 "$BASE_DIR/config.env.example" "$config_dir/.env.example"
install -m 0755 "$BASE_DIR/scripts/configure.py" "$config_dir/scripts/configure.py"

if [ -f "$BASE_DIR/gsjdbc4-1.1.jar" ]; then
  install -m 0644 "$BASE_DIR/gsjdbc4-1.1.jar" "$config_dir/drivers/gsjdbc4-1.1.jar"
fi
[ -f "$config_dir/drivers/gsjdbc4-1.1.jar" ] ||
  die "缺少 config/drivers/gsjdbc4-1.1.jar；请从发布包重新复制厂商驱动后再运行"

if [ ! -f "$config_dir/.env" ]; then
  docker run --rm --platform linux/arm64 --user 0:0 \
    --mount "type=bind,source=$config_dir,target=/setup" \
    --entrypoint python "$RAGFLOW_BACKEND_IMAGE" /setup/scripts/configure.py
fi
[ -f "$config_dir/.env" ] || die "首次配置未生成 config/.env"
[ -f "$config_dir/secrets/master.key" ] || die "首次配置未生成主密钥"

OPS_DB_PASSWORD="$(sed -n 's/^OPS_DB_PASSWORD=//p' "$config_dir/.env" | head -n 1)"
[ -n "$OPS_DB_PASSWORD" ] || die "config/.env 缺少 OPS_DB_PASSWORD"
export OPS_DB_PASSWORD

chown 10001:10001 "$files_dir"
chmod 0700 "$config_dir" "$config_dir/secrets"
chmod 0755 "$config_dir/certificates" "$config_dir/drivers"

compose() {
  "$COMPOSE_BIN" --env-file "$COMPOSE_ENV" -f "$COMPOSE_FILE" "$@"
}

wait_healthy() {
  local service=$1
  local timeout_seconds=$2
  local container_id
  local deadline=$((SECONDS + timeout_seconds))
  while (( SECONDS < deadline )); do
    container_id="$(compose ps -q "$service")"
    if [ -n "$container_id" ]; then
      local status
      status="$(docker inspect "$container_id" --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}')"
      [ "$status" = "healthy" ] || [ "$status" = "running" ] && return 0
    fi
    sleep 2
  done
  compose logs --tail 100 "$service" >&2 || true
  die "$service 未在 ${timeout_seconds} 秒内健康"
}

printf '5/7 校验 Compose 配置并启动 PostgreSQL...\n'
compose config --quiet
compose up -d --no-build postgres
wait_healthy postgres 180

printf '6/7 启动 API 和页面，Worker 暂不启动...\n'
compose up -d --no-build api
wait_healthy api 180
compose up -d --no-build frontend
wait_healthy frontend 90

printf '7/7 检查最终状态...\n'
compose ps

frontend_url="http://127.0.0.1:$RAGFLOW_FRONTEND_PORT"
cat <<EOF

安装完成；本次安装流程没有启动后台 Worker。

页面：$frontend_url
配置：$config_dir/.env
数据：$files_dir
数据库：$database_dir
主密钥：$config_dir/secrets/master.key

下一步：
1. 在 VNC 的浏览器打开 $frontend_url。
2. 从 $config_dir/.env 读取 OPS_OPERATOR_USERNAME 和 OPS_OPERATOR_PASSWORD 登录。
3. 配置并测试 RAGFlow、源数据库、少量文件下载和通知。
4. 全部通过后，在此目录执行：bash ./manage.sh start-worker

不要删除 $config_dir 或 $database_dir，也不要把 HTTP 端口直接暴露到公网。
EOF
