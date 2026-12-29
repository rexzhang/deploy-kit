# Configuration

`deploy_kit.config` provides `*ConfigAbc` dataclass bases, strict TOML loading through `DeployConfigAbc.from_toml()`, shared deployment defaults, strategy enums, and the runtime `DeploymentContext`. The source docstrings on each class and property are authoritative for exact field defaults and validation; this guide covers the intended usage and extension workflow.

## Loading model

A project defines concrete dataclasses derived from the kit bases:

```python
from dataclasses import dataclass, field
from deploy_kit.config import (
    DeployConfigAbc,
    EnvConfigAbc,
    EnvContainerConfigAbc,
)


@dataclass(frozen=True, slots=True)
class AppEnvConfig(EnvConfigAbc[EnvContainerConfigAbc]):
    containers: dict[str, EnvContainerConfigAbc] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AppConfig(DeployConfigAbc[AppEnvConfig]):
    env: AppEnvConfig = field(default_factory=AppEnvConfig)
```

Supply the project name through the top-level `name = "example-app"` TOML key rather than as a subclass default. Project deployment values belong in `deploy.toml`; keep subclass declarations for schema structure or cross-project defaults only.

`from_toml(path, env=...)` reads a TOML file, validates that every `[env.*]` name and the explicit `env` argument belong to the fixed `DeployEnv` enum, applies strict key/type validation, selects one environment, maps it with `dataclass-wizard`, and then calls `validate()` on the loaded configuration. `env` is keyword-only and accepts either a string value or a `DeployEnv` member. If omitted and exactly one non-`base` environment exists, that environment is selected; otherwise the error lists available environments. Only the selected environment is validated and normalized.

`DeployConfigAbc.validate()` validates shared configuration invariants after loading: container configurations (declared `container.roles` or configured containers) require a non-empty project `name` and a valid role topology through `validate_container_roles()`, then `EnvConfigAbc.validate()` checks a non-empty `workpath` is absolute or home-relative (`~`, `~/...`). Project subclasses with additional fields override `validate()`, call the base explicitly (`DeployConfigAbc.validate(self)` or `EnvConfigAbc.validate(self)`; zero-argument `super()` fails with `slots=True` dataclasses on Python 3.11/3.12), and must not override `from_toml()` solely to trigger validation. Use `require_absolute_path(value, field_path)` when a project field must be strictly absolute; it converts path validation into a `ConfigError` keyed by `field_path`.

`[env.base]` is merged recursively into the selected environment table before validation. Nested tables such as SSH, containers, postgres, and wheel are deep-merged, with the selected environment winning on conflicting keys. Top-level registry settings are not merged field-by-field with a per-environment registry override.

Validation failures use `ConfigError` containing a key path and a fixed reason. Error messages do not echo raw values, secrets, the TOML document, or a chained exception. Unknown keys, wrong types, missing required fields, invalid enum values, and invalid list items are rejected; no compatibility aliases or deprecated key mappings exist.

## Configuration hierarchy

