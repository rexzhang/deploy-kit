# Wheel deployment

`deploy_kit.wheel` builds Python wheels, resolves local wheel artifacts, uploads them over SFTP, installs them with `pip`, and verifies the installed version. It composes the `ssh`, `execution`, and `systemd` layers.

## Configuration

Wheel settings live on the selected environment at `env.wheel`:

- `build`: `WheelBuildConfigAbc` (`dist_name`, optional `repo_dir`, optional `build_command`).
- `delivery`: `WheelDeliveryConfigAbc` (`remote_dir`, `remote_python`, optional `venv_path`, optional `pip_command`, `pip_args`, reinstall policy, uninstall failure policy, timeouts, pre/post install commands, restart/verify services).
- `dependencies`: tuple of dependency distribution names installed before the primary wheel.

`WheelConfigAbc` validates distribution names, rejects duplicates after normalization, and requires `build.dist_name` when dependencies are declared. Relative `repo_dir` values resolve against the `deploy.toml` directory. `DeployConfigAbc.wheel` returns the selected environment's wheel config.

`plan_wheels` must expand dependencies before any deploy call. Calling a lower-level wheel function with undeclared or unexpanded dependencies raises `ConfigError`; do not bypass planning in production paths.

## Planning and building

`find_wheel(dist_dir, pattern, *, dist_name=None)` scans a directory for wheel files, ignores unusable entries, filters by normalized distribution name when given, and selects the newest file by modification time with filename as tie-breaker. No match is a `ConfigError`.

`plan_wheels(config, *, repo_root, pattern="*.whl")`:

1. Determines each wheel entry and its dependency list.
2. Validates upload and install configuration for every entry before selecting files.
3. Scans the build output directory (`build.repo_dir` or `repo_root`) for one wheel per declared dependency in configured order, followed by the primary wheel.
4. Returns `WheelPlanItem` entries in installation order. It does not deduplicate entries.

`build_wheel(repo_dir, dist_name, *, command=None)` requires `pyproject.toml`, clears `build/` and `dist/`, runs the configured command or `python -m build --wheel`, and requires exactly one wheel whose normalized distribution name matches. Build/process failures raise `CommandError`; configuration or artifact mismatches use domain errors.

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
from deploy_kit.wheel import (
    build_wheel,
    deploy_wheel,
    find_wheel,
    plan_wheels,
)

artifact = build_wheel(repo_root, cfg.env.wheel.build.dist_name)
plan = plan_wheels(cfg, repo_root=repo_root)
with SshConnection(cfg.ssh_target) as conn:
    for item in plan:
        deploy_wheel(conn, item.wheel, item.config, executor=runtime.EXECUTOR)
```

For the primary artifact only, call `upload_wheel` then `deploy_remote_wheel` after planning. Keep project-specific restart hooks and service sets in deployment configuration rather than duplicating wheel sequencing code.

## Failure boundaries

`ConfigError` means configuration or artifact expectations are wrong before remote side effects. `CommandError` identifies a failed pip, shell, or service step. SSH failures propagate as `SshError`. After an interrupted install or reconnect, query `remote_version` before deciding whether to retry; do not assume a failed transport means the package was not installed.
