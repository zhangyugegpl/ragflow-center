# Ragflow Center Linux ARM64 离线部署包

本包面向 Kylin Linux Advanced Server V10、`aarch64`、Docker Engine 24.0.7，不迁移 Windows 实例的数据。安装使用独立 Compose 项目 `ragflow-center-linux`，不会停止或删除服务器上已有的 MySQL、Kibana 等容器。

## 安装前检查

- 使用 root 账号在服务器本机 VNC 桌面操作。
- Docker Engine 正在运行；无需安装 Compose 插件，本包自带 Linux ARM64 独立二进制。
- `15173`、`18000` 未占用。
- `/opt/data` 至少保留 10 GiB，Docker 数据目录至少保留 5 GiB。
- 发布包内应包含厂商 `gsjdbc4-1.1.jar`。没有该文件时安装会停止。

## 安装

把整个发布包复制到 VNC 桌面能够访问的目录，解压后在包目录执行：

```bash
sudo bash ./install.sh
```

安装器会依次完成：

1. 校验发布文件 SHA256、系统架构和 Docker。
2. 检查端口与磁盘空间。
3. 导入并核对 backend、frontend、PostgreSQL 三个 `linux/arm64` 镜像。
4. 在 `/opt/data/ragflow-center/config` 生成新密码和主密钥。
5. 启动 PostgreSQL、API 和前端。
6. 保持 Worker 停止，等待业务配置验收。

页面地址：

```text
http://127.0.0.1:15173
```

登录账号和初始密码在：

```text
/opt/data/ragflow-center/config/.env
```

不要把 `.env`、`secrets/master.key`、数据库或业务文件发到聊天、Git 或公开网盘。

## 首次业务验收

1. 在 VNC 浏览器打开页面并登录。
2. 配置 RAGFlow 连接，执行连接测试。
3. 配置并测试 GaussDB；页面所选连接级 TLS/SSL 模式优先。
4. 先用少量记录验证 SQL、文件下载、上传、映射、元数据和解析。
5. 配置并测试通知。
6. 全部通过后启动 Worker：

```bash
sudo bash ./manage.sh start-worker
```

发布包会在构建时写入本次批准的精确文件服务主机，源码模板只保留占位符。如果下载报 `UNSAFE_URL`，说明域名解析到内网地址，需要在 `config/.env` 的 `OPS_DOWNLOAD_ALLOWED_NETWORKS` 只增加实际所需的最小网段（优先单 IP `/32`），然后执行：

```bash
sudo bash ./manage.sh apply-config
```

## 日常管理

```bash
sudo bash ./manage.sh status
sudo bash ./manage.sh start
sudo bash ./manage.sh stop
sudo bash ./manage.sh start-worker
sudo bash ./manage.sh stop-worker
sudo bash ./manage.sh logs
sudo bash ./manage.sh health
sudo bash ./manage.sh apply-config
```

`start` 只启动数据库、API 和前端；Worker 必须用 `start-worker` 显式启动。`stop` 只停止容器，不删除镜像、数据库或业务文件。

## 数据位置与保护

```text
/opt/data/ragflow-center/database       PostgreSQL 数据
/opt/data/ragflow-center/files          下载、导入和解析关联文件
/opt/data/ragflow-center/config/.env    部署配置
/opt/data/ragflow-center/config/secrets/master.key
/opt/data/ragflow-center/config/certificates
/opt/data/ragflow-center/config/drivers
```

数据库和业务文件使用 `/opt/data` 上的目录绑定挂载，不放在容量较小的 `/var/lib/docker`。升级程序时应保留实际 `.env`、主密钥、证书、驱动、`database` 和 `files`。

任何日常停止或升级都不要执行 `docker compose down -v`，更不能删除上述四个数据目录。

## 访问范围

默认仅绑定服务器本机：

```text
127.0.0.1:15173  页面
127.0.0.1:18000  API 诊断
```

这适合在本机 VNC 桌面浏览器中访问。若以后需要其他电脑通过局域网访问，应另行配置 HTTPS、反向代理、`OPS_ALLOWED_ORIGINS` 和 `OPS_COOKIE_SECURE=true`；不要直接把当前 HTTP 端口开放到局域网或公网。
