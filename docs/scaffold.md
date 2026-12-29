# Scaffolding a deployment tool

This guide describes the minimum project-side structure for a deployment CLI built on `deploy-kit`. CLI wiring uses deploy-kit's shared Click base (`deploy_kit.cli.DeployCli`) with click and dataclass-click. Framework-specific wiring lives in separate documents, such as [frameworks/django.md](frameworks/django.md).

The goal is a small, explicit adapter:

- `tools/deploy/__main__.py` makes `python -m tools.deploy` the CLI entry point.
- `tools/deploy/runtime.py` owns the `Executor` instance and exposes runner helpers.
- `tools/deploy/config.py` declares the project's concrete configuration classes.
- `tools/deploy/containers.py` and `tools/deploy/remote.py` adapt deploy-kit primitives to the project.
- `tools/deploy/operations.py` composes project operations.
- `tools/deploy/cli_args.py` declares the repo environment subset and subcommand Args; `tools/deploy/cli.py` instantiates `DeployCli` and registers handlers.

Deploy-kit owns reusable primitives, configuration rules, and the shared CLI base. The consumer project owns credentials, service names, container topology, migration strategy, prompts, rollback policy, and project-specific SQL.

## Repository layout

```text
tools/
  __init__.py
  deploy/
    __init__.py
    __main__.py
    runtime.py
    config.py
    containers.py
    remote.py
    operations.py
    cli_args.py
    cli.py
requirements.d/
  deploy.txt
tests/
  deploy/
    test_deploy.py
deploy.toml.example
.dockerignore
```

Keep `deploy.toml` and real `.env` files untracked. Commit `deploy.toml.example` with placeholder hosts, paths, and registry names only. Add `tools/` and `tests/` to `.dockerignore` when the application image copies the repository.

Run the CLI from the repository root with the project interpreter, either an activated virtualenv or its interpreter path:

```shell
python -m tools.deploy --help
.venv/bin/python -m tools.deploy deploy
```

Do not add a root `deploy.py` wrapper. `python -m tools.deploy` invokes `tools.deploy.__main__` directly; use the interpreter that has the project dependencies installed.

Dependency direction is one-way:

```text
tools.deploy.__main__ -> cli -> operations -> containers / remote -> config / runtime
```

Modules must call runner helpers through the `runtime` module (`runtime.run_checked(...)`) instead of importing bound helpers such as `from tools.deploy.runtime import run_checked`. This keeps monkeypatching and test replacement effective. Do not bind `runtime.EXECUTOR` methods at import time either.

## Minimal configuration

Declare concrete configuration classes only where the runtime type system must see them. `DeployConfigAbc.env` must be a concrete environment class, and a concrete environment class that uses containers must redeclare `containers` with the concrete container type.

```python
# tools/deploy/config.py
from dataclasses import dataclass, field

from deploy_kit.config import (
    DeployConfigAbc,
    EnvConfigAbc,
    EnvContainerConfigAbc,
)
from deploy_kit.errors import ConfigError


@dataclass(frozen=True, slots=True)
class AppEnvConfig(EnvConfigAbc[EnvContainerConfigAbc]):
    containers: dict[str, EnvContainerConfigAbc] = field(default_factory=dict)
    static_dir: str = ""

    def validate(self) -> None:
        EnvConfigAbc.validate(self)
        if not self.static_dir:
            raise ConfigError("env.static_dir: required")


@dataclass(frozen=True, slots=True)
class AppConfig(DeployConfigAbc[AppEnvConfig]):
    env: AppEnvConfig = field(default_factory=AppEnvConfig)
```

The example supplies the project name through top-level TOML (`name = "example-app"`); do not hardcode project values as subclass defaults. Project-specific fields use empty sentinels and are validated in `validate()` overrides that call the base explicitly (`DeployConfigAbc.validate(self)` / `EnvConfigAbc.validate(self)`; zero-argument `super()` fails with `slots=True` dataclasses on Python 3.11/3.12); `from_toml()` invokes `validate()` automatically, so subclasses must not override `from_toml()` just to trigger validation. Base validation enforces container project name and role topology plus a valid environment `workpath`; use `require_absolute_path(value, field_path)` for project fields that must be strictly absolute. Environments are defined by `[env.*]` sections rather than CLI choice lists.

If the project needs extra fields, declare them on a concrete subclass as described in [config.md](config.md). Do not redefine unchanged base fields. For `deploy.toml.example`:

