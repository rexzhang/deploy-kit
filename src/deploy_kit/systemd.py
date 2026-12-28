"""Systemd unit installation, service action and pause primitives.

Repository guide: https://gitea.h.rexzhang.com:55555/rex/deploy-kit/src/branch/main/docs/systemd.md
"""

from __future__ import annotations

import fnmatch
import math
import posixpath
import re
import shlex
import uuid
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath

from deploy_kit.errors import (
    CommandError,
    ConfigError,
    DeployError,
    SshAuthError,
    SshError,
    SshTimeoutError,
)
from deploy_kit.execution import Executor
from deploy_kit.ssh import SshSession

__all__ = [
    "SystemdAction",
    "SystemdUnit",
    "install_unit",
    "install_units",
    "pause_services",
    "reload_units",
    "require_active",
    "resume_services",
    "service_action",
    "services_paused",
    "validate_units",
]

_UNIT_RE = re.compile(r"^[A-Za-z0-9_.@][A-Za-z0-9_.@-]*(?:\.[A-Za-z0-9_-]+)?$")
_STAGE_NAME_PREFIX = "deploy-kit-unit-"
_STAGE_TIMEOUT_S = 30.0
_UPLOAD_TIMEOUT_S = 600.0
_CLEANUP_TIMEOUT_S = 30.0
_RUNNING_STATES = frozenset({"active", "activating", "reloading"})
_STOPPED_STATES = frozenset({"inactive", "failed"})


class SystemdAction(StrEnum):
    """Supported ``systemctl`` actions for unit services."""

    START = "start"
    STOP = "stop"
    RESTART = "restart"
    ENABLE = "enable"
    DISABLE = "disable"
    REENABLE = "reenable"


@dataclass(frozen=True, slots=True)
class SystemdUnit:
    """One unit file to install on a remote host.

    ``name`` is the unit name, ``local_path`` is an existing local file,
    ``unit_dir`` is the absolute destination directory, and ``tmp_dir`` is
    the absolute staging parent directory.
    """

    name: str
    local_path: Path
    unit_dir: str
    tmp_dir: str


def _unit_name(value: str) -> str:
    if not isinstance(value, str) or not _UNIT_RE.fullmatch(value):
        raise ConfigError("invalid systemd unit name")
    return value


def _remote_dir(value: str, field: str) -> str:
    if not isinstance(value, str) or not value or any(ord(char) < 32 for char in value):
        raise ConfigError(f"{field}: invalid remote directory")
    if not value.startswith("/"):
        raise ConfigError(f"{field}: must be an absolute POSIX path")
    if any(part in (".", "..") for part in value.split("/")):
        raise ConfigError(f"{field}: invalid remote directory")
    normalized = posixpath.normpath(value)
    if normalized == "." or not normalized.startswith("/"):
        raise ConfigError(f"{field}: invalid remote directory")
    return normalized


def validate_units(units: Sequence[SystemdUnit]) -> tuple[SystemdUnit, ...]:
    """Validate every unit locally and reject duplicate normalized targets.

    Checks unit names, existing local source files, and absolute normalized
    ``unit_dir``/``tmp_dir`` paths. Returns a tuple of normalized
    ``SystemdUnit`` values without performing remote operations. Raises
    ``ConfigError`` on the first invalid or duplicate entry; an empty
    sequence is valid.
    """
    validated: list[SystemdUnit] = []
    targets: set[str] = set()
    for unit in units:
        name = _unit_name(unit.name)
        source = Path(unit.local_path)
        if not source.is_file():
            raise ConfigError("systemd unit source file does not exist")
        unit_dir = _remote_dir(unit.unit_dir, "systemd.unit_dir")
        tmp_dir = _remote_dir(unit.tmp_dir, "systemd.tmp_dir")
        target = str(PurePosixPath(unit_dir) / name)
        if target in targets:
            raise ConfigError("duplicate systemd unit target")
        targets.add(target)
        validated.append(SystemdUnit(name, source, unit_dir, tmp_dir))
    return tuple(validated)


