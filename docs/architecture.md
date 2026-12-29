# Architecture and execution model

`deploy-kit` is a library of deployment primitives, not an application framework. Product repositories keep their project commands, topology, migration logic, prompts, and rollback policies. The kit provides reusable building blocks, a shared CLI base, explicit injection seams, and predictable failure modes.

## Layers and dependency direction

```text
errors
  ^
config, paths, execution
  ^
ssh, envfile, docker, registry
  ^
wheel, systemd, postgres, clickhouse, pipeline
  ^
cli (only module importing click / dataclass-click)
  ^
consumer project code
```

`errors` is the bottom layer and contains only exception types. Configuration models and shared constants live in `config`. Low-level host interaction flows through `ssh`, `execution`, `paths`, and `envfile`. Higher-level workflows compose those seams:

- `docker` and `registry` handle image, container, and registry operations.
- `pipeline` orders image build, push, pull, container replacement, and post-deploy commands.
- `wheel` and `systemd` handle package deployment and service lifecycle.
- `postgres` and `clickhouse` handle database backup and restore workflows.
- `cli` wraps the click + dataclass-click deployment CLI base over config, errors, and execution.
- `__init__.py` exposes only the package version and `read_conventions()`.

Except for `cli`, modules must not import CLI libraries, Django, project modules, or concrete database drivers. Optional integration details are injected through protocols or callables.

## Shared contracts

Configuration models are frozen dataclasses built from `*ConfigAbc` bases. `config.DeployConfigAbc.from_toml()` validates keys and types before mapping data and returns a concrete project configuration. Shared defaults and Docker constants live in the kit; consumers must not copy them. See [config.md](config.md) and [../src/deploy_kit/CONVENTIONS.md](../src/deploy_kit/CONVENTIONS.md).

Public value objects and arguments are validated with `ValidationError`. Configuration construction and loading use `ConfigError`. Remote execution failures map to domain errors such as `CommandError`, `SshError`, `DockerError`, `RegistryError`, and the backup-specific subclasses. All public exceptions are defined in `deploy_kit.errors` and inherit `DeployError`.

Two safety rules apply across modules:

- Validate all configuration-independent inputs and every batch item before causing a side effect. This includes bind mounts, version tags, service names, container specs, restore modes, and wheel plans.
- Do not automatically retry a restore after `RestoreOutcomeUnknownError`. The database state is unknown and needs manual inspection.

## Injection seams

Public primitives do not create hidden SSH connections or subprocess wrappers. The common seams are:

- `Executor` and its default implementation `CommandExecutor` in `execution` for local and remote command execution. Public helpers accept `executor` as a keyword argument.
- `SshSession` in `ssh` for remote command, batch, file transfer, and streaming operations. `SshConnection` is the default concrete implementation. `SshTarget` describes connection and authentication settings, including optional jump-host settings.
- `ClickHouseSession` and `RawClickHouseClient` protocols in `clickhouse` for database queries and streaming inserts.
- `pipeline.deploy_env(..., connect=SshConnection)` for lazy SSH construction during deployment.
- `run_one_shot` and `run_checked` return `RunResult` values or raise checked command exceptions; callers control timeout, quiet logging, and sudo behavior.

The default constructors are the only places that bind concrete implementations. Higher-level functions and tests use the protocol or injectable callable, which keeps remote behavior replaceable without monkeypatching transport internals.

## Execution and side-effect ordering

Several high-level workflows make ordering explicit:

- `pipeline.deploy_env` validates delivery settings, container specs, and command templates before pushing an image or connecting over SSH. It connects only when remote work is needed and closes the connection in `finally`.
- `registry.prune_tags` checks that every requested delete/protect tag exists and resolves all digests before the first delete request.
- `wheel.plan_wheels` expands dependency wheels and validates delivery/install settings before any remote action. `deploy_wheel` uploads before installing and verifies the installed version afterward.
- `systemd.validate_units` and `install_units` validate the complete batch before uploading; `pause_services` discovers and validates states before stopping, and restores already paused services if a later stop fails.
- PostgreSQL and ClickHouse restores require a read-only preflight and explicit confirmation fingerprint. The apply step re-checks that the target state did not change before writing.
- `docker.run_one_shot` invokes `run_checked`; non-zero exit becomes `CommandError`. `recreate_container` validates the renderable spec before stopping the previous container.

When adding a workflow, preserve this pattern: preflight first, report exact mismatches, perform the smallest possible side-effect sequence, and make unknown outcomes explicit.

## Logging, redaction, and secrets

`execution.CommandExecutor` logs redacted copies of commands and output; `redact_secrets` masks literal secrets, URI credentials, and `PGPASSWORD` values. Raw output is available only through the explicit `remote_output` boundary. Normal exceptions and log messages must not contain secret values, raw `.env` contents, or connection URIs.

`postgres.DatabaseCredentials` and configuration dataclasses hide credential fields from `repr`. Restore scripts pass credentials through temporary environment or stdin mechanisms and verify archive checksums before writing.

## Where to put new behavior

Add a primitive to `deploy-kit` when it is reusable across projects, independent of a web framework, and has a clear protocol seam. Keep project-specific names, registry components, container topology, migration SQL, retry policy, user prompts, and rollback instructions in the consumer repository. Update the fixed module list test and documentation contract when changing the public surface.