```toml
name = "example-app"

[container]
roles = ["app"]

[container.registry]
host = "registry.example.test"
namespace = "example-team"
image = "example-app"
untagged_env = "prd"

[container.build]
base_image = "python:3.13-slim"

[env.dev]
workpath = "/srv/example-app/dev"

[env.dev.ssh]
host = "deploy-dev.example.test"
user = "deploy"
known_hosts = "~/.ssh/known_hosts"

[env.dev.containers.app]
command = ["/usr/local/bin/start-app"]
# Optional per-role override; defaults come from the kit name templates:
# name_template = "{project}-{role}"

[env.prd]
workpath = "/srv/example-app/prd"

[env.prd.ssh]
host = "deploy.example.test"
user = "deploy"
known_hosts = "~/.ssh/known_hosts"

[env.prd.containers.app]
command = ["/usr/local/bin/start-app"]
```

Environment names, hosts, paths, and image references above are placeholders. `[container] roles` declares the ordered role allowlist used by the CLI, with container definitions under `[env.<env>.containers.<role>]`; parse `--roles` selections with `deploy_kit.config.parse_roles`. Container names default to the kit's single- and multi-replica templates; set `name_template` on a role only when overriding them. Values that may vary by project, environment, or operator belong in `deploy.toml`; consumer config subclasses keep empty sentinel defaults and validate required values with `ConfigError` key paths. Keep orchestration, SQL, safety policies, and application command/protocol contracts in code. `deploy-kit` validates configuration keys and types but does not store real credentials for the project.

## Module entry point and runtime

```python
# tools/deploy/__main__.py
from tools.deploy.cli import main

if __name__ == "__main__":
    main()
```

The module entry point is deliberately small and does not re-exec another interpreter. Run `.venv/bin/python -m tools.deploy` when the shell is not running inside the project virtualenv.

```python
# tools/deploy/runtime.py
from functools import partial
from pathlib import Path

from deploy_kit.execution import (
    CommandExecutor,
    redact_secrets,
    remote_output as _remote_output,
    run_checked as _run_checked,
    run_local as _run_local,
    run_local_warn as _run_local_warn,
    run_warn as _run_warn,
    say_it,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
EXECUTOR = CommandExecutor(REPO_ROOT)

run_local = partial(_run_local, executor=EXECUTOR)
run_local_warn = partial(_run_local_warn, executor=EXECUTOR)
run_checked = partial(_run_checked, executor=EXECUTOR)
run_warn = partial(_run_warn, executor=EXECUTOR)
remote_output = partial(_remote_output, executor=EXECUTOR)

__all__ = [
    "EXECUTOR",
    "REPO_ROOT",
    "redact_secrets",
    "remote_output",
    "run_checked",
    "run_local",
    "run_local_warn",
    "run_warn",
    "say_it",
]
```

If local commands can contain secrets, pass them through `CommandExecutor(..., secrets=(...))` so logs and raised errors redact them. Never print raw secrets or raw command output outside the executor's redaction boundary.

## Container and remote adapters

```python
# tools/deploy/containers.py
from deploy_kit.config import ImageRef
from deploy_kit.pipeline import build_env, deploy_env

from tools.deploy import runtime
from tools.deploy.config import AppConfig


def build_image(cfg: AppConfig) -> ImageRef:
    return build_env(cfg, executor=runtime.EXECUTOR)


def deploy_image(cfg: AppConfig, image: ImageRef) -> None:
    deploy_env(cfg, image, executor=runtime.EXECUTOR, preflight_files=True)
```

`preflight_files=True` checks configured env files and mount sources on the deploy host before remote delivery or container changes. Consumers must not reimplement this `test -f` preflight with local shell fragments.

`build_env` builds the configured image and returns its `ImageRef`. `deploy_env` validates the full deployment plan before pushing or connecting, then delivers and replaces containers according to the environment's delivery settings. Add project-specific options only where deploy-kit has no generic primitive; do not copy kit constants or shell quoting.

```python
# tools/deploy/remote.py
from deploy_kit.docker import ContainerSpec, logs_command, run_one_shot
from deploy_kit.envfile import env_set_command
from deploy_kit.execution import Executor
from deploy_kit.ssh import RunResult, SshSession

from tools.deploy.config import AppConfig


def one_shot_spec(cfg: AppConfig, argv: tuple[str, ...]) -> ContainerSpec:
    return ContainerSpec(
        image=cfg.image_ref.full_name(),
        command=argv,
        network=cfg.env.container_network,
        platform=cfg.env.container_platform,
        env_file=cfg.env.container_env_file,
    )


def run_once(
    cfg: AppConfig,
    conn: SshSession,
    argv: tuple[str, ...],
    *,
    executor: Executor,
) -> RunResult:
    return run_one_shot(
        conn,
        one_shot_spec(cfg, argv),
        executor=executor,
        workdir=cfg.env.workpath,
    )


def logs_command_for(
    cfg: AppConfig,
    role: str,
    *,
    since: str = "",
    grep: str = "",
    tail: int | None = None,
) -> str:
    container = cfg.container_names(role)[0]
    return logs_command(container, since=since, grep=grep, tail=tail)


def stream_logs(
    conn: SshSession,
    cfg: AppConfig,
    role: str,
    *,
    since: str = "",
    grep: str = "",
    tail: int | None = None,
    executor: Executor,
) -> RunResult:
    command = logs_command_for(cfg, role, since=since, grep=grep, tail=tail)
    return executor.remote(conn, command, timeout=None, check=False)


def set_env_value(
    conn: SshSession,
    cfg: AppConfig,
    key: str,
    value: str,
    *,
    executor: Executor,
) -> RunResult:
    command = env_set_command(
        cfg.env.workpath,
        key,
        value,
        env_file=cfg.env.container_env_file,
    )
    return executor.remote(conn, command)
```

