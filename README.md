# RAGFlow 知识库运营中心

用于集中管理 RAGFlow 的文件入库、首次知识库映射、元数据维护、按需解析、错误分析和企业微信群通知。远端接口基线为 RAGFlow v0.24.0。

产品源版本：`04c0f7b`。公开仓库从经过脱敏的产品源码快照起步，不包含原开发历史和内部验收记录。

## 运行方式

Compose 管理四个后台服务：Nginx `frontend`、FastAPI `api`、任务执行 `worker` 和 PostgreSQL `postgres`。页面入口为 [http://localhost:15173](http://localhost:15173)，后端健康检查为 [http://localhost:18000/health](http://localhost:18000/health)。

常规容器部署不需要一直打开 CMD、PowerShell 或前端开发服务器；Docker Desktop 需要保持运行。Node.js/npm 在容器中完成前端构建，仅前端本地开发需要在电脑安装 Node.js。Python、Java 和 PostgreSQL 运行环境由对应容器提供。

全新部署按[启动与配置说明](docs/启动与配置说明.md)生成自己的 `.env` 和主密钥，再构建或导入配套镜像、启动服务。真实账号、连接凭据、证书、数据库和业务文件不包含在公开源码中。

已有部署升级优先参考 Release 内的升级说明，保留原 `.env`、`secrets/master.key`、证书、驱动和数据卷；不要重新初始化或用示例配置覆盖原配置。异机完整备份与恢复见[应用迁移与迭代手册](docs/应用迁移与迭代手册.md)。

## GaussDB / openGauss 驱动

源码仓库不含厂商 JAR。Release 提供附带许可的可选驱动，也可自行取得获授权、与目标数据库匹配的驱动。已有部署优先保留原 `backend/drivers/`，并核对 `.env` 中的 `OPS_GAUSSDB_VENDOR_DRIVER` 和 `OPS_GAUSSDB_JDBC_JAR`。保留既有 TLS 配置，按目标库兼容性和证书要求分别测试连接。

## 文档

- [产品使用手册](docs/产品使用手册.md)
- [启动与配置说明](docs/启动与配置说明.md)
- [应用迁移与迭代手册](docs/应用迁移与迭代手册.md)
- [接口文档](docs/接口文档.md)
- [技术实现方案](docs/技术实现方案.md)