- `DeployConfigAbc`: top-level `env`, `name`, and `container`. Provides derived properties `wheel`, `registry`, `delivery`, `roles`, `image_ref`, `image_full_name`, and `ssh_target`, `container_names(role)`, `deployment_context_for(application_containers=())`, and the post-load `validate()` hook.
- `ContainerConfigAbc`: top-level `registry`, `build`, `delivery`, and `roles`.
- `RegistryConfigAbc`: `host`, `namespace`, `image`, `untagged_env` (default `"prd"`). `require_components()` reports missing components.
- `BuildConfigAbc`: base image, platform, build args, pull/inspect/prune policy, and pre-build commands.
- `EnvConfigAbc`: environment name, SSH settings, `workpath`, container defaults, container delivery overrides, backup paths, nested PostgreSQL/ClickHouse/systemd configuration, container mapping, wheel configuration, post-deploy commands, optional registry override.
- `EnvContainerConfigAbc`: one role container definition: command, publish, env file, env vars, labels, volumes, mounts, network, platform, healthcheck, restart policy, IP, replicas, and `name_template`. `env_file`, `network`, `platform`, and `restart_policy` use `None` to inherit the environment-level `container_*` defaults; explicit empty strings remain empty. The mapping key is the role and container names come from `DeployConfigAbc.container_names(role)`; a `name` key is rejected.
- `EnvSshConfigAbc`: host, port, user, known hosts, jump host, client keys, passwords/passphrase fields, `use_sudo`, and `load_ssh_config`.
- `ContainerDeliveryConfigAbc`: effective delivery mode, compressor, remote load command, remote pull platform, restart command.
- `ContainerDeliveryOverrideConfigAbc`: field-level environment delivery overrides; `None` inherits the top-level value.
- `EnvContainerOverridesConfigAbc`: the singular `env.<env>.container` override table, currently holding `delivery`; distinct from the plural `containers` role mapping.
- `WheelDeliveryConfigAbc`: effective wheel delivery settings (environment defaults or merged result).
- `WheelDeliveryOverrideConfigAbc`: field-level package delivery overrides using `None` to inherit environment defaults; explicit empty strings and empty tuples remain overrides.
- `WheelPackageConfigAbc`: one package declaration under `env.<env>.wheel.packages.<name>` (`build`, `delivery` override, sibling `dependencies`, `deploy_by_default`).
- `WheelPackagesConfigAbc`: environment wheel settings at `env.<env>.wheel` (`delivery` defaults plus ordered `packages` mapping); `validate(path)` checks package names, distribution names, and the dependency graph.
- `WheelConfigAbc`: resolved single-package configuration returned by `resolve_wheel_config()` and `resolve_wheel_packages()` and accepted by wheel build, upload, install, and version helpers.
- `PostgresConfigAbc`, `ClickHouseConfigAbc`, `SystemdConfigAbc`: database and systemd defaults used by their respective workflows.

Strategy enums are string enums:

| Enum | Values |
| --- | --- |
| `DeliveryMode` | `registry`, `stream`, `local` |
| `Compressor` | `zstd`, `gzip` |
| `DeployEnv` | `local`, `dev`, `test`, `uat`, `prd` |
| `PullPolicy` | `skip`, `warn`, `check` |
| `ReinstallMode` | `same_version`, `always`, `never` |
| `UninstallFailurePolicy` | `abort`, `warn` |

TOML values are strings; direct dataclass construction coerces matching strings as well. Invalid values raise `ConfigError` with the field path.

## Inheritance rules

`*ConfigAbc` subclasses should declare only new fields or fields whose type, default, or metadata actually change. The loader inspects runtime `get_type_hints()` and `dataclasses.fields()`, so unchanged inherited fields are validated normally. The full mandatory rules are packaged in [CONVENTIONS.md](../src/deploy_kit/CONVENTIONS.md).

Re-declare a field when:

- A generic field must be concretized, such as `EnvConfig.containers` or `DeployConfig.env`.
- A nested field narrows to a project subclass, such as `ContainerConfig.build` or `EnvConfig.wheel`.
- A field needs changed validation or inheritance semantics, such as empty-string sentinels that inherit env-level defaults.
- The project adds a field.

When re-declaring a field that carries metadata (`port`, `positive`, `non_negative`, `choices`), repeat the metadata in `field(...)`. Otherwise validation is lost. For a container mapping, repeat `field(default_factory=dict)`. For `DeployConfig.env`, use a single concrete environment type and a default factory.

Fields not re-declared keep the base annotation and base instance type. If a nested object is typed as a base class, the loader produces that base class and cannot map project-only fields into it.

## Configuration values and defaults

Deployment values that can vary by project, environment, or operator belong in `deploy.toml`, not in consumer `*ConfigAbc` subclass defaults. Declare project-specific fields with empty string, empty tuple, or `None` sentinels and validate required values with a full-path `ConfigError` in `validate()`, which `from_toml()` calls after loading:

