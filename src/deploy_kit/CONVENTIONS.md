# deploy-kit 跨项目约定

本文件随 `deploy-kit` 包分发，供使用 deploy-kit 的项目读取并遵循。可通过 Python 调用 `deploy_kit.read_conventions()` 获取全文。

## 不做跨版本兼容

重设计配置模型、类名、TOML 键名和公开接口时，不考虑旧版本兼容性，不保留兼容别名、旧键映射或迁移层；直接使用新设计并同步更新调用方。

## 公开异常

所有公开异常位于 `deploy_kit.errors` 并继承 `DeployError`；消费项目应从该模块导入具体异常，不使用兼容别名。配置错误为 `ConfigError`，公开参数/值对象校验为 `ValidationError`，命令、SSH、registry、Docker、环境文件使用对应领域异常；备份失败基类为 `BackupError`，PostgreSQL 与 ClickHouse 分别使用 `PostgresBackupError`、`ClickHouseBackupError`；`RestoreOutcomeUnknownError` 要求显式处理，不得自动重试恢复。

## 共享默认值与常量

`container.env`、`server`、`linux/amd64`、`unless-stopped` 等容器部署默认值，以及 Docker pull/build 前缀、Watchtower label、基础镜像与 PostgreSQL 镜像默认值，都由 deploy-kit 统一导出或作为基类字段默认值提供。消费项目不得复制常量；跨项目共有的部署设置应由 deploy-kit 增加或扩展 `*ConfigAbc` 配置基类。

## ConfigAbc 子类继承

`*ConfigAbc` 子类只声明新增字段或确实发生变化的字段；类型、默认值和 metadata 完全相同的基类字段保持继承，不要重复声明。deploy-kit 通过运行时 `get_type_hints()` 与 `dataclasses.fields()` 读取配置，继承字段自动参与校验与 `fromdict` 映射。

必须重新声明的情况：

- 泛型字段具体化（例如 `EnvConfig.containers`、`DeployConfig.env`）；`containers` 重新声明时需重复 `field(default_factory=dict)`，`DeployConfig.env` 声明为单个具体环境类型并提供 `field(default_factory=<EnvConfig>)`，否则字段变成必填。
- 修改默认值（例如 `base_image`、`prune`、项目名称）；若基类字段带 metadata（`port`、`positive`、`non_negative` 等），必须用 `field(default=..., metadata=...)` 一并保留，否则校验丢失。
- 嵌套字段改为项目具体子类（例如 `ContainerConfig.build`、`DeployConfig.container`、`EnvConfig.wheel`），否则加载结果是基类实例。
- 项目新增字段必须写在具体配置类中。

配置归属：registry 默认来自顶层 `[container.registry]`；需要按环境使用不同 registry 时，在选中环境的 `[env.<env>.registry]` 提供完整 `host`/`namespace`/`image` 覆盖（可用 `[env.base.registry]` 共享基底），环境覆盖不与顶层字段级合并；未提供时回退顶层。wheel 配置只位于选中环境 `[env.<env>.wheel]` 的 `dependencies`、`[env.<env>.wheel.build]` 与 `[env.<env>.wheel.delivery]`，通过 `DeployConfigAbc.wheel` 只读属性访问；systemd 配置位于 `[env.<env>.systemd]`；不提供顶层 wheel 或环境级 wheel 覆盖字段。策略字段类型为 `PullPolicy`、`ReinstallMode`、`UninstallFailurePolicy` 等枚举，TOML 中仍填写其字符串值。

## 项目侧部署脚本布局

deploy-kit 只提供共享部署原语与配置模型；消费项目的部署脚本采用薄入口加 `tools/deploy/` 项目包的结构：

- 根目录 `deploy.py` 只保留解释器/虚拟环境重执行引导与调用 `tools.deploy.cli.main()`，不放配置模型、业务逻辑或 shell/SQL 拼接。
- 实现模块放在根目录 `tools/deploy/` 包，不使用与入口同名的 `deploy/` 包：`config.py` 放配置模型，`runtime.py` 绑定 `Executor` 与运行器助手，`containers.py` 放容器规格与镜像交付，`remote.py` 放一次性远端容器命令，`operations.py` 放项目运维操作，`cli_args.py` 放参数 dataclass，`cli.py` 放命令注册与 handler。
- 模块只通过 `runtime` 模块属性访问执行器与运行器助手，避免按值绑定导致测试替换失效；模块依赖保持单向，由 `cli` 聚合。
- 重复的 `docker run ... ./manage.py ...` 命令、角色健康检查/环境变量计算和 SQL 构造应抽取为纯函数或统一命令构造器，CLI handler 只做参数校验、调用与输出。
- 项目包纳入 mypy 检查范围；若 Docker 镜像复制整个仓库，将 `tools/` 加入 `.dockerignore`，避免部署工具实现进入应用镜像。
- 测试从实际归属模块导入并 patch 符号，不依赖根入口脚本重新导出内部符号。

## 通用部署原语边界

- 路径校验、静态备份目录 shell 守卫、自定义 env 文件读写、一次性容器执行与 logs 构造、ClickHouse 恢复预检格式化使用 deploy-kit 对应模块；项目的配置字段名、挂载目标、迁移状态机、DDL、字段变换、失败提示和回滚策略留在项目侧。
- 版本 tag 统一由 `VersionTagPolicy` 生成和解析：新格式编码本地时间及偏移，零偏移使用 `Z`，正/负偏移使用 `p`/`m` 后接 `HHMM`；旧无时区格式不再识别。
- 一次性容器通过 `ContainerSpec`（含 `bind_mounts`）和 `run_one_shot` 执行，挂载路径和命令参数必须由 kit 引用，项目不拼接未校验 shell 片段。
