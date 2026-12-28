# AGENTS.md

本文件面向在本仓库工作的 AI 编码代理，说明项目边界、验证入口与维护约定。修改前先读本文件与 `README.md`。

## 项目定位

- `deploy-kit` 是 Python 3.11+ 的共享部署原语库，发布包名为 `deploy-kit`，导入名为 `deploy_kit`。
- 只维护可复用的部署原语和配置模型；CLI、服务拓扑、数据库迁移流程、设备停服与通知等策略保留在消费项目侧；`systemd` 提供通用服务暂停恢复机制，服务 glob、排除名单、显示标签与提示由调用方提供。
- 模块集合固定为 `errors`、`config`、`clickhouse`、`execution`、`ssh`、`registry`、`docker`、`wheel`、`systemd`、`pipeline`、`paths`、`envfile`、`postgres`；不要引入 click、dataclass-click、Django 或项目模块依赖。
- `tests/test_imports.py` 按安装后的包检查模块清单、`py.typed`、版本元数据和禁用导入；新增或重命名模块时同步更新该契约定和验证边界。
- 运行时依赖只使用 `asyncssh~=2.24.2` 与 `dataclass-wizard~=1.0.0`；依赖声明保持 `~=` 风格，开发与类型工具分别放在 `requirements.d/dev.txt` 和 `requirements.d/mypy.txt`。

## 环境与验证

- 使用项目虚拟环境或系统可用的 Python，不要执行 `uv run`、`uvx` 或 `uv pip`。
- 源码采用 `src` 布局，导入边界测试要求已安装包位于源码树外；修改源码后构建 wheel 并以非可编辑方式安装到验证环境，再运行测试与类型检查：

```shell
python -m build --wheel --outdir /tmp/deploy-kit-dist
.venv/bin/python -m pip install -r requirements.d/mypy.txt
.venv/bin/python -m pip install /tmp/deploy-kit-dist/deploy_kit-0.3.0-*.whl
.venv/bin/python -m pytest -q
.venv/bin/python -m mypy
```

- lint 统一经系统 `pre-commit` 执行，配置在 `.pre-commit-config.yaml`；检查新增未跟踪文件时用 `git ls-files --cached --others --exclude-standard -z | xargs -0 pre-commit run --files`，hook 改写后循环重跑至通过。
- PostgreSQL 集成测试需要 Docker 与可达的临时 PostgreSQL 集群，使用一次性临时容器和数据：

```shell
DEPLOY_KIT_POSTGRES_INTEGRATION=1 .venv/bin/python -m pytest -q -m integration tests/test_postgres_integration.py
```

- CI 定义在 `.github/workflows/check.yml`，包含 Python 3.11～3.15 串行矩阵、wheel 安装后的隔离测试与 strict mypy、pre-commit，以及 self-hosted PostgreSQL 集成作业；不得跳过版本或伪造外部集成门禁通过。

## 接口与实现约束

