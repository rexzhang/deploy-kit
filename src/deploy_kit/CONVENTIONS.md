# deploy-kit cross-project conventions

This file ships with the `deploy-kit` package and is returned by `deploy_kit.read_conventions()`. It lists mandatory rules for consumer projects. Detailed guides live in the deploy-kit repository under `https://github.com/rexzhang/deploy-kit/blob/main/docs/`; start with `docs/index.md` or the matching guide linked from the relevant module docstring.

## Documentation and source of truth

- Public docstrings, type annotations, and tests define exact API contracts. Repository guides explain workflows and cross-module rules.
- Read the module docstring link before extending a deployment flow. The documentation is written for AI coding agents; `README.md` is the human-facing Chinese entry point.
- Do not duplicate kit constants, defaults, validation rules, or exception classes in consumer projects. Extend a kit primitive or `*ConfigAbc` base when behavior is genuinely cross-project.

## No cross-version compatibility

Redesign configuration models, class names, TOML keys, and public interfaces directly. Do not keep compatibility aliases, old key mappings, migration layers, or legacy exception names. Update consumers together with the kit.

## Deployment values live in deploy.toml

- Values that can vary by project, environment, or operator (project name, roles and default roles, paths, backup directories, ports/publish addresses, replica counts, timeouts, build/pull/prune policies, integration keys) belong as `*ConfigAbc` fields and are supplied through `deploy.toml`; `deploy.toml.example` documents placeholders and current project values.
- Consumer `*ConfigAbc` subclasses must not keep project-specific default values. Use empty string, empty tuple, or `None` sentinels and validate required values with `ConfigError` carrying the full key path in `validate()` overrides that call the base explicitly (`DeployConfigAbc.validate(self)` or `EnvConfigAbc.validate(self)`; zero-argument `super()` fails with `slots=True` dataclasses on Python 3.11/3.12). `DeployConfigAbc.from_toml()` calls `validate()` automatically after mapping; do not override `from_toml()` just to trigger validation. Base validation enforces container project name and role topology plus a valid environment `workpath`; use `require_absolute_path(value, field_path)` for project fields that must be strictly absolute. Re-declare fields only for type concretization, nested type narrowing, new fields, repeated metadata, or inheritance/override semantics.
- Only cross-project shared constants exported by deploy-kit may serve as defaults; do not copy project defaults into Python.
- Environment names are limited to the fixed `DeployEnv` enum values (`local`, `dev`, `test`, `uat`, `prd`). Consumer `tools/deploy/cli_args.py` declares the repository-supported subset (`ENV_CHOICES`, `DEFAULT_ENV`); `deploy.toml` `[env.*]` sections define the configured environments. Consumer CLIs use `deploy_kit.cli.DeployCli`; do not hand-roll environment Choice lists, group callbacks, `--env` options, or error boundaries.
- Keep behavior and contracts in code: orchestration order, SQL, shell/argv quoting, validation and safety policies, application management command argv and protocol markers, application environment variable contracts, and per-invocation CLI defaults.
- Keep secrets only in private `deploy.toml`; committed examples contain placeholders only.

## Updating deploy-kit

When upgrading the pinned deploy-kit revision in a consumer project, review `CHANGELOG.md`, the relevant repository guides, module docstrings, and `deploy_kit.read_conventions()` changes since the previously pinned revision. Update `tools/deploy` (configuration models, container specs, remote operations, and CLI) to adopt the latest kit features and interfaces, not only to fix breaking changes that prevent it from running. Audit `tools/deploy` for mutable deployment settings that remain hardcoded and move them into configuration models and `deploy.toml`. Remove local helpers superseded by newer kit primitives and do not keep compatibility branches. Changing the dependency pin alone is not a complete upgrade.

## Public exceptions

All public exceptions live in `deploy_kit.errors` and inherit `DeployError`. Import exception classes from that module only; do not re-export aliases from other modules.

- `ConfigError`: configuration file, model construction, or strict configuration mapping failure.
- `ValidationError`: invalid public argument or value object.
- `CommandError`, `SshError` subclasses, `RegistryError`, `DockerError`, `EnvFileError`: domain operation failures.
- `BackupError`; `PostgresBackupError`; `ClickHouseBackupError`: backup/restore failures.
- `RestoreOutcomeUnknownError`: an operation may have changed the database. Stop, preserve protection backups, and require manual inspection; never automatically retry.

## Shared defaults and constants

