#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

BASE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
IMAGES_DIR="$BASE_DIR/images"
INSTALL_DIR="${1:-}"
CONFIG_CHANGED=false
BACKUP_DIR=""
OLD_BACKEND_IMAGE=""
OLD_FRONTEND_IMAGE=""

die() {
  printf '错误：%s\n' "$*" >&2
  exit 1
}

on_error() {
  local status=$?
  trap - ERR
  printf '\n升级未完成；Worker 保持停止。\n' >&2
  if [ "$CONFIG_CHANGED" = true ]; then
    rollback
  fi
  printf '请保留终端输出并检查服务状态；不要删除 config、database 或 files。\n' >&2
  exit "$status"
}
trap on_error ERR

usage() {
  cat <<'EOF'
用法：bash ./upgrade.sh [原 Linux 安装目录]

原 Linux 安装目录是包含 compose.env、compose.yaml 和 docker-compose 的目录。
省略时尝试从现有 ragflow-center-linux Compose 容器自动发现。
EOF
}

discover_install_dir() {
  local candidates
  local count
  candidates="$(docker ps -aq \
    --filter label=com.docker.compose.project=ragflow-center-linux \
    --format '{{.Label "com.docker.compose.project.working_dir"}}' \
    | sort -u)"
  count="$(printf '%s\n' "$candidates" | sed '/^$/d' | wc -l)"
  if [ "$count" -ne 1 ]; then
    die "无法唯一确定原安装目录；请在命令末尾指定原 Linux 安装目录"
  fi
  printf '%s\n' "$candidates"
}

update_compose_env() {
  local file=$1
  local backend=$2
  local frontend=$3
  local temporary
  temporary="$(mktemp "${file}.XXXXXX")"
  awk -v backend="$backend" -v frontend="$frontend" '
    BEGIN { backend_seen=0; frontend_seen=0 }
    /^RAGFLOW_BACKEND_IMAGE=/ {
      print "RAGFLOW_BACKEND_IMAGE=" backend
      backend_seen=1
      next
    }
    /^RAGFLOW_FRONTEND_IMAGE=/ {
      print "RAGFLOW_FRONTEND_IMAGE=" frontend
      frontend_seen=1
      next
    }
    { print }
    END {
      if (!backend_seen || !frontend_seen) exit 2
    }
  ' "$file" > "$temporary"
  chmod "$(stat -c '%a' "$file")" "$temporary"
  chown "$(stat -c '%u:%g' "$file")" "$temporary"
  mv -f "$temporary" "$file"
}

compose() {
  "$COMPOSE_BIN" --env-file "$COMPOSE_ENV" -f "$COMPOSE_FILE" "$@"
}

wait_healthy() {
  local service=$1
  local timeout_seconds=$2
  local deadline=$((SECONDS + timeout_seconds))
  while (( SECONDS < deadline )); do
    local container_id
    local status
    container_id="$(compose ps -q "$service")"
    if [ -n "$container_id" ]; then
      status="$(docker inspect "$container_id" \
        --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}')"
      if [ "$status" = healthy ] || [ "$status" = running ]; then
        return 0
      fi
    fi
    sleep 2
  done
  compose logs --tail 100 "$service" >&2 || true
  printf '错误：%s 未在 %s 秒内健康\n' "$service" "$timeout_seconds" >&2
  return 1
}

check_image() {
  local image=$1
  local expected_id=$2
  local config_id=$3
  local actual
  actual="$(docker image inspect "$image" --format '{{.Id}}|{{.Os}}/{{.Architecture}}')"
  if [ "$actual" != "$expected_id|linux/arm64" ] &&
     { [ -z "$config_id" ] || [ "$actual" != "$config_id|linux/arm64" ]; }; then
    printf '错误：镜像身份不一致：%s，实际 %s\n' "$image" "$actual" >&2
    return 1
  fi
}

rollback() {
  set +e
  printf '\n开始恢复旧 API 和前端程序；数据库与业务文件保持原位。\n' >&2
  if [ -f "$BACKUP_DIR/compose.env" ]; then
    cp -p "$BACKUP_DIR/compose.env" "$COMPOSE_ENV"
  fi
  OPS_DB_PASSWORD="$(sed -n 's/^OPS_DB_PASSWORD=//p' "$CONFIG_DIR/.env" | head -n 1)"
  export OPS_DB_PASSWORD
  compose up -d --no-build --force-recreate api frontend
  local status=$?
  if [ "$status" -eq 0 ]; then
    wait_healthy api 180
    status=$?
  fi
  if [ "$status" -eq 0 ]; then
    wait_healthy frontend 90
    status=$?
  fi
  if [ "$status" -eq 0 ]; then
    printf '旧版本程序已恢复；Worker 保持停止。\n' >&2
  else
    printf '自动恢复未通过；不要启动 Worker，请保留现场并检查容器日志。\n' >&2
  fi
  printf '原 compose.env 备份：%s\n' "$BACKUP_DIR/compose.env" >&2
  return "$status"
}

[ "$(id -u)" -eq 0 ] || die "请使用 root 在 VNC 终端运行：sudo bash ./upgrade.sh"
case "$(uname -m)" in
  aarch64|arm64) ;;
  *) die "本升级包仅支持 ARM64/aarch64；当前为 $(uname -m)" ;;
esac
for command_name in docker gzip sha256sum grep awk sed stat chown chmod cp date head install mkdir mktemp mv sleep sort wc; do
  command -v "$command_name" >/dev/null 2>&1 || die "缺少命令：$command_name"
done
[ -f "$IMAGES_DIR/application-images.tar.gz" ] || die "缺少 ARM64 升级镜像"
[ -f "$IMAGES_DIR/image-identities.env" ] || die "缺少镜像身份清单"