```python
@dataclass(frozen=True, slots=True)
class AppEnvConfig(EnvConfigAbc[EnvContainerConfigAbc]):
    containers: dict[str, EnvContainerConfigAbc] = field(default_factory=dict)
    static_dir: str = ""

    def validate(self) -> None:
        EnvConfigAbc.validate(self)
        if not self.static_dir:
            raise ConfigError("env.static_dir: required")
```

Project-level `DeployConfigAbc` subclasses override `validate()`, call `DeployConfigAbc.validate(self)`, and add project checks; they do not need to override `from_toml()`. For required absolute paths use `require_absolute_path(value, field_path)`, which reports `ConfigError` with the field path and a fixed reason.

Only cross-project shared constants exported by deploy-kit may serve as defaults. Environment names are limited to the fixed `DeployEnv` enum values (`local`, `dev`, `test`, `uat`, `prd`); `deploy.toml` defines the configured subset in `[env.*]` sections. Consumer `tools/deploy/cli_args.py` declares the repo-supported subset (`ENV_CHOICES`, `DEFAULT_ENV`) for `deploy_kit.cli.DeployCli`; do not hand-roll environment Choice lists. Keep behavior and contracts in code: orchestration order, SQL, shell/argv quoting, validation and safety policies, application management command argv and protocol markers, application environment variable contracts, and per-invocation CLI defaults. Commit only placeholder or non-secret values in `deploy.toml.example`; keep secrets in private `deploy.toml`.

## Registry, images, and environment selection

Image references use `config.ImageRef`, re-exported as the same class by `deploy_kit.registry` and `deploy_kit.docker`. It contains `host`, `namespace`, `image`, and optional `tag`; components reject empty or unsafe shell-sensitive values.

Top-level `[container.registry]` is the default. If the selected environment provides `[env.<env>.registry]`, that table is used as a complete replacement, not a field-level overlay. `[env.base.registry]` may supply shared values to all environments before selection. `ImageRef.for_env()` uses the environment name as the tag unless `untagged_env` matches, in which case the reference has no tag. Invalid registry components surface as `ConfigError`.

```toml
[container.registry]
host = "registry.example.test"
namespace = "example-team"
image = "example-app"
untagged_env = "prd"
```

## Container roles

Top-level `[container] roles` declares the project-wide ordered allowlist of deployable container roles. Roles are environment-independent; the plural `[env.<env>.containers.<role>]` tables map those roles to container definitions. `DeployConfigAbc.roles` returns the configured tuple, and `parse_roles(spec, allowed)` parses comma-separated CLI selections: an empty or whitespace-only spec selects every allowed role in order, entries are stripped and empty segments are ignored, and unknown roles or an empty configured list raise `ConfigError`.

Role selection helpers:

- `default_deploy_roles(project)` returns declared role keys in order, omitting roles not configured in the selected environment and containers with `deploy_by_default = false`; when top-level roles are empty it falls back to configured container mapping order.
- `select_deploy_roles(project, roles=None)` returns default roles for `None`; explicit roles preserve order, reject empty/duplicate roles, must exist in the selected environment, must belong to top-level roles when declared, and may include `deploy_by_default = false` roles.
- `validate_container_roles(project)` checks a non-empty unique role list, container keys belonging to declared roles, non-empty container `command`, and at least one default deployable role.

Role containers support replica expansion and default-deploy flags:

```toml
[container]
roles = ["web", "ws_device_agent", "mock_tob_zkzc"]

[env.base.containers.web]
command = ["web"]
publish = "0.0.0.0:8100:8000"

[env.base.containers.ws_device_agent]
replicas = 2
command = ["ws_device_agent", "ws_device_agent_{instance}"]
publish = "0.0.0.0:{host_port}:8080"
publish_port_base = 8111

[env.base.containers.mock_tob_zkzc]
command = ["mock_tob_zkzc"]
deploy_by_default = false
```

