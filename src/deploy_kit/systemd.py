"""Systemd unit installation and service action primitives."""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from deploy_kit.errors import CommandError, ConfigError
from deploy_kit.execution import Executor
from deploy_kit.ssh import SshSession

__all__ = [
    "SystemdAction",
    "SystemdUnit",
    "install_unit",
    "reload_units",
    "require_active",
    "service_action",
]

_UNIT_RE = re.compile(r"^[A-Za-z0-9_.@-]+(?:\.[A-Za-z0-9_-]+)?$")


class SystemdAction(StrEnum):
    START = "start"
    STOP = "stop"
    RESTART = "restart"
    ENABLE = "enable"
    DISABLE = "disable"
    REENABLE = "reenable"


@dataclass(frozen=True, slots=True)
class SystemdUnit:
    name: str
    local_path: Path
    unit_dir: str
    tmp_dir: str


def _unit_name(value: str) -> str:
    if not _UNIT_RE.fullmatch(value):
        raise ConfigError("invalid systemd unit name")
    return value


def install_unit(
    conn: SshSession,
    unit: SystemdUnit,
    *,
    executor: Executor,
    sudo: bool = False,
) -> None:
    name = _unit_name(unit.name)
    source = Path(unit.local_path)
    if not source.is_file():
        raise ConfigError("systemd unit source file does not exist")
    temporary = f"{unit.tmp_dir.rstrip('/')}/{source.name}"
    conn.put(source, temporary, mkdir=True)
    target = f"{unit.unit_dir.rstrip('/')}/{name}"
    executor.remote(
        conn,
        f"cp -f {shlex.quote(temporary)} {shlex.quote(target)}",
        sudo=sudo,
    )


def reload_units(
    conn: SshSession,
    *,
    executor: Executor,
    sudo: bool = False,
    timeout: float | None = None,
) -> None:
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