Container defaults (`container.env`, `bridge`, `linux/amd64`, `unless-stopped`), default container name templates (`DEFAULT_CONTAINER_NAME_TEMPLATE`, `DEFAULT_REPLICA_CONTAINER_NAME_TEMPLATE`), healthcheck options, base/PostgreSQL images, Docker command prefixes, Watchtower labels, and systemd default paths are exported by `deploy_kit.config` or `deploy_kit.docker`. Container network names are project-specific; custom networks are configured in `deploy.toml` (`container_network`). Consumer projects import shared values; they must not copy them. Cross-project deployment settings belong in a deploy-kit `*ConfigAbc` base.

## ConfigAbc subclass inheritance

`*ConfigAbc` classes are frozen dataclasses with defaults. Consumer subclasses declare only new fields or fields whose type, default, or behavior genuinely changes. Runtime loading reads `get_type_hints()` and `dataclasses.fields()`, so inherited fields participate in validation automatically.

Re-declare a field when:

- A generic field must be concretized, for example `EnvConfig.containers` or `DeployConfig.env`.
- A nested field narrows to a project-specific subclass, such as `ContainerConfig.build` or `EnvConfig.wheel`.
- A field needs changed validation or inheritance semantics, such as empty-string sentinels that inherit env-level defaults.
- The project adds a field.

When re-declaring a field that carries metadata (`port`, `positive`, `non_negative`, `choices`, and similar), repeat the metadata in `field(...)`. For a container mapping, repeat `default_factory=dict`. For `DeployConfig.env`, declare one concrete environment class with a default factory. Type parameters are not runtime substitutions: if a field stays annotated as a base class, the loader creates a base instance and project-only fields will not be mapped. Project values such as name, base image, pruning policy, ports, or timeouts belong in `deploy.toml`; do not express them as subclass defaults.

Configuration ownership:

- Registry defaults come from top-level `[container.registry]`. An environment may provide a complete `[env.<env>.registry]` override (optionally assembled with `[env.base.registry]`). Environment overrides do not merge field-by-field with top-level registry settings.
- Container delivery defaults come from top-level `[container.delivery]`. The singular `[env.<env>.container.delivery]` table provides field-level overrides resolved by `DeployConfigAbc.delivery`; it is distinct from the plural `[env.<env>.containers.<role>]` mapping. `[env.base.container.delivery]` participates through `env.base` deep merging, giving precedence top-level defaults < `env.base` overrides < selected environment overrides. Override fields use `None` to mean inherit and merging must test `is not None`, not truthiness; effective `ContainerDeliveryConfigAbc` fields are non-Optional defaults.
- Container roles are declared by the ordered top-level `[container] roles` array. Access them through `DeployConfigAbc.roles` and parse comma-separated CLI selections with `parse_roles(spec, allowed)`. Role container definitions remain at `[env.<env>.containers.<role>]`; top-level `roles` is not accepted. Container mapping keys are roles, spec names derive only from `DeployConfigAbc.container_names(role)`, and a `name` field is not accepted. `env_file`, `network`, `platform`, and `restart_policy` use `None` to inherit `env.<env>.container_*` defaults while explicit empty strings remain empty; use `resolve_container_specs` so inheritance, replica naming/templates, deterministic naming, and the default `WATCHTOWER_DISABLE_LABEL` merge are applied consistently.
- Container roles default to `deploy_by_default = true` and `replicas = 1`. Container names resolve only through `DeployConfigAbc.container_names(role)` using `name_template` or the default `DEFAULT_CONTAINER_NAME_TEMPLATE` / `DEFAULT_REPLICA_CONTAINER_NAME_TEMPLATE`; templates accept only `{project}`, `{env}`, `{role}`, and `{instance}`, multi-replica templates must include `{instance}`, and rendered names must match Docker's safe name subset and be unique across configured containers. Use `default_deploy_roles(project)` and `select_deploy_roles(project, roles=None)` for default/explicit selection instead of duplicating role filtering; explicit selection may include `deploy_by_default = false` roles. Base `DeployConfigAbc.validate()` calls `validate_container_roles(project)` for container configurations and `from_toml()` invokes it automatically; consumer `validate()` overrides call `DeployConfigAbc.validate(self)` explicitly. `command` and `publish` instance placeholders and `publish_port_base` define replica behavior; the pipeline uses the same selection and replica expansion.
- Wheel settings exist only on the selected environment: `[env.<env>.wheel.delivery]` holds environment delivery defaults and `[env.<env>.wheel.packages.<name>]` declares packages (`build`, `delivery` override, sibling `dependencies`, `deploy_by_default`); access them through the read-only `DeployConfigAbc.wheel` property returning `WheelPackagesConfigAbc`. Use `parse_wheel_packages`, `select_wheel_packages`, `resolve_wheel_config`, `resolve_wheel_packages`, and `plan_wheels` for CLI parsing, selection, delivery merging, dependency ordering, and planning; do not hand-roll package defaults, override merging, or ordering. Package keys come from configuration; consumer CLIs must not hardcode package lists.
- Systemd settings live at `[env.<env>.systemd]`.
- Strategy values are strings in TOML corresponding to enums (`PullPolicy`, `ReinstallMode`, `UninstallFailurePolicy`, `DeliveryMode`, `Compressor`, and others). Invalid values are configuration errors.
- Use non-Optional defaults when a field has a cross-project default; reserve `None` for real runtime absence or for explicit inheritance in override configuration classes. Project-required values that must come from `deploy.toml` may use empty string, empty tuple, or `None` sentinels with `ConfigError` validation. Keep derived zero-argument values as lazily validated properties and parameterized behavior as methods.