`replicas` defaults to `1`. Container names are rendered from `name_template`; an empty template selects `DEFAULT_CONTAINER_NAME_TEMPLATE` (`{project}-{env}-{role}`) for one replica or `DEFAULT_REPLICA_CONTAINER_NAME_TEMPLATE` (`{project}-{env}-{role}-{instance}`) for multiple replicas, so ordinary roles do not declare a template. Explicit templates accept only `{project}`, `{env}`, `{role}`, and `{instance}` (1-based); templates for multiple replicas must contain `{instance}`, and rendered names must match the Docker safe-name subset and be unique across configured containers. `command` and `publish` support `{project}`, `{env}`, `{role}`, `{instance}` (1-based), and `{host_port}` placeholders; `{host_port}` uses `publish_port_base + instance - 1`, and non-empty `publish` with multiple replicas must contain `{host_port}` or `{instance}`. `deploy_by_default` defaults to `true`.

## Environment and delivery settings

```toml
[container.delivery]
mode = "registry"
compressor = "zstd"
remote_pull = true
remote_pull_platform = "linux/amd64"

[env.dev]
workpath = "/srv/example-app/dev"
container_env_file = "container.env"
container_network = "example-network"
backups_dir_name = "backups"

[env.dev.container.delivery]
mode = "stream"
compressor = "gzip"

[env.dev.ssh]
host = "deploy-dev.example.test"
user = "deploy"
known_hosts = "~/.ssh/known_hosts"
use_sudo = false

[env.dev.containers.app]
command = ["/usr/local/bin/start-app"]
publish = "8080:8080"
ip = "172.20.0.122"

[[env.dev.containers.app.mounts]]
source = "/srv/app/config.toml"
target = "/etc/app.toml"
read_only = true
```

`workpath` and `backups_dir_name` feed path helpers and backup directory calculations. `container_network` defaults to Docker's built-in `bridge` network; configure a custom network explicitly in `deploy.toml`. `containers.<role>` is keyed by role; the deployment container name is `{project}-{env}-{role}` for one replica and `{project}-{env}-{role}-1`..`-N` for multiple replicas, and `name` is not a container config field. `containers.<role>` fields `env_file`, `network`, `platform`, and `restart_policy` inherit `[env.<env>]` `container_env_file`, `container_network`, `container_platform`, and `container_restart_policy` when omitted or `None`; explicit empty strings remain empty. `containers.<role>.mounts` declares structured bind mounts with `source`, `target`, and `read_only`; `containers.<role>.ip` optionally pins a static IPv4 address on the configured container network; `replicas`, `deploy_by_default`, `publish_port_base`, and `command`/`publish` instance placeholders are described under Container roles.

Delivery defaults come from top-level `[container.delivery]`. The singular `[env.<env>.container.delivery]` table supplies field-level overrides, resolved by `DeployConfigAbc.delivery`; fields omitted or set to `None` inherit from the top-level table. It is distinct from the plural `containers` role mapping. `[env.base.container.delivery]` participates in environment inheritance through the regular `env.base` deep merge, so precedence is top-level defaults < `env.base` overrides < selected environment overrides. `mode` selects normal registry delivery, direct image streaming, or local-only operations. `restart_command` is a project-owned command template; when set, pipeline execution uses it instead of automatic container recreation.

SSH target construction is lazy. `env.to_ssh_target()` returns `None` when no host is set; when a host is set, `user` is required. Empty secret fields become `None`. `write`-only/read-only access and `load_ssh_config` affect connection behavior; see [ssh.md](ssh.md).

PostgreSQL, ClickHouse, and systemd tables live under the selected environment:

