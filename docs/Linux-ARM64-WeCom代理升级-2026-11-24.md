# Linux ARM64 Webhook 代理与增量升级（2026-11-24）

## 发布身份

| 项目 | 值 |
| --- | --- |
| 候选版本 | `2026.11.24-wecom-proxy.1` |
| 基线 | `2026.11.09-linux-arm64.3` |
| 后端镜像 | `ragflow-center-backend:2026.11.24-wecom-proxy.1` |
| 后端镜像 ID | `sha256:1de75311aac53b5196b3b35674993a05f73d369db298c076c46ef02d2811573e` |
| 前端镜像 | `ragflow-center-frontend:2026.11.24-wecom-proxy.1` |
| 前端镜像 ID | `sha256:46abe38449b4fcc9c851902dceb30a72425bc41458db14f2463492769529a3df` |
| schema | `288685b-14` |
| 平台 | `linux/arm64` |

## 生成制品

| 项目 | 值 |
| --- | --- |
| 产品源码提交 | `e10ff8d927ab4686588f7746779f7cd2d5b6f440` |
| 解包目录 | `dist/ragflow-center-upgrade-linux-arm64-2026.11.24-wecom-proxy.1/` |
| 交付归档 | `dist/ragflow-center-upgrade-linux-arm64-2026.11.24-wecom-proxy.1.tar.gz` |
| 归档大小 | `181522462` 字节 |
| 归档 SHA256 | `e57bbb75e27b8f03311546735f066e92703fc55c2a74382ec08fd3b1467b98f0` |

包内仅包含 `README.md`、`RELEASE.env`、`SHA256SUMS`、`upgrade.sh`、`images/application-images.tar.gz` 和 `images/image-identities.env`。不包含 PostgreSQL 镜像、数据库、下载文件、部署配置、主密钥或 Webhook。

## 功能范围

- 企业微信 Webhook 接受任意合法 HTTP/HTTPS 地址，支持内网代理域名、IP、端口和路径。
- Webhook 必须且只能包含一个合法 `key`；拒绝账号密码、URL 片段、额外查询参数和不合法密钥。
- 保存后的 Webhook 继续加密，接口与页面不回显；HTTPX 请求日志对任意主机地址的 `key` 做遮蔽。
- 发送仍关闭环境代理继承和重定向；原有 TLS 验证、CA、超时配置保持有效。
- 前端 ARM64 交叉构建使用宿主平台执行 Node 构建阶段，最终 Nginx 静态产物仍为 `linux/arm64`。
- 新增 Linux ARM64 增量升级器，只替换 backend/frontend 两个应用镜像。

## 数据保护

升级包不包含 PostgreSQL 镜像、数据库、下载文件、`.env`、主密钥、Webhook 或业务数据。升级器要求原安装目录保留 `compose.env`、`compose.yaml`、`docker-compose`、`config/.env` 和 `config/secrets/master.key`。

执行时先停止 Worker、备份 `compose.env` 与 `RELEASE.env`，导入并核验 ARM64 镜像，再原子切换镜像标签。只强制重建 `api` 和 `frontend`；`postgres`、`database`、`files` 与配置内容保持原位。

失败时恢复旧 `compose.env` 并尝试重建旧 API/前端。Worker 不会自动重新启用。禁止使用 `docker compose down -v`。

## 升级步骤

在目标服务器的 VNC 终端以 root 执行：

```bash
tar -xzf ragflow-center-upgrade-linux-arm64-2026.11.24-wecom-proxy.1.tar.gz
cd ragflow-center-upgrade-linux-arm64-2026.11.24-wecom-proxy.1
sha256sum -c SHA256SUMS
bash ./upgrade.sh "/opt/data/ragflow-center/<原安装目录>"
```

升级完成后通过 `http://127.0.0.1:15173` 登录并检查：

1. 原有实例、工作流、运行历史、下载批次和业务文件。
2. GaussDB JDBC、RAGFlow、源数据库和下载域名连接。
3. 内网代理 Webhook 保存、密钥不显示及“发送测试”结果。
4. schema 与队列探针输出正常。

全部通过后再执行：

```bash
cd "/opt/data/ragflow-center/<原安装目录>"
bash ./manage.sh start-worker
```

## 已验证

- 后端完整回归：`1182 passed, 34 skipped`。
- 通知专项：`92 passed`。
- 前端：`268 passed`，生产构建成功。
- Linux 部署测试：`6 passed, 1 skipped`。
- 前端 ARM64 镜像交叉构建成功。
- 隔离升级夹具通过：Worker 先停止；只重建 API/前端；PostgreSQL 未重建；数据配置未改；Worker 未重新启动。
- 构建脚本会核验镜像平台与身份、生成 SHA256 清单，并拒绝覆盖已存在的目标包。
- 最终包内 `SHA256SUMS` 与 Bash 语法检查通过；归档 SHA256 与旁置 `.sha256` 一致。
- 将最终包内镜像重新加载到 Docker 后，两个镜像标签、ID 和 `linux/arm64` 平台均与 `RELEASE.env` 一致。

## 尚未验证

- 目标 Kylin V10 aarch64 服务器上的现场执行。
- VNC 页面登录、真实内网代理 Webhook 发送、现有工作流和外部服务的完整回归。
- Worker 显式重新启用后的真实业务运行。

上述现场验证完成前，本包只能称为候选升级包，不能称为目标机正式验收版本。