Container paths, env file names, and command arguments are validated and quoted by deploy-kit. Keep free-form project parsing at the adapter edge; reject or quote values before they become command strings.

## Operations and CLI

```python
# tools/deploy/operations.py
from deploy_kit.ssh import SshConnection

from tools.deploy import containers, remote, runtime
from tools.deploy.config import AppConfig


def build(cfg: AppConfig) -> None:
    containers.build_image(cfg)


def deploy(cfg: AppConfig) -> None:
    image = containers.build_image(cfg)
    containers.deploy_image(cfg, image)


def logs(
    cfg: AppConfig,
    *,
    role: str,
    since: str,
    grep: str,
    tail: int | None,
) -> None:
    with SshConnection(cfg.ssh_target) as conn:
        remote.stream_logs(
            conn,
            cfg,
            role,
            since=since,
            grep=grep,
            tail=tail,
            executor=runtime.EXECUTOR,
        )


def env_set(cfg: AppConfig, key: str, value: str) -> None:
    with SshConnection(cfg.ssh_target) as conn:
        remote.set_env_value(
            conn,
            cfg,
            key,
            value,
            executor=runtime.EXECUTOR,
        )
```

```python
# tools/deploy/cli_args.py
from dataclasses import dataclass
from typing import Annotated

from dataclass_click import argument, option
from deploy_kit.config import DeployEnv

DEFAULT_ENV = DeployEnv.DEV
ENV_CHOICES: tuple[DeployEnv, ...] = (DeployEnv.DEV, DeployEnv.TEST)


@dataclass
class LogsArgs:
    role: Annotated[str, argument()]
    since: Annotated[str, option(default="", help="Docker --since value.")] = ""
    grep: Annotated[str, option(default="", help="Case-insensitive extended regex.")] = ""
    tail: Annotated[int, option(default=200, show_default=True, help="Trailing lines.")] = 200


@dataclass
class EnvSetArgs:
    key: Annotated[str, argument()]
    value: Annotated[str, argument()]
```

```python
# tools/deploy/cli.py
import click
from dataclass_click import dataclass_click
from deploy_kit.cli import DeployCli

from tools.deploy import operations, runtime
from tools.deploy.cli_args import DEFAULT_ENV, ENV_CHOICES, EnvSetArgs, LogsArgs
from tools.deploy.config import AppConfig

cli = DeployCli(
    config_cls=AppConfig,
    config_path=runtime.REPO_ROOT / "deploy.toml",
    env_choices=ENV_CHOICES,
    default_env=DEFAULT_ENV,
    help="Example deployment tool.",
)


@cli.command("build")
@click.pass_obj
def build(cfg: AppConfig) -> None:
    operations.build(cfg)


@cli.command("deploy")
@click.pass_obj
def deploy(cfg: AppConfig) -> None:
    operations.deploy(cfg)


@cli.command("logs")
@click.pass_obj
@dataclass_click(LogsArgs, kw_name="args")
def logs(cfg: AppConfig, args: LogsArgs) -> None:
    operations.logs(cfg, role=args.role, since=args.since, grep=args.grep, tail=args.tail)


@cli.command("env-set")
@click.pass_obj
@dataclass_click(EnvSetArgs, kw_name="args")
def env_set(cfg: AppConfig, args: EnvSetArgs) -> None:
    operations.env_set(cfg, args.key, args.value)


def main() -> None:
    cli.main()
```

```python
# tests/deploy/test_cli.py
from click.testing import CliRunner

from tools.deploy.cli import cli


def test_cli_help_lists_repo_env_subset() -> None:
    result = CliRunner().invoke(cli, ["--help"])
    assert result.exit_code == 0
    assert "--env [dev|test]" in result.output
```

`DeployCli` owns the common `chain=True, invoke_without_command=True` group, the `--env` option restricted to `ENV_CHOICES`, config loading into `ctx.obj`, help-without-config behavior, and the single failure boundary. `--env` help lists only the repository subset declared with `DeployEnv`; top-level `--help` and no-command invocations do not load `deploy.toml`, while subcommand invocations (including subcommand `--help`) load the selected environment. `main()` catches `DeployError`, `RuntimeError`, `OSError`, and `subprocess.CalledProcessError`, prints a redacted `[fail] deploy aborted: <message>` line to stderr, and exits 1; Click usage errors keep exit code 2. Do not catch and retry restore operations whose outcome can be unknown.