printf '1/8 校验升级包完整性...\n'
(
  cd "$BASE_DIR"
  sha256sum --quiet -c SHA256SUMS
)

docker info >/dev/null 2>&1 || die "Docker Engine 未运行或当前账号无权访问"
if [ -z "$INSTALL_DIR" ]; then
  INSTALL_DIR="$(discover_install_dir)"
fi
INSTALL_DIR="$(cd -- "$INSTALL_DIR" 2>/dev/null && pwd -P)" ||
  die "原安装目录不存在"
COMPOSE_BIN="$INSTALL_DIR/docker-compose"
COMPOSE_FILE="$INSTALL_DIR/compose.yaml"
COMPOSE_ENV="$INSTALL_DIR/compose.env"
[ -f "$COMPOSE_BIN" ] || die "$INSTALL_DIR 缺少 docker-compose"
[ -f "$COMPOSE_FILE" ] || die "$INSTALL_DIR 缺少 compose.yaml"
[ -f "$COMPOSE_ENV" ] || die "$INSTALL_DIR 缺少 compose.env"

chmod 0755 "$COMPOSE_BIN"
# shellcheck disable=SC1090
source "$COMPOSE_ENV"
: "${RAGFLOW_DATA_ROOT:?compose.env 缺少 RAGFLOW_DATA_ROOT}"
: "${RAGFLOW_BACKEND_IMAGE:?compose.env 缺少 RAGFLOW_BACKEND_IMAGE}"
: "${RAGFLOW_FRONTEND_IMAGE:?compose.env 缺少 RAGFLOW_FRONTEND_IMAGE}"
CONFIG_DIR="$RAGFLOW_DATA_ROOT/config"
[ -f "$CONFIG_DIR/.env" ] || die "缺少 $CONFIG_DIR/.env"
[ -f "$CONFIG_DIR/secrets/master.key" ] || die "缺少原主密钥 $CONFIG_DIR/secrets/master.key"
OPS_DB_PASSWORD="$(sed -n 's/^OPS_DB_PASSWORD=//p' "$CONFIG_DIR/.env" | head -n 1)"
[ -n "$OPS_DB_PASSWORD" ] || die "配置文件缺少 OPS_DB_PASSWORD"
export OPS_DB_PASSWORD
compose config --quiet

printf '2/8 冻结旧程序身份和配置...\n'
OLD_BACKEND_IMAGE="$RAGFLOW_BACKEND_IMAGE"
OLD_FRONTEND_IMAGE="$RAGFLOW_FRONTEND_IMAGE"
BACKUP_DIR="$BASE_DIR/rollback-$(date +%Y%m%d-%H%M%S)"
mkdir "$BACKUP_DIR"
cp -p "$COMPOSE_ENV" "$BACKUP_DIR/compose.env"
if [ -f "$INSTALL_DIR/RELEASE.env" ]; then
  cp -p "$INSTALL_DIR/RELEASE.env" "$BACKUP_DIR/RELEASE.env"
fi
printf '旧 backend=%s\n旧 frontend=%s\n' "$OLD_BACKEND_IMAGE" "$OLD_FRONTEND_IMAGE"

printf '3/8 停止 Worker，等待升级验收后再由用户启动...\n'
compose --profile worker stop worker >/dev/null 2>&1 || true

printf '4/8 导入并核对新 ARM64 镜像...\n'
gzip -dc "$IMAGES_DIR/application-images.tar.gz" | docker image load
# shellcheck disable=SC1091
source "$IMAGES_DIR/image-identities.env"
check_image "$RAGFLOW_BACKEND_IMAGE" "$RAGFLOW_BACKEND_ID" "${RAGFLOW_BACKEND_CONFIG_ID:-}"
check_image "$RAGFLOW_FRONTEND_IMAGE" "$RAGFLOW_FRONTEND_ID" "${RAGFLOW_FRONTEND_CONFIG_ID:-}"

printf '5/8 原子切换程序镜像配置...\n'
update_compose_env "$COMPOSE_ENV" "$RAGFLOW_BACKEND_IMAGE" "$RAGFLOW_FRONTEND_IMAGE"
CONFIG_CHANGED=true

printf '6/8 只重建 API 和前端，不重建 PostgreSQL...\n'
compose up -d --no-build --force-recreate api frontend
wait_healthy api 180
wait_healthy frontend 90

printf '7/8 核对数据库结构和队列...\n'
schema_result="$(compose exec -T api python -m app.deployment.probe schema)"
printf '%s\n' "$schema_result"
printf '%s\n' "$schema_result" | grep -Fq '"schema_version":"288685b-14"'
queues_result="$(compose exec -T api python -m app.deployment.probe queues)"
printf '%s\n' "$queues_result"
printf '%s\n' "$queues_result" | grep -Fq '"ok":true'

printf '8/8 更新安装记录并完成...\n'
if [ -f "$BASE_DIR/RELEASE.env" ]; then
  install -m 0644 "$BASE_DIR/RELEASE.env" "$INSTALL_DIR/RELEASE.env"
fi
CONFIG_CHANGED=false
trap - ERR
cat <<EOF

升级完成；PostgreSQL、数据库、下载文件和业务卷原地保留。
当前 backend：$RAGFLOW_BACKEND_IMAGE
当前 frontend：$RAGFLOW_FRONTEND_IMAGE
回退配置：$BACKUP_DIR/compose.env

Worker 当前保持停止。请在 VNC 页面完成以下检查：
1. 在通知管理填写内网代理 Webhook 并发送测试。
2. 核对已有运行和工作流。
3. 确认没有问题后，在 $INSTALL_DIR 执行：bash ./manage.sh start-worker

不要删除 $CONFIG_DIR、$RAGFLOW_DATA_ROOT/database 或 $RAGFLOW_DATA_ROOT/files。
EOF