- 共享原语的公开形参使用 `Executor` 与 `SshSession` 协议；只有默认构造入口可以使用 `CommandExecutor` 或 `SshConnection` 具体类型。`Executor` 暴露只读 `cwd`，`SshSession` 包含 `put()`、`get()`、`stream_to()` 与 `close()`。统一项目运行器助手 `run_local`、`run_local_warn`、`run_checked`、`run_warn`、`remote_output` 与 `say_it` 位于 `execution`；运行器助手遵循相同协议参数与仅关键字 `executor` 约定，`say_it` 输出脱敏并在 pytest 下跳过系统语音。`paths` 提供绝对路径/路径段校验与 `static_backup_prelude`；`envfile` 读写支持自定义 `env_file` 与超时；`docker` 的 `run_one_shot`/`logs_command` 负责一次性远端执行与日志命令构造；`clickhouse.format_restore_preflight` 只格式化预检结果，不访问驱动或打印。
- 配置由 `DeployConfigAbc.from_toml()` 读取 `deploy.toml`，经 `tomllib` 解码、嵌套表合并后以 `dataclass-wizard` `fromdict` 映射到具体 `DeployConfig` 子类；共享模型以 `*ConfigAbc` 为基类并为字段提供默认值，`DeployConfigAbc.env` 的默认值由具体配置类提供。类型校验必须拒绝错误类型，不得让映射库把数字字符串、布尔或浮点数强转为正确类型。配置错误只包含键路径和固定原因，不打印原值、原始异常链或 TOML 文本；不做版本兼容别名，凭据字段隐藏。
- 配置映射以运行时 `get_type_hints()` 的字段注解为准：未在具体类重声明的字段沿用基类注解和默认值，加载为基类实例；泛型参数不参与运行时替换，仓库必须在具体 `DeployConfig` 声明 `env: EnvConfig = field(default_factory=EnvConfig)`，使用容器时在具体 `EnvConfig` 声明 `containers: dict[str, EnvContainerConfig]`。没有字段或默认值差异的 `*ConfigAbc` 可直接使用，无需定义空子类；需要项目行为时在每层包含类中重新声明字段。零参数派生值优先作为配置属性按需计算，带调用参数的行为使用方法，配置属性保持惰性校验。 策略字段 `pull_base`/`prune` 使用 `PullPolicy`，`reinstall` 使用 `ReinstallMode`，`uninstall_failure` 使用 `UninstallFailurePolicy`；TOML 字符串在加载时转换为枚举，直接构造也接受字符串并由模型转换为枚举。wheel 配置只属于选中环境（`EnvConfigAbc.wheel`，TOML `[env.<env>.wheel].dependencies`、`[env.<env>.wheel.build]`/`[env.<env>.wheel.delivery]`），`DeployConfigAbc.wheel` 是只读派生属性；systemd 配置位于 `[env.<env>.systemd]`；registry 默认来自顶层 `[container.registry]`，环境可在 `[env.<env>.registry]` 提供完整 `host`/`namespace`/`image` 覆盖（可用 `[env.base.registry]` 共享基底），未设置时回退顶层，环境覆盖不与顶层字段级合并。`DeploymentContext.env_name` 保存环境名字符串，`from_toml` 不接受 `name` 覆盖参数。
- 共享容器默认值与共享镜像默认值（`DEFAULT_BASE_IMAGE`、`DEFAULT_PG_IMAGE`）由 `config` 导出，共享 Docker 命令与 Watchtower label 常量由 `docker` 导出；消费项目不得复制常量。PostgreSQL 与 ClickHouse 部署设置分别由 `PostgresConfigAbc`、`ClickHouseConfigAbc` 收集并嵌套在 `EnvConfigAbc.postgres`、`EnvConfigAbc.clickhouse`，凭据字段 `admin_database_uri` 不出现在 repr。`*ConfigAbc` 子类只声明新增或变更字段，不重复基类默认值；跨项目使用约定保存在包内 `CONVENTIONS.md`，通过 `deploy_kit.read_conventions()` 读取并同步到消费项目说明。配置字段有明确默认值时使用非 Optional 默认值，`None` 只保留给真实运行时缺省语义。`ImageRef` 定义在 `config`，`docker` 与 `registry` 导出同一类；`DeployConfigAbc` 的 `env` 是单个选中环境对象，提供 `registry`、`ssh_target`、`image_ref`、`image_full_name` 派生属性及 `container_name()`、`deployment_context_for()`；访问派生属性时惰性校验。数据库配置与部署上下文分离：`PostgresConfigAbc` 只承载 PostgreSQL 数据库字段，项目名、环境名、workpath、network、env 文件、应用容器名与共享备份目录由运行时 `DeploymentContext` 承载；`container_name()` 与 `DeploymentContext.container_name()` 共用同一命名规则。
- 公开异常统一定义在 `errors.py` 并继承 `DeployError`：配置错误用 `ConfigError`，公开参数/值对象校验用 `ValidationError`，命令错误用 `CommandError`，SSH 用 `SshError` 子类，registry/Docker/环境文件分别用 `RegistryError`、`DockerError`、`EnvFileError`；备份失败基类为 `BackupError`，PostgreSQL 与 ClickHouse 备份恢复用 `PostgresBackupError`、`ClickHouseBackupError`，未知恢复结果用 `RestoreOutcomeUnknownError`。其他模块不把异常类写入 `__all__`，所有模块声明 `__all__`；不保留兼容别名，公开函数不直接抛出裸 `RuntimeError` 或 `ValueError`。
- SSH 传输失败、缺失退出状态和超时抛出 `SshError` 子类，不得返回伪退出码；`run_batch` 任一失败时取消并等待其余任务收尾，不返回部分结果。普通日志和异常文本使用脱敏副本，原始输出只经 `remote_output` 返回。
- PostgreSQL 备份模型使用 `BackupManifest`（`target: DatabaseIdentity`、`archive: BackupArchive`）、`BackupToc`、`LoadedBackup` 与 `RestorePreflight`（`target_credentials`、`target_database`）；恢复以 v2 清单的完整 schema 指纹、精确表行数、迁移账本、目标身份和会话停机状态为准；schema 指纹覆盖列、约束、索引、触发器、视图/物化视图、序列参数、函数/过程、类型/域/枚举定义，不包含集群、OID 等易变字段。v1 清单只允许恢复到空库或新库；写入异常按 `RestoreOutcomeUnknownError` 处理，不自动重试，不删除保护备份。admin URI、密码及 libpq 敏感参数值不得进入 repr 或普通日志。
- `clickhouse` 的公开模型使用 `env`（归档 JSON 键仍为 `stage`）、`ClickHouseTableKind`、`ClickHouseRestoreMode`（`EMPTY_TARGET`/`IN_PLACE`）与 `row_counts`；文件名校验函数为 `validate_backup_filename`。PostgreSQL 恢复模式由 `RestoreMode` 表达 staged、in-place 与 fresh-target，非法模式入参抛 `ValidationError`；fresh-target 必须确认目标数据库身份、空 schema、CREATE 权限和会话停机状态。备份文件上下传使用 `SshSession.get()`/`put()` 和统一的 `backup_dir_prelude` 路径前缀，执行文件名校验、原子临时文件替换和失败清理，跳板机连接由 `SshTarget.jump` 隧道统一承载。
- 流水线在首次副作用前完成所有配置、模板、容器与 SSH 校验；registry 交付先 push 再连接拉取，只有实际远端动作才连接并最终关闭。镜像直传必须回收本地进程、管道、stderr 线程并按阶段归因失败。
- wheel 上传先于卸载；`same_version`、`always`、`never` 语义保持明确，`warn` 只有在卸载失败后重新确认目标发行包未安装时才容忍，安装始终 checked。`plan_wheels` 在首次远端动作前校验依赖包与 delivery 并选出有序本地 wheel；带未展开 `dependencies` 的配置不得直接部署。`deploy_wheel(sudo=True)` 对 pre/install/post/restart、`remote_version` 版本查询与 `require_active` 服务校验的全部远程命令统一传 sudo（SFTP 上传不经 sudo）；`EnvSshConfigAbc.use_sudo` 为环境级布尔配置字段（默认 False）供项目调用点读取。systemd 动作使用 `SystemdAction` 枚举，active 校验遍历全部服务且不隐式 sudo。`validate_units`/`install_units` 在所有单元校验成功后才上传，单元使用随机 `0700` 暂存目录并在成功或失败后尽力清理；`pause_services`/`resume_services`/`services_paused` 状态复核使用 `LoadState`/`ActiveState`，恢复失败只告警且不覆盖主异常。
- 版本 tag 生命周期由 `registry.VersionTagPolicy` 统一：新格式 `<env>-<commit>-<YYYYmmdd-HHMM[Z|p±HHMM|m±HHMM]>` 编码本地时间和偏移（零偏移写 `Z`，正偏移写 `p`，负偏移写 `m`），`built_at` 必须带时区且偏移为整分钟；`VersionTagPolicy.parse` 返回 `VersionTag` 或 `None`，`select` 按带时区时刻倒序返回匹配 tag，`expired` 按 `retain_count` 切分，旧无时区格式不再识别；`prune_version_tags` 复用 `prune_tags` 的共享 digest 保护并接受 `protect` 滚动 tag。本机镜像 tag 查询/删除由 `docker.list_local_image_tags`/`remove_local_image_tags` 提供，远端镜像拉取由 `docker.pull_image` 依次拉取主镜像与附加 tag（默认超时 `None`，支持 platform/quiet 参数），批量停机由 `docker.stop_containers` 并发调用 `SshSession.run_batch` 并返回逐容器结果；这些原语都通过 `Executor`/`SshSession` 注入，不依赖消费项目模块。
- `execution.say_it` 通过 argv 列表调用 macOS `say`，不经 shell 解释消息，并在 `say` 不可用时忽略 `OSError`。
- 测试优先使用被测代码常量或测试模块常量，公共测试替身放在 `tests/fakes.py`；不要通过模糊子串、跳过标记或削弱断言掩盖失败，测试替身需符合协议形参。

## 其他约定

- Python 代码使用 f-string、`@dataclass`、完整类型标注、`pathlib.Path` 和 strict mypy；不要使用 `os.path`、`%` 格式化或 `.format()`。
- 文档与注释只保留当前状态和向前兼容信息；Markdown 文档不使用粗体强调，无显式行宽配置时不折行。
- `CHANGELOG.md` 条目采用英文提交消息风格，追加到 `## Next`；bump 时将 `## Next` 内容移入版本头并保留空 `## Next`，破坏性变更置顶单列成组。没有明确要求不新增 TODO 条目。
- 不读取或提交私有 `deploy.toml`、`.env` 或凭据，不连接真实主机或生产数据库，不执行真实部署。
- 仅在用户明确要求 `commit` 时按提交流程核对改动、测试与 lint、交付 commit message 并确认后执行提交；commit message 默认英文 Conventional Commits，不加署名行。