## Minimal tests

Test pure builders directly and patch project-layer functions at the owning module. Use `deploy-kit` protocol fakes or injected executors for code that talks to a remote host; never connect to a real host in unit tests.

```python
# tests/deploy/test_deploy.py
import shlex
from pathlib import Path

import pytest
from deploy_kit.config import ImageRef
from deploy_kit.docker import one_shot_command

from tools.deploy import containers, operations, remote
from tools.deploy.config import AppConfig

TEST_TOML = """\
name = "example-app"

[container.registry]
host = "registry.example.test"
namespace = "example-team"
image = "example-app"

[container.build]
base_image = "python:3.13-slim"

[env.dev]
workpath = "/srv/example-app/dev"

[env.dev.containers.app]
command = ["sleep", "infinity"]
"""


@pytest.fixture
def cfg(tmp_path: Path) -> AppConfig:
    path = tmp_path / "deploy.toml"
    path.write_text(TEST_TOML, encoding="utf-8")
    return AppConfig.from_toml(path, env="dev")


def test_deploy_builds_then_deploys(monkeypatch: pytest.MonkeyPatch, cfg: AppConfig) -> None:
    events: list[str] = []
    image = ImageRef("registry.example.test", "example-team", "example-app", "dev")

    monkeypatch.setattr(
        containers,
        "build_image",
        lambda config: events.append("build") or image,
    )
    monkeypatch.setattr(
        containers,
        "deploy_image",
        lambda config, ref: events.append("deploy"),
    )

    operations.deploy(cfg)
    assert events == ["build", "deploy"]


def test_one_shot_command_quotes_arguments(cfg: AppConfig) -> None:
    spec = remote.one_shot_spec(cfg, ("python", "-c", "print('hello')"))
    command = one_shot_command(spec, workdir=cfg.env.workpath)
    assert shlex.quote("print('hello')") in command
```

## Extending the scaffold

Add capabilities through the existing project modules and kit seams:

- Configuration: add project fields to `config.py` and document the corresponding TOML keys. Use [config.md](config.md) for `*ConfigAbc` inheritance and validation rules.
- Registry and image lifecycle: use [containers.md](containers.md) for version tags, pruning, one-shot containers, and delivery modes.
- Remote host primitives: use [ssh.md](ssh.md) for `Executor`, `SshSession`, path guards, and env files.
- systemd services: use [systemd.md](systemd.md) for unit installation and service pause/resume.
- Python package wheel deployment: use [wheel.md](wheel.md) for multi-package declarations (`env.<env>.wheel.packages`), selection and dependency helpers, planning, building, uploading, and installing wheels.
- Database workflows: use [postgres.md](postgres.md) and [clickhouse.md](clickhouse.md) for backup, preflight, restore, and migration boundaries.

A project operation should remain a thin composition of these primitives. Migration state machines, field transformations, prompts, rollback policy, and application-specific SQL belong in the project, not in the scaffold or deploy-kit.

## Upgrading deploy-kit

When updating the pinned deploy-kit revision in `requirements.d/deploy.txt`:

- Read `CHANGELOG.md`, the guides for changed modules, module docstrings, and `deploy_kit.read_conventions()` since the previous revision.
- Review `tools/deploy/config.py`, `containers.py`, `remote.py`, `operations.py`, and `cli.py` and migrate them to the latest kit features and interfaces, not merely the breaking changes required to run.
- Remove local helpers or duplicated behavior that a newer kit primitive supersedes; do not keep compatibility branches.
- Run the project tests, strict mypy, and pre-commit after the migration.

Changing only the pinned revision is not a complete upgrade.

## Done criteria

Before treating the scaffold as complete:

- `python -m tools.deploy` is the only CLI entry point, run from the repository root with the project interpreter; there is no root `deploy.py`.
- `tools/deploy/cli.py` uses `deploy_kit.cli.DeployCli` with an explicit `DeployEnv` subset (`ENV_CHOICES`, `DEFAULT_ENV`) and does not hand-roll the group callback, `--env` option, or error boundary.
- `tools/deploy/` contains no credentials, real `deploy.toml`, or `.env` data.
- Every remote shell fragment is produced by deploy-kit helpers or explicitly validated and quoted by the project.
- All validation that can run before a side effect does run before the side effect.
- Tests use temporary configuration files and protocol fakes; no test connects to production or local Docker daemons.
- `mypy` covers `tools/deploy`, and `.dockerignore` excludes deployment tooling from application images.
- After a deploy-kit upgrade, `tools/deploy` uses the latest relevant kit features and interfaces rather than only fixing breakage.
