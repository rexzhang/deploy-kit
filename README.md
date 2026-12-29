# deploy-kit

Python 3.11+ 的跨项目部署原语库，发布包名 `deploy-kit`，导入名 `deploy_kit`。它提供可复用的配置模型、SSH 与命令执行边界、容器与镜像交付、systemd、wheel、PostgreSQL 与 ClickHouse 备份恢复原语，供各项目在自己的仓库中组装部署工具。

deploy-kit 提供共享 CLI 基座，但不提供项目级命令、服务拓扑、数据库迁移策略或回滚流程。消费项目负责项目配置、凭据、服务名称、迁移 SQL、提示与失败处置；deploy-kit 负责通用的验证、引用、执行边界、CLI 基座和可复用流程。

## 安装

从 Git 仓库固定提交安装：

```text
deploy-kit @ git+https://github.com/rexzhang/deploy-kit.git@<commit-sha>
```

运行时依赖为 `asyncssh~=2.24.2`、`click~=8.5.1`、`dataclass-click~=1.0.4` 与 `dataclass-wizard~=1.0.0`。仅 `cli` 模块导入 click / dataclass-click；其余模块不依赖 CLI 库、Django、ClickHouse 驱动或任何消费项目模块。

## 文档地图

本仓库文档按读者区分：

- 本 `README.md` 面向人类读者，保持中文。
- [docs/index.md](docs/index.md)：面向 AI 编码代理的文档路由与阅读协议；除本文件外，仓库文档与公共 API docstring 使用英文。
- [docs/scaffold.md](docs/scaffold.md)：基于 `DeployCli` 的部署工具脚手架，要求使用 `python -m tools.deploy` 作为入口，不在项目根目录保留 `deploy.py`。
- [docs/cli.md](docs/cli.md)：共享 CLI 基座、环境子集声明与 CLI 契约。
- [docs/architecture.md](docs/architecture.md)：模块分层、依赖注入边界、副作用顺序与错误处理。
- [docs/config.md](docs/config.md)：`deploy.toml` 配置模型、继承规则与派生属性。
- [docs/containers.md](docs/containers.md)：容器规格、Docker 命令、镜像交付、Registry 与版本 tag。
- [docs/ssh.md](docs/ssh.md)：SSH 连接、Executor、脱敏执行、路径校验与 env 文件。
- [docs/systemd.md](docs/systemd.md)：systemd 单元安装、服务控制与暂停恢复。
- [docs/wheel.md](docs/wheel.md)：Python wheel 构建、上传与安装。
- [docs/postgres.md](docs/postgres.md)：PostgreSQL 备份、预检与恢复。
- [docs/clickhouse.md](docs/clickhouse.md)：ClickHouse 备份、预检与恢复。
- [docs/frameworks/django.md](docs/frameworks/django.md)：Django 管理命令与数据库工作流接入方式。
- [AGENTS.md](AGENTS.md)：在本仓库维护代码的 AI 代理约束与验证入口。

公共 API 的参数、返回值、验证规则和异常类型以源码 docstring 与类型注解为准；长文档不在安装包中分发，模块 docstring 会给出本仓库对应文档的 URL。包内的 [src/deploy_kit/CONVENTIONS.md](src/deploy_kit/CONVENTIONS.md) 随包分发，可通过 `deploy_kit.read_conventions()` 读取，汇总跨项目强制约定。

## 模块概览

| 模块 | 职责 | 主要文档 |
| --- | --- | --- |
| `errors` | 公共异常层级与错误载荷 | [architecture.md](docs/architecture.md) |
| `cli` | 共享 Click CLI 基座、环境子集选项与统一错误出口 | [cli.md](docs/cli.md) |
| `config` | `deploy.toml` 配置模型、严格加载、共享默认值与模板渲染 | [config.md](docs/config.md) |
| `registry` | Registry v2 客户端、版本 tag 解析与清理 | [containers.md](docs/containers.md) |
| `docker` | 容器规格、Docker 命令、镜像构建/交付、一次性容器与 logs | [containers.md](docs/containers.md) |
| `pipeline` | 构建、交付、替换容器的有序流水线 | [containers.md](docs/containers.md) |
| `ssh` | 同步 SSH/SFTP 连接、批处理与流式传输 | [ssh.md](docs/ssh.md) |
| `execution` | `Executor` 协议、脱敏日志、统一运行器助手 | [ssh.md](docs/ssh.md) |
| `paths` | 路径校验、路径 shell 引用与静态备份目录守卫 | [ssh.md](docs/ssh.md) |
| `envfile` | 远端 env 文件读写与校验 | [ssh.md](docs/ssh.md) |
| `systemd` | 单元验证安装、服务动作与暂停恢复 | [systemd.md](docs/systemd.md) |
| `wheel` | 多包 wheel 选择、规划、构建、上传、安装与版本验证 | [wheel.md](docs/wheel.md) |
| `postgres` | PostgreSQL 备份、清单、预检与恢复 | [postgres.md](docs/postgres.md) |
| `clickhouse` | ClickHouse 备份、归档校验、预检与恢复 | [clickhouse.md](docs/clickhouse.md) |

## 最小接入形状

消费项目的部署工具按 `tools/deploy/` 包组织，通过 `python -m tools.deploy` 调用，不在项目根目录放置 `deploy.py`。配置模型继承 `DeployConfigAbc`，CLI 使用 `deploy_kit.cli.DeployCli`，项目运行时集中绑定 `Executor`，具体骨架、可复制代码和测试模式见 [docs/scaffold.md](docs/scaffold.md)。

核心约定：

- 在首次副作用前完成所有配置、路径、容器规格和命令校验。
- 不复制 deploy-kit 提供的共享常量、默认值或异常定义。
- 不保留跨版本兼容别名、旧配置键映射或迁移层；接口调整时同步更新调用方。
- 版本 tag 使用本地时间加时区偏移的新格式；旧的无时区 tag 不再参与选择或清理，需要重新构建或人工清理。
- 恢复结果未知时抛出 `RestoreOutcomeUnknownError`，不自动重试，保留保护备份并人工检查。
- 不读取或提交私有 `deploy.toml`、`.env` 或凭据；测试只使用临时配置和协议替身。

## 仓库验证

在仓库中建立非可编辑安装的虚拟环境，源码布局与导入边界测试要求已安装包不在源码树内：

```shell
python -m venv .venv
.venv/bin/python -m pip install -r requirements.d/mypy.txt
.venv/bin/python -m pip install .
.venv/bin/python -m pytest -q
.venv/bin/python -m mypy
pre-commit run --all-files
```

完整维护约束、PostgreSQL 集成验证与 CI 说明见 [AGENTS.md](AGENTS.md)。变更记录见 [CHANGELOG.md](CHANGELOG.md)。
