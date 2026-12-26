"""Tests for systemd unit and service primitives."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from deploy_kit.errors import CommandError, ConfigError
from deploy_kit.execution import CommandExecutor
from deploy_kit.ssh import RunResult
from deploy_kit.systemd import (
    SystemdAction,
    SystemdUnit,
    install_unit,
    reload_units,
    require_active,
    service_action,
)
from tests.fakes import RecordingSession

UNIT_NAME = "demo.service"
SERVICE = "demo"
SECOND_SERVICE = "worker"
THIRD_SERVICE = "scheduler"
UNIT_DIR = "/etc/systemd/system"
TMP_DIR = "/tmp/deploy"
TIMEOUT = 45.0
ACTIVE = "active"
INACTIVE = "inactive"
FAILED = "failed"
INVALID_ACTION = "enable-now"


class FakeSsh(RecordingSession):
    def __init__(self, responses: Sequence[RunResult]) -> None:
        super().__init__(responses)


def test_install_unit_uploads_and_copies_with_sudo(
    tmp_path: Path,
) -> None:
    source = tmp_path / UNIT_NAME
    source.write_text("[Unit]\n", encoding="utf-8")
    ssh = FakeSsh([RunResult(0, "", "")])
    unit = SystemdUnit(UNIT_NAME, source, UNIT_DIR, TMP_DIR)
    install_unit(
        ssh,
        unit,
        executor=CommandExecutor(tmp_path),
        sudo=True,
    )
    assert ssh.puts == [(source, f"{TMP_DIR}/{UNIT_NAME}", True, None)]
    assert ssh.runs == [
        (
            f"cp -f {TMP_DIR}/{UNIT_NAME} {UNIT_DIR}/{UNIT_NAME}",
            30.0,
            True,
        )
    ]


def test_reload_and_service_actions_validate_and_forward_settings(
    tmp_path: Path,
) -> None:
    ssh = FakeSsh([RunResult(0, "", ""), RunResult(0, "", ""), RunResult(0, "", "")])
    executor = CommandExecutor(tmp_path)
    reload_units(
        ssh,
        executor=executor,
        sudo=True,
        timeout=TIMEOUT,
    )
    service_action(
        ssh,
        SystemdAction.RESTART,
        (SERVICE, SECOND_SERVICE),
        executor=executor,
        sudo=True,
        timeout=TIMEOUT,
    )
    assert [call[0] for call in ssh.runs] == [
        "systemctl daemon-reload",
        f"systemctl restart {SERVICE}",
        f"systemctl restart {SECOND_SERVICE}",
    ]
    assert all(call[1] == TIMEOUT and call[2] for call in ssh.runs)

    before = len(ssh.runs)
    with pytest.raises(ConfigError, match="invalid systemd action"):
        service_action(
            ssh,
            INVALID_ACTION,
            (SERVICE,),
            executor=executor,
        )
    assert len(ssh.runs) == before


def test_require_active_checks_all_services_without_sudo(
    tmp_path: Path,
) -> None:
    ssh = FakeSsh(
        [
            RunResult(0, f"{INACTIVE}\n", ""),
            RunResult(3, f"{FAILED}\n", ""),
            RunResult(0, f"{ACTIVE}\n", ""),
        ]
    )
    with pytest.raises(CommandError) as caught:
        require_active(
            ssh,
            (SERVICE, SECOND_SERVICE, THIRD_SERVICE),
            executor=CommandExecutor(tmp_path),
            timeout=TIMEOUT,
        )
    assert len(ssh.runs) == 3
    assert all(call[1] == TIMEOUT and not call[2] for call in ssh.runs)
    message = str(caught.value)
    assert SERVICE in message and SECOND_SERVICE in message
    assert THIRD_SERVICE not in message


def test_require_active_passes_when_all_active(tmp_path: Path) -> None:
    ssh = FakeSsh(
        [
            RunResult(0, f"{ACTIVE}\n", ""),
            RunResult(0, f"{ACTIVE}\n", ""),
        ]
    )
    require_active(
        ssh,
        (SERVICE, SECOND_SERVICE),
        executor=CommandExecutor(tmp_path),
    )
    assert len(ssh.runs) == 2