def _cleanup_staging(
    conn: SshSession,
    executor: Executor,
    *,
    stage_dir: str,
    remote_file: str,
) -> None:
    command = (
        f"rm -f -- {shlex.quote(remote_file)} && " f"rmdir -- {shlex.quote(stage_dir)}"
    )
    try:
        result = executor.remote(
            conn,
            command,
            timeout=_CLEANUP_TIMEOUT_S,
            check=False,
            quiet=True,
            sudo=False,
        )
    except Exception:
        print(
            "warning: systemd unit staging cleanup failed; "
            f"remote files may remain: {stage_dir}"
        )
        return
    if not result.ok:
        print(
            "warning: systemd unit staging cleanup failed; "
            f"remote files may remain: {stage_dir}"
        )


def install_unit(
    conn: SshSession,
    unit: SystemdUnit,
    *,
    executor: Executor,
    sudo: bool = False,
) -> None:
    """Install one validated systemd unit on the remote host.

    Creates a random mode-``0700`` staging directory via a checked command,
    uploads the unit over SFTP without sudo, copies it to ``unit_dir`` with
    ``sudo`` forwarding, and always attempts best-effort staging cleanup.
    Cleanup failures print a warning and do not replace the original failure.
    """
    validated = validate_units((unit,))[0]
    name = validated.name
    source = Path(validated.local_path)
    unit_dir = validated.unit_dir
    tmp_dir = validated.tmp_dir
    stage_dir = str(PurePosixPath(tmp_dir) / f"{_STAGE_NAME_PREFIX}{uuid.uuid4().hex}")
    remote_file = str(PurePosixPath(stage_dir) / source.name)
    target = str(PurePosixPath(unit_dir) / name)

    executor.remote(
        conn,
        f"mkdir -m 700 -- {shlex.quote(stage_dir)}",
        timeout=_STAGE_TIMEOUT_S,
        sudo=False,
    )
    try:
        conn.put(
            source,
            remote_file,
            mkdir=False,
            timeout=_UPLOAD_TIMEOUT_S,
        )
        executor.remote(
            conn,
            f"cp -f {shlex.quote(remote_file)} {shlex.quote(target)}",
            timeout=_STAGE_TIMEOUT_S,
            sudo=sudo,
        )
    finally:
        _cleanup_staging(
            conn,
            executor,
            stage_dir=stage_dir,
            remote_file=remote_file,
        )


def install_units(
    conn: SshSession,
    units: Sequence[SystemdUnit],
    *,
    executor: Executor,
    sudo: bool = False,
) -> None:
    """Validate and install a batch of units, then reload systemd once.

    Validation covers the whole batch before any remote call. Units are
    installed sequentially with the same ``sudo`` policy; the first failure
    aborts remaining installs and the reload. An empty batch is a no-op.
    """
    validated = validate_units(units)
    if not validated:
        return
    for unit in validated:
        install_unit(conn, unit, executor=executor, sudo=sudo)
    reload_units(conn, executor=executor, sudo=sudo)


def reload_units(
    conn: SshSession,
    *,
    executor: Executor,
    sudo: bool = False,
    timeout: float | None = None,
) -> None:
    """Run ``systemctl daemon-reload`` on the remote host.

    Forwards ``sudo`` and ``timeout`` to ``executor.remote`` and raises on a
    checked command failure.
    """
    executor.remote(conn, "systemctl daemon-reload", timeout=timeout, sudo=sudo)