```toml
[env.dev.postgres]
image = "postgres:18-alpine"
admin_database_uri = "postgres://admin:change-me@db.example.test:5432/example"
restore_target_db = "example_restore"
keep_days = 10
migration_table = "django_migrations"

[env.dev.clickhouse]
backup_container_dir = "/backups"
schema_timeout = 600.0
backup_timeout = 7200.0
restore_timeout = 7200.0

[env.dev.systemd]
unit_dir = "/etc/systemd/system"
tmp_dir = "/tmp"
```

Do not commit real URIs or credentials. `admin_database_uri` is excluded from `repr`; the same applies to SSH secret fields. Use a temporary or injected configuration in tests.

Wheel settings belong only to the selected environment: `[env.<env>.wheel.delivery]` holds environment delivery defaults and `[env.<env>.wheel.packages.<name>]` declares each package (`build`, `delivery` override, sibling `dependencies`, and `deploy_by_default`). Package delivery fields merge over environment defaults field by field with `None` meaning inherit. `DeployConfigAbc.wheel` is a read-only property returning the selected environment's `WheelPackagesConfigAbc`. See [wheel.md](wheel.md).

## Derived properties and deployment context

- `wheel` returns the selected environment's wheel packages configuration.
- `registry` validates and returns the selected environment's registry override, or the top-level registry.
- `delivery` returns effective delivery settings by applying non-None `env.<env>.container.delivery` fields over `container.delivery` defaults.
- `roles` returns the top-level `container.roles` tuple in order.
- `image_ref` constructs the image reference for the selected environment.
- `image_full_name` returns `image_ref.full_name()`.
- `ssh_target` returns `env.to_ssh_target()`, raising `ConfigError` when no SSH host is configured.
- `container_names(role)` returns the resolved replica names for the role in order, honoring `name_template` or the default templates and validating role selection, replicas, template syntax, Docker name characters, and uniqueness. `DeploymentContext.container_name` remains a deterministic helper for synthetic one-shot containers (`psql`, `backup`, `restore`) and does not read role templates.
- `deployment_context_for(application_containers=())` builds `DeploymentContext`, which separates runtime identity from database configuration: application name, environment name, workpath, network, env file, application containers, backup path settings, and the `backup_host_path` property.

Derived properties validate lazily when accessed. Use properties for zero-argument derived values and methods for parameterized behavior. Keep effective configuration fields non-Optional when they have a cross-project default; project-required fields supplied by `deploy.toml` may use empty string, empty tuple, or `None` sentinels with `ConfigError` validation. Override configuration classes such as `ContainerDeliveryOverrideConfigAbc` deliberately use `None` to mean inherit from the top-level default.

## Command templates

`render_command_template()` safely expands project command templates. Supported placeholders are `{project}`, `{env}`, `{workpath}`, `{image}`, and `{container:<role>}`; the container placeholder expands through that role's resolved container name template and requires the role to resolve to exactly one container (multi-replica roles raise `ConfigError`). Values are shell-quoted by the kit; `${environment_variable}` and other shell parameter expansions are left intact. Unknown placeholders, unknown container roles, or multi-container role references raise `ConfigError`. Prefer templates for restart and post-deploy commands instead of manually concatenating shell fragments.

## Shared constants

`config` exports `DEFAULT_BASE_IMAGE`, `DEFAULT_PG_IMAGE`, `DEFAULT_CONTAINER_ENV_FILE`, `DEFAULT_CONTAINER_NETWORK`, `DEFAULT_CONTAINER_PLATFORM`, `DEFAULT_CONTAINER_RESTART_POLICY`, `DEFAULT_CONTAINER_NAME_TEMPLATE`, `DEFAULT_REPLICA_CONTAINER_NAME_TEMPLATE`, `validate_container_name`, and `DEFAULT_HEALTHCHECK_OPTIONS`. `docker` exports `DOCKER_PULL_CMD`, `DOCKER_BUILD_CMD`, `WATCHTOWER_DISABLE_LABEL`, `DOCKER_PS_JSON`, `DOCKER_STATS_JSON`, and `HOST_STATS_CMD`. Consumer projects import these values rather than restating them.
