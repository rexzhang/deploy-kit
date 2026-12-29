# Wheel deployment

`deploy_kit.wheel` builds Python wheels, resolves local wheel artifacts, plans multi-package deployments, uploads them over SFTP, installs them with `pip`, and verifies the installed version. It composes the `ssh`, `execution`, and `systemd` layers.

## Configuration

Wheel settings live on the selected environment at `env.wheel`:

- `delivery`: `WheelDeliveryConfigAbc` environment-level defaults (`remote_dir`, `remote_python`, optional `venv_path`, optional `pip_command`, `pip_args`, reinstall policy, uninstall failure policy, timeouts, pre/post install commands, restart/verify services).
- `packages`: ordered mapping from package key to `WheelPackageConfigAbc` under `env.<env>.wheel.packages.<name>`:
  - `build`: `WheelBuildConfigAbc` (`dist_name`, optional `repo_dir`, optional `build_command`). Relative `repo_dir` values resolve against the `deploy.toml` directory.
  - `delivery`: `WheelDeliveryOverrideConfigAbc`. Every field is optional; `None` inherits the environment-level `wheel.delivery` value, and explicit empty strings or empty tuples are effective overrides.
  - `dependencies`: sibling package keys in the same environment that are installed before this package.
  - `deploy_by_default`: included in the default selection when `true` (the default).

`WheelPackagesConfigAbc.validate(path="wheel")` validates package keys (non-empty, no whitespace or comma), required valid `build.dist_name` values, dependency format, dependency references, and dependency cycles. `EnvConfigAbc.validate()` calls it with the `env.<env>.wheel` path prefix. An empty `packages` mapping means the environment does not use wheel deployment; wheel selection helpers raise `ConfigError` when no package is deployable.

`DeployConfigAbc.wheel` returns the selected environment's `WheelPackagesConfigAbc`. Environment defaults are merged with package overrides field by field using `is not None` checks; hooks fields are overridden, not concatenated.

```toml
[env.prd.wheel.delivery]
remote_dir = "/tmp/deploy"
pip_args = ["--break-system-packages"]

[env.prd.wheel.packages.api.build]
dist_name = "example-api"
repo_dir = "."

[env.prd.wheel.packages.api.delivery]
post_install_commands = ["example-admin install"]
verify_services = ["example-api"]

[env.prd.wheel.packages.worker]
dependencies = ["api"]

[env.prd.wheel.packages.worker.build]
dist_name = "example-worker"
repo_dir = "../example-worker"
```

## Selection and resolution

`parse_wheel_packages(spec, config)` parses a comma-separated CLI selection with the same whitespace handling as `parse_roles()`. A blank spec returns `None`, and unknown names raise `ConfigError` listing the configured package keys.

`select_wheel_packages(config, packages=None)` returns dependency-ordered package keys:

1. `packages=None` or an empty sequence selects every `deploy_by_default` package in declaration order.
2. An explicit selection rejects empty, duplicate, or unknown package keys and may include `deploy_by_default=False` packages.
3. Sibling dependencies are expanded depth-first in declared order before their dependents. A depended-on package is included regardless of its `deploy_by_default` value.
4. Unknown dependencies, self references, and cycles raise `ConfigError`.
5. Selected packages whose normalized `build.dist_name` values collide raise `ConfigError`.

`resolve_wheel_config(config, name)` returns the merged `WheelConfigAbc` for one package key. `resolve_wheel_packages(config, packages=None)` returns `(package_name, WheelConfigAbc)` pairs in installation order after selection and validation. Consumers use these helpers instead of duplicating selection, merge, or ordering logic.

## Planning and building

`find_wheel(dist_dir, pattern, *, dist_name=None)` scans a directory for wheel files, ignores unusable entries, filters by normalized distribution name when given, and selects the newest file by modification time with filename as tie-breaker. No match is a `ConfigError`.

`plan_wheels(config: WheelPackagesConfigAbc, *, repo_root, packages=None, pattern="*.whl")`:

1. Resolves the default or explicit selection with `resolve_wheel_packages()` and dependency ordering.
2. Validates upload and install configuration for every selected package before selecting any file.
3. Scans `(build.repo_dir or repo_root) / "dist"` for one matching wheel per package in installation order.
4. Returns `WheelPlanItem(package=..., config=..., wheel=...)` entries. `package` is the declared package key and `config` is the resolved `WheelConfigAbc`.

