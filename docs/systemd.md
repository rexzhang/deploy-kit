# systemd services

`deploy_kit.systemd` provides validated unit installation, reloads, service actions, active-state checks, and pause/resume helpers. It does not decide which services an application owns; the caller supplies unit paths, service names, discovery patterns, labels, and exclusion lists.

Configuration fields from `SystemdConfigAbc` are available at `env.systemd`:

- `unit_dir`: destination directory, default `/etc/systemd/system`.
- `tmp_dir`: remote staging parent, default `/tmp`.

Both paths must be absolute, normalized, non-empty strings. Service names use a constrained systemd unit-name pattern: letters, digits, `_`, `.`, `@`, `-`, with an optional suffix after `.`.

## Installation

`SystemdUnit(name, local_path, unit_dir, tmp_dir)` describes one unit. `validate_units(units)` validates the unit name, local regular file, directory paths, and duplicate targets. It returns normalized units and never touches a remote host. An empty tuple is valid.

`install_unit(conn, unit, *, executor, sudo=False)`:

1. Validates the unit before any remote action.
2. Creates a randomly named staging directory with mode `0700` under `tmp_dir`.
3. Uploads the local unit file to the staging directory via SFTP (SFTP does not use sudo).
4. Copies the staged file to the final unit path with the requested sudo policy.
5. Attempts cleanup of the temporary file and directory even after upload/copy failures. Cleanup failures print a warning to stdout; they do not replace the original failure.

`install_units(conn, units, *, executor, sudo=False)` validates the whole batch first, installs units sequentially, then performs one `reload_units` call. A failure aborts later installs and the reload. `reload_units` runs `systemctl daemon-reload` with `sudo` and timeout forwarding.

## Service actions and checks

`SystemdAction` is a string enum: `start`, `stop`, `restart`, `enable`, `disable`, `reenable`. `service_action(conn, action, services, *, executor, sudo=False, timeout=None)` coerces the action before any side effect and runs `systemctl <action> <name>` for each service in order. Names are validated as encountered, so a later invalid name can fail after earlier actions have run; validate service names before calling if all-or-nothing preflight is required.

`require_active(conn, services, *, executor, sudo=False, timeout=None)` validates all names first, checks each service with `systemctl is-active`, and aggregates failures into one `CommandError` listing the services that are not active. It does not imply sudo; pass `sudo=True` when the deployment context requires it.

## Pausing and resuming running services

`pause_services(conn, *, executor, pattern, exclude=(), timeout=30.0, sudo=False, echo=None, label=None)` discovers matching running or activating services, queries their `LoadState`/`ActiveState`, skips inactive or failed ones, and stops active ones while confirming state changes.

Important behavior:

- `pattern` is a non-empty glob with no leading `-`, whitespace, or control characters. It is passed as an argument after `--` to `systemctl list-units`.
- `exclude` is a collection of service names, not a string. Matching excludes and duplicates are removed in discovery order.
- Unsupported states are errors before stopping any service.
- On a stop failure, already processed services are checked and state restoration is attempted before the original error propagates.
- If a stopped service cannot be confirmed inactive, it is treated as an uncertain outcome and a manual-check warning is emitted.
- `label` controls displayed names and defaults to the unit name without `.service`. `echo` receives status messages; failures in the echo callback are swallowed.
- Returns paused service names in stop order.

`resume_services(conn, services, *, executor, timeout=30.0, sudo=False, echo=None, label=None)` deduplicates services and attempts to start every one even if an earlier start fails. It confirms resulting state and emits success, failure, or manual-action messages. It never raises for start, state-query, or echo failures, so it can safely run from cleanup paths.

`services_paused(...)` is a context manager: it pauses on enter (letting pause failures propagate) and calls `resume_services` in `finally` on normal or exceptional exit. Restoration failures are reported but do not mask the primary exception.

## Example

```python
from pathlib import Path

from deploy_kit.ssh import SshConnection
from deploy_kit.systemd import (
    SystemdUnit,
    install_units,
    services_paused,
    validate_units,
)
from tools.deploy import runtime

units = validate_units(
    (
        SystemdUnit(
            name="example.service",
            local_path=Path("deploy/example.service"),
            unit_dir=cfg.env.systemd.unit_dir,
            tmp_dir=cfg.env.systemd.tmp_dir,
        ),
    )
)
with SshConnection(cfg.ssh_target) as conn:
    install_units(conn, units, executor=runtime.EXECUTOR, sudo=True)
    with services_paused(
        conn,
        executor=runtime.EXECUTOR,
        pattern="example-*.service",
        label=lambda name: name.removesuffix(".service"),
    ):
        # perform database work while dependent services are paused
        ...
```

All remote commands accept `sudo` explicitly. Installation uploads do not use sudo; remote shell commands do when requested.