def service_action(
    conn: SshSession,
    action: SystemdAction | str,
    services: Sequence[str],
    *,
    executor: Executor,
    sudo: bool = False,
    timeout: float | None = None,
) -> None:
    """Apply one systemd action to services in sequence.

    ``action`` is coerced to ``SystemdAction`` before any command runs; an
    unsupported value raises ``ConfigError``. Service names are validated as
    each command is prepared, so a later invalid name may fail after earlier
    services were acted on. ``sudo`` and ``timeout`` apply to every command.
    """
    try:
        selected = SystemdAction(action)
    except ValueError:
        raise ConfigError("invalid systemd action") from None
    for service in services:
        name = _unit_name(service)
        executor.remote(
            conn,
            f"systemctl {selected.value} {shlex.quote(name)}",
            timeout=timeout,
            sudo=sudo,
        )


def require_active(
    conn: SshSession,
    services: Sequence[str],
    *,
    executor: Executor,
    sudo: bool = False,
    timeout: float | None = None,
) -> None:
    """Require every listed service to report ``active``.

    All service names are validated before any remote command. Each service
    is queried with ``systemctl is-active`` using ``sudo`` and ``timeout``.
    If any service is inactive or the query fails, raises one ``CommandError``
    listing every failing service; otherwise returns ``None``.
    """
    names = tuple(_unit_name(service) for service in services)
    failures: list[tuple[str, str, int]] = []
    for name in names:
        command = f"systemctl is-active {shlex.quote(name)}"
        result = executor.remote(
            conn,
            command,
            timeout=timeout,
            sudo=sudo,
            check=False,
            quiet=True,
        )
        if not result.ok or result.stdout.strip() != "active":
            failures.append((name, command, result.return_code or 1))
    if failures:
        names_text = ", ".join(name for name, _, _ in failures)
        _, first_command, first_code = failures[0]
        raise CommandError(
            first_command,
            first_code,
            detail=f"services are not active: {names_text}",
        )


def _validate_timeout(timeout: float) -> float:
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(float(timeout))
        or timeout <= 0
    ):
        raise ConfigError("systemd service timeout: must be a positive number")
    return float(timeout)


def _validate_pattern(pattern: str) -> str:
    if (
        not isinstance(pattern, str)
        or not pattern
        or pattern.startswith("-")
        or any(ord(char) < 32 or char.isspace() for char in pattern)
    ):
        raise ConfigError("systemd service pattern: invalid value")
    return pattern


def _validate_exclude(exclude: Collection[str]) -> frozenset[str]:
    if isinstance(exclude, str):
        raise ConfigError("systemd service exclude: invalid value")
    validated: set[str] = set()
    for item in exclude:
        validated.add(_unit_name(item))
    return frozenset(validated)


def _validate_service_list(services: Sequence[str]) -> tuple[str, ...]:
    if isinstance(services, str):
        raise ConfigError("systemd service list: invalid value")
    seen: set[str] = set()
    ordered: list[str] = []
    for item in services:
        name = _unit_name(item)
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    return tuple(ordered)


def _display_label(service: str, label: Callable[[str], str] | None) -> str:
    if label is None:
        return service.removesuffix(".service")
    try:
        return str(label(service))
    except Exception:
        return service.removesuffix(".service")


def _emit(echo: Callable[[str], None], message: str) -> None:
    try:
        echo(message)
    except Exception:
        pass


def _ssh_failure_detail(exc: SshError) -> str:
    if isinstance(exc, SshTimeoutError):
        return "timed out"
    if isinstance(exc, SshAuthError):
        return "authentication failed"
    return "SSH failure"


def _parse_service_listing(
    stdout: str,
    *,
    pattern: str,
    exclude: frozenset[str],
    command: str,
) -> list[str]:
    if not stdout.strip():
        return []
    services: list[str] = []
    seen: set[str] = set()
    for line in stdout.splitlines():
        if not line.strip():
            continue
        fields = line.split()
        if len(fields) < 4:
            raise CommandError(command, 1, detail="unrecognized service list output")
        try:
            name = _unit_name(fields[0])
        except ConfigError:
            raise CommandError(command, 1, detail="invalid service unit name") from None
        if not name.endswith(".service"):
            continue
        if not fnmatch.fnmatchcase(name, pattern):
            continue
        if name in exclude:
            continue
        if name not in seen:
            seen.add(name)
            services.append(name)
    return services


