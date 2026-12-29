# deploy-kit documentation index

This documentation is written primarily for AI coding agents that consume `deploy-kit` to build deployment tools, and for agents that maintain `deploy-kit` itself. Human readers can use the Chinese [README](../README.md) as the entry point.

## Reading protocol

Use this order when working on a consumer project:

1. Read the task routing table below and open every document required by the task.
2. Inspect the relevant installed package symbols and their docstrings. Public docstrings, type signatures, and tests are the source of truth for exact parameters, validation rules, return values, and exceptions.
3. Read the cross-project conventions before changing configuration models, shared constants, exceptions, deployment layout, or version tags. From an installed package call `deploy_kit.read_conventions()`; in a repository checkout the same file is [../src/deploy_kit/CONVENTIONS.md](../src/deploy_kit/CONVENTIONS.md).
4. When repository maintenance is the task, read [../AGENTS.md](../AGENTS.md) after the relevant topic documents.

The Python package is installed from this Git repository. Long-form guides are not shipped in the wheel. Installed public module docstrings include direct links to the corresponding repository documents, using this URL prefix:

```text
https://github.com/rexzhang/deploy-kit/blob/main/
```

For example, the Docker module links to `docs/containers.md` under that prefix. If a local checkout exists, prefer reading the matching file directly; otherwise fetch the URL above.

If a guide and an API docstring appear to disagree, follow the docstring and its tests, then report or fix the stale guide.

## Task routing

| Task | Required documents |
| --- | --- |
| Build or restructure a deployment tool in a product repository | [scaffold.md](scaffold.md), [cli.md](cli.md), [config.md](config.md), [ssh.md](ssh.md), [containers.md](containers.md) |
| Build or change the shared deployment CLI | [cli.md](cli.md), [scaffold.md](scaffold.md), [../src/deploy_kit/CONVENTIONS.md](../src/deploy_kit/CONVENTIONS.md) |
| Upgrade a consumer project to a newer deploy-kit revision | [../CHANGELOG.md](../CHANGELOG.md), [scaffold.md](scaffold.md), [../src/deploy_kit/CONVENTIONS.md](../src/deploy_kit/CONVENTIONS.md), and the guides for changed modules |
| Define or extend `deploy.toml` models and environment selection | [config.md](config.md), [../src/deploy_kit/CONVENTIONS.md](../src/deploy_kit/CONVENTIONS.md) |
| Build, push, pull, replace, inspect, or stop containers | [containers.md](containers.md) |
| Manage image tags, version tag parsing, or registry cleanup | [containers.md](containers.md), [../src/deploy_kit/CONVENTIONS.md](../src/deploy_kit/CONVENTIONS.md) |
| Implement SSH access, remote execution, path checks, env file edits, one-shot containers, or logs | [ssh.md](ssh.md), [containers.md](containers.md) |
| Install or control systemd units | [systemd.md](systemd.md) |
| Build, plan, upload, or install Python wheels | [wheel.md](wheel.md) |
| Back up or restore PostgreSQL | [postgres.md](postgres.md) |
| Back up or restore ClickHouse | [clickhouse.md](clickhouse.md) |
| Integrate deploy-kit with Django management commands or migrations | [frameworks/django.md](frameworks/django.md), [postgres.md](postgres.md) |
| Understand cross-module boundaries, error handling, and execution ordering | [architecture.md](architecture.md) |
| Maintain this repository | [../AGENTS.md](../AGENTS.md), [architecture.md](architecture.md) |

## Module map

| Module | Responsibility | Primary guide |
| --- | --- | --- |
| `deploy_kit` | Package version and `read_conventions()` entry point | [../README.md](../README.md) |
| `deploy_kit.errors` | Public exception hierarchy and error payloads | [architecture.md](architecture.md) |
| `deploy_kit.cli` | Shared Click CLI base, environment choice type, failure boundary | [cli.md](cli.md) |
| `deploy_kit.config` | `deploy.toml` models, loading, validation, shared constants | [config.md](config.md) |
| `deploy_kit.registry` | Registry v2 client, version tags, tag pruning | [containers.md](containers.md) |
| `deploy_kit.docker` | Container specs, Docker commands, image delivery, logs | [containers.md](containers.md), [ssh.md](ssh.md) |
| `deploy_kit.pipeline` | Ordered build, delivery, and replacement pipeline | [containers.md](containers.md) |
| `deploy_kit.ssh` | Capability-based SSH sessions, batching, transfers | [ssh.md](ssh.md) |
| `deploy_kit.execution` | `Executor` protocol, logging, redaction, runner helpers | [ssh.md](ssh.md) |
| `deploy_kit.paths` | Remote path validation and shell preludes | [ssh.md](ssh.md) |
| `deploy_kit.envfile` | Remote env file reads, updates, and key checks | [ssh.md](ssh.md) |
| `deploy_kit.systemd` | Unit validation, installation, lifecycle, pause/resume | [systemd.md](systemd.md) |
| `deploy_kit.wheel` | Multi-package wheel selection, planning, build, upload, and installation | [wheel.md](wheel.md) |
| `deploy_kit.postgres` | PostgreSQL backup, preflight, restore, transfer | [postgres.md](postgres.md) |
| `deploy_kit.clickhouse` | ClickHouse backup, verification, preflight, restore | [clickhouse.md](clickhouse.md) |

## Non-negotiable rules

- Validate configuration and public arguments before the first side effect. Several APIs deliberately validate every item in a batch before touching remote state.
- Do not duplicate shared defaults, constants, exception classes, version tag rules, or project layouts in consumer projects. Extend the kit or import its values.
- Do not add backward-compatibility aliases or legacy configuration migrations. Update callers together with the kit.
- Deployment values that can vary by project, environment, or operator belong in `deploy.toml` and project `*ConfigAbc` fields; do not hardcode project defaults in consumer config subclasses or `tools/deploy`. Environment names come from the fixed `DeployEnv` enum; consumers declare the repo-supported subset in `tools/deploy/cli_args.py` and define configured environments in `deploy.toml` `[env.*]` sections. Consumer deployment CLIs use `deploy_kit.cli.DeployCli` and do not hand-roll group callbacks, `--env` options, or error boundaries. Keep behavior, SQL, safety policies, and application command/protocol contracts in code.
- Every deploy-kit upgrade must review the kit features and interfaces added since the previously pinned revision and update the consumer's `tools/deploy` to use them. Changing the dependency pin alone is not a complete upgrade.
- Keep secrets out of exceptions, normal logs, repository files, and `repr` output. Use the redaction paths provided by `execution` and the credential-safe models in `postgres`.
- Treat `RestoreOutcomeUnknownError` as a stop signal. Do not retry automatically; require manual inspection.
- Version tags use the current local-time-plus-offset format. Legacy tags without an offset are ignored by selection and pruning and require manual cleanup or rebuilds.
- Tests use temporary config files and protocol fakes. Do not connect to real production hosts, databases, registries, or Docker daemons.
