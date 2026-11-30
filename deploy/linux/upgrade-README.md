# Ragflow Center Linux ARM64 增量升级包

本包只更新 backend 和 frontend 程序镜像，不包含 PostgreSQL 镜像、数据库、下载文件、部署配置或主密钥。

## 升级前

- 在服务器本机 VNC 终端使用 root 操作。
- 确认原 Linux 安装目录包含 `compose.env`、`compose.yaml` 和 `docker-compose`。
- 当前业务数据仍在 `/opt/data/ragflow-center`。

## 执行

把本目录复制到服务器，在解压后的包目录执行：

```bash
sudo bash ./upgrade.sh "/原Linux安装包目录"
```

如果只有一个 `ragflow-center-linux` Compose 项目，也可以省略原目录参数：

```bash
sudo bash ./upgrade.sh
```

升级器会停止 Worker、导入并核对 ARM64 镜像、原子修改 `compose.env`，只重建 API 和前端，并检查健康状态及数据库结构。PostgreSQL 容器不会重建。

升级成功后 Worker 保持停止。请先在页面验证企业微信代理 Webhook 发送测试及现有业务，再执行：

```bash
cd "/原Linux安装包目录"
sudo bash ./manage.sh start-worker
```

失败时升级器会恢复原 `compose.env` 并尝试重建旧 API 和前端；Worker 保持停止。回退配置保存在本升级包的 `rollback-*` 目录。

不要执行 `docker compose down -v`，也不要删除 `config`、`database` 或 `files`。
