# RAGFlow 知识库运营中心

面向私有化 RAGFlow 部署的文件入库、元数据维护、解析调度与运营通知平台。

![RAGFlow](https://img.shields.io/badge/RAGFlow-v0.24.0-2563EB)
![Vue](https://img.shields.io/badge/Vue-3-42b883)
![FastAPI](https://img.shields.io/badge/FastAPI-Python-009688)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-17-4169E1)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED)

RAGFlow Center 面向需要批量运营知识库的用户，把分散在数据库查询、文件下载、RAGFlow 文档管理和群通知中的操作整合到一个本地 Web 应用。它连接已有 RAGFlow 实例，不替代 RAGFlow 的解析引擎或知识库界面。

当前产品版本：`v2026.11.24-wecom-proxy.1`。默认仅监听本机地址，适合内网、单机和受控运维环境。

## 核心能力

| 能力 | 说明 |
| --- | --- |
| 多实例连接 | 集中管理 RAGFlow、MySQL、PostgreSQL、GaussDB / openGauss 和模型服务连接 |
| SQL 增量入库 | 参数化 SQL 扫描、增量水位、文件下载、批次管理和失败项恢复 |
| 上传与首次映射 | 本地目录或 SQL 来源文件上传，并按回执建立知识库文档关联 |
| 元数据维护 | SQL / CSV 映射、空元数据首次写入、安全合并和显式覆盖确认 |
| 按需解析 | 跨知识库选择候选、有界分页查询、状态跟踪和逐文档自动重试 |
| 工作流自动化 | 定时调度、阶段自动重试、暂停 / 继续 / 停止及运行记录软删除 |
| 下载管理 | 按批次浏览、选择、打包下载或删除容器内本地副本 |
| 错误分析 | 选择解析失败文档，通过已配置的模型服务生成原因和处理建议 |
| 企业微信通知 | 渠道、通知任务、模板、投递记录和人工重发；支持内网 HTTP/HTTPS 代理 Webhook |

## 系统架构

```mermaid
flowchart LR
    U[运营人员浏览器] --> F[Nginx 前端]
    F --> A[FastAPI API]
    A --> P[(PostgreSQL 17)]
    A --> W[Python Worker]
    W --> P
    W --> R[RAGFlow v0.24.0]
    W --> D[(MySQL / PostgreSQL / GaussDB)]
    W --> N[企业微信 Webhook]
    W --> L[(下载与导入文件)]
```

| 服务 | 职责 | 默认入口 |
| --- | --- | --- |
| `frontend` | Vue 静态页面与 `/ops/api/` 同源反向代理 | `http://localhost:15173` |
| `api` | 认证、配置、查询、任务控制及业务 API | `http://localhost:18000/health` |
| `worker` | 下载、上传、映射、元数据、解析和通知后台执行 | 不暴露主机端口 |
| `postgres` | 应用配置、工作流、运行与审计数据 | 容器网络内部访问 |

技术栈：Vue 3、Element Plus、Vite、FastAPI、SQLAlchemy、PostgreSQL 17、Nginx、Docker Compose。GaussDB / openGauss 通过用户提供的厂商 JDBC 驱动接入。

## 快速启动

### 源码 Compose

前置条件：Docker Engine / Desktop、Compose v2，以及用于首次生成配置的 Python 3.11+ 和 `cryptography`。

```bash
git clone https://github.com/zhangyugegpl/ragflow-center.git
cd ragflow-center/backend
python scripts/configure.py
docker compose up --build -d
```

`configure.py` 只执行一次：生成 `.env` 和 `secrets/master.key`，不会重置已有凭据。初始账号和密码保存在 `backend/.env`，请修改下载主机允许列表等部署配置后再启动业务任务。

启动后检查：

```bash
docker compose ps
curl http://localhost:18000/health
```

打开 `http://localhost:15173`，先配置并测试 RAGFlow 和源数据库连接，再创建工作流。常规运行不需要持续打开前端开发服务器，但 Docker 必须保持运行。

### 离线部署与升级

- **Linux ARM64**：适用于 Kylin V10 `aarch64` 的独立 Compose 部署，支持无外网镜像导入；安装和增量升级使用不同材料。
- **Windows x64**：使用完整离线包内的受管安装器，不用旧 EXE 混配新载荷。
- 增量升级只替换应用镜像时，PostgreSQL、业务文件、配置和主密钥必须原位保留。
- 首次安装或升级后先检查页面、连接和队列，再显式启用 Worker。

详细步骤以对应平台文档和发布包说明为准，不把源码 Compose 命令直接套用到 ARM64 离线包。

## 数据保护与安全

- 连接凭据使用主密钥加密保存，接口和日志不回显完整密钥；主密钥需要独立备份。
- 下载目标受主机和网络允许列表约束；上传、映射和元数据写入保留幂等与防重复操作保护。
- 解析失败自动重试先读回远端状态，已成功、进行中或已排队文档不会盲目重复提交。
- 普通程序升级不自动打包数据库或业务文件；数据灾备是独立、显式的运维操作。
- 默认使用 HTTP 并绑定 `127.0.0.1`。需要跨机器访问时，应配置受控反向代理、HTTPS、允许来源和防火墙。
- 不提交 `.env`、`master.key`、证书、厂商 JAR、数据库备份或业务文件。禁止使用 `docker compose down -v` 清理运行环境。

## 项目结构

```text
ragflow-center/
├── backend/             FastAPI、Worker、数据模型与 Compose
├── src/                 Vue 页面、组件与前端领域逻辑
├── tests/               前端与交互测试
├── deploy/              前端镜像与 Linux ARM64 部署材料
└── docs/                产品、配置、迁移、接口和发布说明
```

## 验证与发布边界

当前公开源码快照对应 `v2026.11.24-wecom-proxy.1`。Linux ARM64 镜像、升级包和验证范围见对应发布说明；公开仓库不包含内部验收记录。隔离测试通过不等于目标服务器或真实外部服务已经验收，发布前仍需核对构建来源、版本号、数据库结构和升级兼容性。

本仓库未声明开源许可证。未经授权，不应仅因源码可见就推定具备复制、修改或再分发授权。

## 文档入口

- [产品使用手册](docs/产品使用手册.md)
- [启动与配置说明](docs/启动与配置说明.md)
- [应用迁移与迭代手册](docs/应用迁移与迭代手册.md)
- [接口文档](docs/接口文档.md)
- [技术实现方案](docs/技术实现方案.md)
- [Linux ARM64 增量升级说明](docs/Linux-ARM64-WeCom代理升级-2026-11-24.md)

发布说明中的版本和现场状态按各自日期理解；实际部署仍需以目标环境验收为准。
