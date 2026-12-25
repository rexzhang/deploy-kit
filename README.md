# deploy-kit

跨项目复用的部署基础能力，Python 3.15+，包名 `deploy-kit`，导入名 `deploy_kit`。

## 安装

从本地仓库：

```shell
pip install -e /path/to/deploy-kit
```

从 Git 仓库：

```text
deploy-kit @ git+https://git.example/org/deploy-kit.git@<commit-sha>
```

## 模块

- `deploy_kit.ssh`：SSH 阻塞门面、jump 解析、异步 SSH 连接复用
- `deploy_kit.runner`：凭证脱敏、本地与远端命令执行助手
- `deploy_kit.paths`：远端路径表达式与目录校验
- `deploy_kit.envfile`：远端 `.env` 读写与值校验
- `deploy_kit.docker`：Docker 容器运行参数、状态与资源解析
- `deploy_kit.postgres`：PostgreSQL 整库备份、manifest、恢复 preflight/apply

## 验证

```shell
python -m pytest -q
mypy --no-incremental
pre-commit run --all-files
```