def _discover_services(
    conn: SshSession,
    *,
    pattern: str,
    exclude: frozenset[str],
    timeout: float,
    sudo: bool,
) -> list[str]:
    command = (
        "systemctl list-units --type=service --state=running,activating "
        "--no-legend --plain --full --no-pager -- "
        f"{shlex.quote(pattern)}"
    )
    result = conn.run(command, timeout=timeout, sudo=sudo)
    if not result.ok:
        raise CommandError(
            command, result.return_code or 1, detail="failed to list services"
        )
    return _parse_service_listing(
        result.stdout,
        pattern=pattern,
        exclude=exclude,
        command=command,
    )


def _state_command(service: str) -> str:
    return (
        "systemctl show --no-pager --property=LoadState --property=ActiveState -- "
        f"{shlex.quote(service)}"
    )


def _query_state(
    conn: SshSession,
    service: str,
    *,
    timeout: float,
    sudo: bool,
) -> str:
    command = _state_command(service)
    result = conn.run(command, timeout=timeout, sudo=sudo)
    if not result.ok:
        raise CommandError(
            command,
            result.return_code or 1,
            detail="failed to query service state",
        )
    values: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            values[key.strip()] = value.strip()
    active_state = values.get("ActiveState")
    if values.get("LoadState") != "loaded" or not active_state:
        raise CommandError(command, 1, detail="unrecognized service state")
    return active_state


def _safe_query_state(
    conn: SshSession,
    service: str,
    *,
    timeout: float,
    sudo: bool,
) -> str | None:
    try:
        return _query_state(conn, service, timeout=timeout, sudo=sudo)
    except (SshError, CommandError):
        return None


def _resume_services(
    conn: SshSession,
    services: Sequence[str],
    *,
    timeout: float,
    sudo: bool,
    echoer: Callable[[str], None],
    label: Callable[[str], str] | None,
) -> None:
    for service in services:
        display = _display_label(service, label)
        command = f"systemctl start {shlex.quote(service)}"
        detail: str | None = None
        try:
            result = conn.run(command, timeout=timeout, sudo=sudo)
            if not result.ok:
                detail = f"start command failed (rc={result.return_code})"
        except SshError as exc:
            detail = f"start failed: {_ssh_failure_detail(exc)}"
        state = _safe_query_state(conn, service, timeout=timeout, sudo=sudo)
        if state == "active":
            _emit(echoer, f" restored {display} service")
            continue
        if detail is None:
            if state is None:
                detail = "failed to query service state"
            else:
                detail = "service is not active after start"
        elif state is not None:
            detail = f"{detail}; service is not active"
        _emit(
            echoer,
            f" [error] failed to restore {display} service ({detail}); "
            f"run manually: sudo systemctl start {shlex.quote(service)}",
        )


