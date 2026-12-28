# deploy-kit

Python 3.11+ 的跨项目部署原语，发布包名 `deploy-kit`，导入名 `deploy_kit`。

## 安装

从 Git 仓库固定提交安装：

```text
deploy-kit @ git+https://git.example/org/deploy-kit.git@<commit-sha>
```

## 使用约定

包内 `CONVENTIONS.md` 保存跨项目使用约定（包括 `*ConfigAbc` 继承规则）；消费项目可通过 `deploy_kit.read_conventions()` 读取，并在自身说明文档中引用该约定。

## 模块

- `errors`：公共异常层级；所有公开异常继承 `DeployError` 且仅由本模块导出
- `ssh`：同步 SSH/SFTP 门面、并发命令、文件下载上传与流式传输；sudo 认证失败映射为 `SshAuthError`；`EnvSshConfigAbc.use_sudo`（`config`）声明环境级 sudo 策略供项目读取
- `execution`：脱敏执行器、原始结果边界、统一项目运行器助手（`run_local`、`run_local_warn`、`run_checked`、`run_warn`、`remote_output`）与 `say_it` 里程碑输出
- `config`：`deploy.toml` 嵌套配置模型（`*ConfigAbc` 基类 + 项目 `DeployConfig`）、`DeployConfigAbc.from_toml` 加载、`ImageRef`、严格校验与命令模板；registry 默认来自顶层 `[container.registry]`，可按环境用 `[env.<env>.registry]` 完整覆盖（支持 `[env.base.registry]` 合并基底）；提供 `DeployEnv`、`PullPolicy`、`ReinstallMode`、`UninstallFailurePolicy` 等策略枚举，`EnvConfigAbc` 内嵌 `SystemdConfigAbc`、`WheelConfigAbc` 与 `PostgresConfigAbc`/`ClickHouseConfigAbc` 配置基类，以及承载项目/环境/容器与备份上下文的运行时 `DeploymentContext`
- `registry`：镜像引用、Registry v2 读写与安全清理 tag；`VersionTagPolicy` 以 `<env>-<commit>-YYYYmmdd-HHMM[Z|p±HHMM|m±HHMM]` 格式化带本地时区偏移的版本 tag，`VersionTag`/`parse` 提供结构化解析，`prune_version_tags` 清理过期版本 tag 并保护滚动 tag，旧无时区格式不再识别
- `docker`：容器规格、镜像构建/交付、状态观测与共享 Docker 命令/标签常量；`ContainerSpec.bind_mounts` 提供安全绑定路径，`one_shot_command`/`run_one_shot` 构造和执行一次性远端容器，`logs_command` 构造带引用参数的 Docker logs 管道；`pull_image` 在远端拉取主镜像与附加 tag，`list_local_image_tags`/`remove_local_image_tags` 封装本机镜像 tag 查询与删除，`stop_containers` 并发停止容器并返回逐容器结果
- `wheel`：wheel 构建、上传、安装与版本校验；`WheelConfigAbc.dependencies` 声明先于主包安装的同批 wheel，`plan_wheels` 在连接前校验配置并按依赖顺序选择本地最新 wheel；上传超时由 `WheelDeliveryConfigAbc.upload_timeout` 配置；`deploy_wheel(sudo=True)` 对版本查询、安装流程与服务校验的全部远程命令统一提权（SFTP 上传除外），`remote_version` 接受可选 `sudo` 参数
- `systemd`：单元校验与整批安装（`validate_units`、`install_units`）、重载、服务动作与运行中服务的暂停恢复原语（`pause_services`、`resume_services`、`services_paused`）；服务选择、标签和提示由调用方提供
- `pipeline`：可组合的构建/交付/部署阶段
- `clickhouse`：ClickHouse 整库备份、归档/清单校验、恢复预检与显式恢复；使用 `env`、`ClickHouseTableKind` 与 `ClickHouseRestoreMode` 表达配置与恢复模式，通过 `ClickHouseSession`、`ClickHouseQueryResult`、`RawClickHouseClient` 协议注入驱动，`format_restore_preflight` 格式化预检报告
- `paths`、`envfile`、`postgres`：远端路径、环境文件与 PostgreSQL 整库备份恢复（含 fresh-target 恢复和备份文件上下传）；路径校验提供 `validate_absolute_path`、`validate_path_segment` 与静态备份 `static_backup_prelude`，env 文件读写支持自定义 `env_file` 与超时；PostgreSQL 提供 `BackupManifest`（内嵌 `DatabaseIdentity` 与 `BackupArchive`）、`BackupToc`、`LoadedBackup`、`RestorePreflight` 等模型，helper 使用 `PostgresConfigAbc` 与 `DeploymentContext`

## 异常归属

公开异常统一定义在 `deploy_kit.errors` 并继承 `DeployError`：配置/模型错误使用 `ConfigError`，参数与值对象校验使用 `ValidationError`，命令、SSH、registry、Docker、环境文件分别使用 `CommandError`、`SshError` 子类、`RegistryError`、`DockerError`、`EnvFileError`；备份失败基类为 `BackupError`，PostgreSQL 与 ClickHouse 备份恢复分别使用 `PostgresBackupError`、`ClickHouseBackupError`，`RestoreOutcomeUnknownError` 表示恢复结果未知且不可自动重试。消费项目从 `deploy_kit.errors` 导入异常，不再使用兼容别名。