All local validation and wheel selection complete before any remote side effect. Lower-level build, upload, install, and version functions accept the resolved `WheelConfigAbc` returned in plan items or by `resolve_wheel_packages()`.

`build_wheel(repo_dir, dist_name, *, command=None)` requires `pyproject.toml`, clears `build/` and `dist/`, runs the configured command or `python -m build --wheel`, and requires exactly one wheel whose normalized distribution name matches. Build/process failures raise `CommandError`; configuration or artifact mismatches use domain errors. Build each package by iterating `resolve_wheel_packages()`.

## Upload and installation

`upload_wheel(conn, wheel, config, *, executor, staging_id=None)` validates configuration and the local wheel name, then uploads via SFTP to a staging subdirectory under `remote_dir`. It does not use sudo. `staging_id` defaults to a random UUID and rejects path separators or whitespace.

`deploy_remote_wheel(conn, uploaded, config, *, executor, sudo=False)` performs the ordered remote sequence:

1. Run pre-install commands.
2. Query the installed version.
3. Uninstall conditionally according to `reinstall`:
   - `never`: never uninstall.
   - `always`: uninstall when the package is currently installed.
   - `same_version`: uninstall only when the currently installed version equals the uploaded version.
4. Run `pip install -U` with the configured pip arguments and staged wheel path.
5. Run post-install commands.
6. Restart configured systemd services.
7. Verify configured services are active.
8. Re-query the version and require it to equal the uploaded wheel's version.

With `uninstall_failure=abort`, an uninstall failure aborts. With `warn`, the function re-queries the installed version and still fails if the package remains installed, raising a `CommandError` or SSH failure if the query itself fails. Installation is always checked regardless of uninstall policy.

`deploy_wheel(conn, wheel, config, *, executor, sudo=False)` validates upload and install configuration before any upload, uploads with a fresh staging ID, and calls `deploy_remote_wheel`. It returns the verified version.

Every remote command in version checks, uninstall/install, hooks, restart, and service verification receives the `sudo` flag; SFTP uploads do not. The value of `sudo` is supplied by the project call site, often derived from `EnvSshConfigAbc.use_sudo`.

`remote_version(conn, config, *, executor, sudo=False)` returns the stripped `Version:` value from `pip show`, or `""` only for the exact pip "not found" signature. Unexpected failures are command errors, not empty versions.

## Timeouts and pip selection

Command timeouts come from `delivery.command_timeout` for hooks/restarts/queries and `delivery.pip_timeout` for pip operations; uploads use `delivery.upload_timeout`. `pip_command` overrides interpreter-based execution when provided. Otherwise `venv_path` selects `<venv>/bin/python -m pip`; if neither is set, `remote_python -m pip` is used. Invalid pip command shapes or blank values are configuration errors.

## Typical flow

```python
from deploy_kit.config import parse_wheel_packages, resolve_wheel_packages
from deploy_kit.ssh import SshConnection
from deploy_kit.wheel import build_wheel, deploy_wheel, plan_wheels

names = parse_wheel_packages(package_spec, cfg.wheel)
for _, package_config in resolve_wheel_packages(cfg.wheel, names):
    build = package_config.build
    build_wheel(
        build.repo_dir or repo_root,
        build.dist_name,
        command=build.build_command,
    )

plan = plan_wheels(cfg.wheel, repo_root=repo_root, packages=names)
with SshConnection(cfg.ssh_target) as conn:
    for item in plan:
        deploy_wheel(
            conn,
            item.wheel,
            item.config,
            executor=runtime.EXECUTOR,
            sudo=cfg.env.ssh.use_sudo,
        )
```

For one package only, call `upload_wheel` then `deploy_remote_wheel` with its resolved configuration after planning. Keep project-specific restart hooks and service sets in package delivery configuration rather than duplicating wheel sequencing code.

## Failure boundaries

`ConfigError` means configuration or artifact expectations are wrong before remote side effects. `CommandError` identifies a failed pip, shell, or service step. SSH failures propagate as `SshError`. After an interrupted install or reconnect, query `remote_version` before deciding whether to retry; do not assume a failed transport means the package was not installed.
