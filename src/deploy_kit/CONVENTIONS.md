# deploy-kit 跨项目约定

本文件随 `deploy-kit` 包分发，供使用 deploy-kit 的项目读取并遵循。可通过 Python 调用 `deploy_kit.read_conventions()` 获取全文。

## 不做跨版本兼容

重设计配置模型、类名、TOML 键名和公开接口时，不考虑旧版本兼容性，不保留兼容别名、旧键映射或迁移层；直接使用新设计并同步更新调用方。

## 共享默认值与常量

`container.env`、`server`、`linux/amd64`、`unless-stopped` 等容器部署默认值，以及 Docker pull/build 前缀、Watchtower label、基础镜像与 PostgreSQL 镜像默认值，都由 deploy-kit 统一导出或作为基类字段默认值提供。消费项目不得复制常量；跨项目共有的部署设置应由 deploy-kit 增加或扩展 `*ConfigAbc` 配置基类。

## ConfigAbc 子类继承

`*ConfigAbc` 子类只声明新增字段或确实发生变化的字段；类型、默认值和 metadata 完全相同的基类字段保持继承，不要重复声明。deploy-kit 通过运行时 `get_type_hints()` 与 `dataclasses.fields()` 读取配置，继承字段自动参与校验与 `fromdict` 映射。

必须重新声明的情况：

- 泛型字段具体化（例如 `EnvConfig.containers`、`DeployConfig.env`）；`containers` 重新声明时需重复 `field(default_factory=dict)`，`DeployConfig.env` 声明为单个具体环境类型并提供 `field(default_factory=<EnvConfig>)`，否则字段变成必填。
- 修改默认值（例如 `base_image`、`prune`、项目名称）；若基类字段带 metadata（`choices`、`port`、`positive` 等），必须用 `field(default=..., metadata=...)` 一并保留，否则校验丢失。
- 嵌套字段改为项目具体子类（例如 `ContainerConfig.build`、`DeployConfig.container`），否则加载结果是基类实例。
- 项目新增字段必须写在具体配置类中。
