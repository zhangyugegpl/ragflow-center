#!/usr/bin/env bash
set -Eeuo pipefail

BASE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_BIN="$BASE_DIR/docker-compose"
COMPOSE_FILE="$BASE_DIR/compose.yaml"
COMPOSE_ENV="$BASE_DIR/compose.env"

die() {
  printf '错误：%s\n' "$*" >&2
  exit 1
}

[ -f "$COMPOSE_BIN" ] || die "缺少 docker-compose"
[ -f "$COMPOSE_FILE" ] || die "缺少 compose.yaml"
[ -f "$COMPOSE_ENV" ] || die "尚未安装；请先运行 bash ./install.sh"
chmod 0755 "$COMPOSE_BIN"
# shellcheck disable=SC1090
source "$COMPOSE_ENV"

config_dir="$RAGFLOW_DATA_ROOT/config"
[ -f "$config_dir/.env" ] || die "缺少 $config_dir/.env"
OPS_DB_PASSWORD="$(sed -n 's/^OPS_DB_PASSWORD=//p' "$config_dir/.env" | head -n 1)"
[ -n "$OPS_DB_PASSWORD" ] || die "配置文件缺少 OPS_DB_PASSWORD"
export OPS_DB_PASSWORD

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
      status="$(docker inspect "$container_id" --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}')"
      [ "$status" = "healthy" ] || [ "$status" = "running" ] && return 0
    fi
    sleep 2
  done
  compose logs --tail 100 "$service" >&2 || true
  die "$service 未在 ${timeout_seconds} 秒内健康"
}

case "${1:-help}" in
  status)
    compose --profile worker ps
    ;;
  start)
    compose up -d --no-build postgres api frontend
    wait_healthy postgres 180
    wait_healthy api 180
    wait_healthy frontend 90
    printf '前端和 API 已启动；Worker 保持停止。\n'
    ;;
  stop)
    compose --profile worker stop worker 2>/dev/null || true
    compose stop api frontend postgres
    printf '容器已停止，数据目录和镜像均保留。\n'
    ;;
  start-worker)
    wait_healthy postgres 10
    wait_healthy api 10
    compose --profile worker up -d --no-build worker
    printf 'Worker 已启动。\n'
    ;;
  stop-worker)
    compose --profile worker stop worker 2>/dev/null || true
    printf 'Worker 已停止；其他服务不受影响。\n'
    ;;
  apply-config)
    worker_container_id="$(compose --profile worker ps -q worker || true)"
    worker_was_running=false
    if [ -n "$worker_container_id" ]; then
      worker_state="$(docker inspect "$worker_container_id" --format '{{.State.Status}}')"
      [ "$worker_state" = "running" ] && worker_was_running=true
    fi
    if [ "$worker_was_running" = true ]; then
      compose --profile worker stop worker
    fi
    compose up -d --force-recreate --no-build postgres api frontend
    wait_healthy postgres 180
    wait_healthy api 180
    wait_healthy frontend 90
    if [ "$worker_was_running" = true ]; then
      compose --profile worker up -d --force-recreate --no-build worker
    fi
    printf '配置已重新载入；此前未运行的 Worker 仍保持停止。\n'
    ;;
  logs)
    compose --profile worker logs --tail 200
    ;;
  health)
    compose ps
    compose exec -T api python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=5).read().decode())"
    ;;
  *)
    cat <<'EOF'
用法：bash ./manage.sh <命令>

  status        查看全部服务状态（包含 Worker）
  start         安全启动数据库、API 和前端，不启动 Worker
  stop          停止全部容器，保留镜像和数据
  start-worker  显式启动后台 Worker
  stop-worker   只停止 Worker
  apply-config  重新载入 config/.env 并安全重建服务
  logs          查看最近 200 行日志
  health        查看状态并请求 API 健康检查
EOF
    exit 1
    ;;
esac