def pause_services(
    conn: SshSession,
    *,
    executor: Executor,
    pattern: str,
    exclude: Collection[str] = (),
    timeout: float = 30.0,
    sudo: bool = False,
    echo: Callable[[str], None] | None = None,
    label: Callable[[str], str] | None = None,
) -> list[str]:
    """Pause running services matching ``pattern`` and return their names.

    Discovers matching services, validates every state before stopping any,
    skips inactive/failed services, and stops active services in discovery
    order. Returns the successfully paused service names. On a stop failure
    or an uncertain state, attempts to restore services already paused and
    raises the original failure. See the repository guide for exact state and
    echo/label behavior.
    """
    del executor
    timeout = _validate_timeout(timeout)
    _validate_pattern(pattern)
    excluded = _validate_exclude(exclude)
    echoer = echo or print
    services = _discover_services(
        conn,
        pattern=pattern,
        exclude=excluded,
        timeout=timeout,
        sudo=sudo,
    )
    active: list[str] = []
    for service in services:
        state = _query_state(conn, service, timeout=timeout, sudo=sudo)
        if state in _STOPPED_STATES:
            _emit(
                echoer,
                f" {_display_label(service, label)} service is not running, skipped",
            )
            continue
        if state not in _RUNNING_STATES:
            raise CommandError(
                _state_command(service),
                1,
                detail=f"unsupported service state for {service}",
            )
        active.append(service)

    paused: list[str] = []
    for service in active:
        display = _display_label(service, label)
        stop_command = f"systemctl stop {shlex.quote(service)}"
        stop_error: DeployError | None = None
        try:
            result = conn.run(stop_command, timeout=timeout, sudo=sudo)
            if not result.ok:
                stop_error = CommandError(
                    stop_command,
                    result.return_code or 1,
                    detail="failed to stop service",
                )
        except SshError as exc:
            stop_error = exc

        if stop_error is None:
            after_state = _safe_query_state(conn, service, timeout=timeout, sudo=sudo)
            if after_state == "inactive":
                paused.append(service)
                _emit(echoer, f" paused {display} service")
                continue
            if after_state in _RUNNING_STATES:
                stop_error = CommandError(
                    stop_command,
                    1,
                    detail="service is still running after stop",
                )
            else:
                _emit(
                    echoer,
                    f" [warning] cannot confirm state of {display}; "
                    f"manual check required: systemctl status {service}",
                )
                stop_error = CommandError(
                    stop_command,
                    1,
                    detail=f"cannot confirm {service} stopped; manual check required",
                )
        else:
            after_state = _safe_query_state(conn, service, timeout=timeout, sudo=sudo)
            if after_state == "inactive":
                paused.append(service)
            elif after_state not in _RUNNING_STATES:
                _emit(
                    echoer,
                    f" [warning] cannot confirm state of {display}; "
                    f"manual check required: systemctl status {service}",
                )
            _resume_services(
                conn,
                paused,
                timeout=timeout,
                sudo=sudo,
                echoer=echoer,
                label=label,
            )
            raise stop_error

        if stop_error is not None:
            _resume_services(
                conn,
                paused,
                timeout=timeout,
                sudo=sudo,
                echoer=echoer,
                label=label,
            )
            raise stop_error
    return paused


def resume_services(
    conn: SshSession,
    services: Sequence[str],
    *,
    executor: Executor,
    timeout: float = 30.0,
    sudo: bool = False,
    echo: Callable[[str], None] | None = None,
    label: Callable[[str], str] | None = None,
) -> None:
    """Restore paused services; failures warn but never raise.

    Service names are validated and deduplicated before starting. Every
    service is attempted even after an earlier failure, and resulting state
    is checked. Start, state-query, and echo failures are reported through
    ``echo`` rather than raised, so this is safe to call from cleanup paths.
    """
    del executor
    timeout = _validate_timeout(timeout)
    names = _validate_service_list(services)
    _resume_services(
        conn,
        names,
        timeout=timeout,
        sudo=sudo,
        echoer=echo or print,
        label=label,
    )


@contextmanager
def services_paused(
    conn: SshSession,
    *,
    executor: Executor,
    pattern: str,
    exclude: Collection[str] = (),
    timeout: float = 30.0,
    sudo: bool = False,
    echo: Callable[[str], None] | None = None,
    label: Callable[[str], str] | None = None,
) -> Iterator[None]:
    """Pause matching services for the context window and restore on exit.

    Pause failures raised on entry propagate. On normal or exceptional exit,
    all successfully paused services are restored using the non-raising
    resume behavior; restoration failures are reported without masking the
    primary exception.
    """
    timeout = _validate_timeout(timeout)
    paused = pause_services(
        conn,
        executor=executor,
        pattern=pattern,
        exclude=exclude,
        timeout=timeout,
        sudo=sudo,
        echo=echo,
        label=label,
    )
    try:
        yield
    finally:
        _resume_services(
            conn,
            paused,
            timeout=timeout,
            sudo=sudo,
            echoer=echo or print,
            label=label,
        )