## Project-side deployment layout

Consumer projects use a package entry point rather than a root `deploy.py` wrapper:

- Entry point: `tools/deploy/__main__.py`, invoked from the repository root as `python -m tools.deploy` (or `.venv/bin/python -m tools.deploy`) with the project interpreter that has dependencies installed.
- Implementation package: `tools/deploy/`. Recommended modules: `config.py` (configuration models), `runtime.py` (executor and bound runner helpers), `containers.py` (container specs and image delivery), `remote.py` (one-shot remote commands and remote file helpers), `operations.py` (project operations), `cli_args.py` (`DEFAULT_ENV`, `ENV_CHOICES`, and subcommand argument dataclasses), and `cli.py` (`DeployCli` instantiation and command registration).
- `tools/deploy/cli.py` instantiates `deploy_kit.cli.DeployCli` with the project config class, config path, explicit `DeployEnv` subset, and default environment; `main()` delegates to `cli.main()`. Do not hand-roll the Click group callback, `--env` option, or exception boundary. No-argument commands do not define empty Args dataclasses; commands with arguments use dataclass-click `Args` with `@cli.command` → `@click.pass_obj` → `@dataclass_click`.
- Keep `tools/` and `tests/` out of application images with `.dockerignore` when the image copies the repository.
- Modules access the executor and runner helpers through the `runtime` module (`runtime.run_checked(...)`), not by-value imports that defeat patching. Keep module dependencies one-way and aggregate them in `cli`.
- Extract repeated command builders, health checks, environment mutations, and SQL construction into pure functions or the appropriate kit primitive; CLI handlers perform argument validation, invocation, and output only.
- Put deployment tests under `tests/` and import/patch symbols from the owning module. Prefer protocol fakes and temporary config files over live hosts.

## Deployment primitive boundaries

- Path validation, static backup directory shell guards, env file reads/writes, one-shot container construction/execution, Docker logs command construction, and ClickHouse restore preflight formatting are deploy-kit responsibilities. Project configuration field names, mount targets, migration state machines, DDL, field transforms, prompts, and rollback policy remain project-owned.
- Container specs use `ContainerSpec` including `mounts` (`ContainerMount`); role specs use `resolve_container_specs` (or `resolve_container_spec` for one replica); one-shot containers use `run_one_shot`; logs use `logs_command`. Remote deployment preflights use `required_remote_files`, `preflight_remote_files`, and `deploy_env(..., preflight_files=True)` instead of rebuilding `test -f` shell fragments. Do not assemble unvalidated shell fragments for paths, mounts, or arguments.
- Transfer and backup helpers pass through `Executor`/`SshSession` seams and preserve timeouts, atomic temp-file replacement, and failure cleanup. Use `DeploymentContext.backup_host_path` for host backup mounts and `backup_dir_setup_prelude` when a remote backup operation needs `mkdir` and a workdir change; `backup_dir_prelude` only defines shell variables.
- Rely on `VersionTagPolicy` for version tag format and parsing. The format encodes local wall-clock time plus offset: `Z` for UTC, `pHHMM` for positive offsets, and `mHHMM` for negative offsets, appended directly after the local `HHMM` time (for example `<env>-<commit>-20260101-1200p0800` for a local time of 12:00 at +08:00). Legacy tags without an offset are not recognized by selection or pruning; rebuild or clean them manually.
- Restore operations require read-only preflight, explicit confirmation matched to the preflight fingerprint, and a fresh state check before writing. Do not auto-retry after `RestoreOutcomeUnknownError`.
- Secrets stay out of repository files, `repr`, normal logs, and generated command strings. Use kit redaction and credential-safe models; never commit private `deploy.toml`, `.env`, or credentials.