## 共享默认值与常量

`config` 导出跨项目容器默认值 `DEFAULT_CONTAINER_ENV_FILE = "container.env"`、`DEFAULT_CONTAINER_NETWORK = "server"`、`DEFAULT_CONTAINER_PLATFORM = "linux/amd64"`、`DEFAULT_CONTAINER_RESTART_POLICY = "unless-stopped"`，并作为 `EnvConfigAbc`、`EnvContainerConfigAbc`、`ContainerSpec` 和 `DeploymentContext` 的默认值。`docker` 导出 `DOCKER_PULL_CMD`、`DOCKER_BUILD_CMD`、`WATCHTOWER_DISABLE_LABEL`。配置字段有明确默认值时不必声明为 Optional，避免把“某个仓库未使用”编码成 `None`。`config` 同时导出共享镜像默认值 `DEFAULT_BASE_IMAGE = "python:3.15-alpine"`、`DEFAULT_PG_IMAGE = "postgres:18-alpine"`。`SystemdConfigAbc` 的 `unit_dir` 默认 `/etc/systemd/system`，`tmp_dir` 默认 `/tmp`。

## 配置模型继承约定

`DeployConfigAbc.from_toml()` 通过运行时 `get_type_hints()` 读取调用类（如项目 `DeployConfig`）的字段注解，再由 `dataclass_wizard.fromdict` 实例化配置；字段使用的类型来自字段注解本身，不会根据泛型参数或同名子类推断。指定 `env` 时只加载并校验该环境；未传 `env` 且只有一个具名环境时自动选中，否则报错并列出可用环境。`env` 保存选中的单个环境对象；`registry`、`image_ref` 与 `image_full_name` 基于解析后的 registry 计算：默认来自顶层 `[container.registry]`，环境提供 `[env.<env>.registry]` 时使用环境配置（可用 `[env.base.registry]` 合并基底，环境覆盖不与顶层字段级合并），wheel 配置唯一位于选中环境的 `env.wheel`（TOML `[env.<env>.wheel.build]`、`[env.<env>.wheel.delivery]` 与 `[env.<env>.wheel].dependencies`），systemd 配置位于 `[env.<env>.systemd]`，`ssh_target` 从环境 SSH 配置派生；`container_name()` 与 `deployment_context_for()` 提供环境相关的命名与运行时上下文，`DeploymentContext.env_name` 保存环境名字符串。`from_toml` 不接受 `name` 覆盖参数。

- `*ConfigAbc` 是带默认值的具体 dataclass 基类，可直接实例化和加载。仓库不需要某字段的项目行为时，可以直接使用基类，不定义空的 `*Config` 子类；需要新增字段、修改默认值或收窄嵌套类型时，定义具体子类，并在包含它的配置类中用该子类重新声明字段。
- 字段未在具体类中重新声明时，沿用基类注解和基类默认值。上层字段注解为基类时，加载结果也是基类实例；要得到项目具体子类，需在各层配置类中逐层声明对应字段，否则子类新增字段不会被映射。
- 泛型参数只用于静态类型检查，运行时 `get_type_hints()` 不会替换 `TypeVar`。`DeployConfig.env` 必须声明为具体环境配置类型（如 `EnvConfig`）并提供默认工厂；`DeployConfigAbc.env` 本身没有基类默认值。使用容器配置时，具体 `EnvConfig` 必须声明 `containers: dict[str, EnvContainerConfig]`（或对应的项目容器类），否则加载会报注解类型错误。
- 基类已有字段且项目不改变类型、默认值或行为时无需重复声明；项目新增字段（如 `db`、`roles`）或修改默认值时必须在具体类中声明。
- 零参数派生值优先作为配置对象属性按需计算，带调用参数的行为使用方法（如 `deployment_context_for()`）；属性保持惰性校验，不把仅因项目不使用的配置成员声明为 Optional。
- `ImageRef` 定义在 `deploy_kit.config`；`deploy_kit.docker` 与 `deploy_kit.registry` 导入并导出同一类。

## 项目侧部署脚本布局

消费项目推荐将根目录 `deploy.py` 作为薄入口，把实现放入根目录 `tools/deploy/` 包，按配置模型、运行时绑定、容器规格、远端命令、运维操作、CLI 参数与 handler 分层；完整约定见包内 `CONVENTIONS.md` 的 `项目侧部署脚本布局` 小节。

## 验证

在仓库内创建非可编辑安装的虚拟环境（导入边界测试要求已安装包不在源码树中）：

```shell
python -m venv .venv
.venv/bin/python -m pip install -r requirements.d/mypy.txt
.venv/bin/python -m pip install .
.venv/bin/python -m pytest -q
.venv/bin/python -m mypy
pre-commit run --all-files
```
