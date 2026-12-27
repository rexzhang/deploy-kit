# deploy-kit

Python 3.11+ 的跨项目部署原语，发布包名 `deploy-kit`，导入名 `deploy_kit`。

## 安装

从 Git 仓库固定提交安装：

```text
deploy-kit @ git+https://git.example/org/deploy-kit.git@<commit-sha>
```

## 模块

- `errors`：公共异常层级与兼容别名
- `ssh`：同步 SSH/SFTP 门面、并发命令与流式传输
- `execution`：脱敏执行器与原始结果边界
- `config`：`deploy.toml` 嵌套配置模型（`*ConfigAbc` 基类 + 项目 `DeployConfig`）、严格校验与命令模板；提供 `DeployEnv` 标准环境枚举
- `registry`：镜像引用、Registry v2 读写与安全清理 tag
- `docker`：容器规格、镜像构建/交付与状态观测
- `wheel`：wheel 构建、上传、安装与版本校验；上传超时由 `WheelDeliveryConfigAbc.upload_timeout` 配置
- `systemd`：单元安装、重载与服务动作
- `pipeline`：可组合的构建/交付/部署阶段
- `paths`、`envfile`、`postgres`：远端路径、环境文件与 PostgreSQL 整库备份恢复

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
