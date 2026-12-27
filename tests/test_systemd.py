"""Tests for systemd unit, service action and pause primitives."""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

import pytest

from deploy_kit.errors import CommandError, ConfigError, SshError, SshTimeoutError
from deploy_kit.execution import CommandExecutor
from deploy_kit.ssh import RunResult
from deploy_kit.systemd import (
    SystemdAction,
    SystemdUnit,
    install_unit,
    install_units,
    pause_services,
    reload_units,
    require_active,
    resume_services,
    service_action,
    services_paused,
    validate_units,
)
from tests.fakes import RecordingSession

UNIT_NAME = "demo.service"
SECOND_UNIT_NAME = "worker.service"
SECOND_SERVICE = "worker"
THIRD_SERVICE = "scheduler"
UNIT_DIR = "/etc/systemd/system"
TMP_DIR = "/tmp/deploy"
TIMEOUT = 45.0
STAGE_TIMEOUT = 30.0
UPLOAD_TIMEOUT = 600.0
CLEANUP_TIMEOUT = 30.0
ACTIVE = "active"
INACTIVE = "inactive"
FAILED = "failed"
INVALID_ACTION = "enable-now"
PATTERN = "demo-*.service"
SERVICE_A = "demo-a.service"
SERVICE_B = "demo-b.service"
EXCLUDED_SERVICE = "demo-excluded.service"
OTHER_SERVICE = "other.service"
STAGE_DIR_RE = re.compile(r"^/tmp/deploy/deploy-kit-unit-[0-9a-f]{32}$")


class FakeSsh(RecordingSession):
    def __init__(self, responses: Sequence[RunResult | BaseException] = ()) -> None:
        super().__init__(responses)


class PutFailSsh(FakeSsh):
    def put(
        self,
        local_path: Path,
        remote_path: str,
        *,
        mkdir: bool = False,
        timeout: float | None = None,
    ) -> None:
        self.puts.append((local_path, remote_path, mkdir, timeout))
        raise SshError("upload failed")


def _ok(stdout: str = "") -> RunResult:
    return RunResult(0, stdout, "")


def _state(active_state: str, load_state: str = "loaded") -> RunResult:
    return _ok(f"LoadState={load_state}\nActiveState={active_state}\n")


def _listing(*services: str) -> RunResult:
    return _ok("".join(f"{service} loaded active running\n" for service in services))


def _show_command(service: str) -> str:
    return (
        "systemctl show --no-pager --property=LoadState --property=ActiveState -- "
        f"{service}"
    )


def _list_command() -> str:
    return (
        "systemctl list-units --type=service --state=running,activating "
        "--no-legend --plain --full --no-pager -- 'demo-*.service'"
    )


def _mkunit(
    tmp_path: Path,
    name: str = UNIT_NAME,
    *,
    source_name: str | None = None,
    unit_dir: str = UNIT_DIR,
    tmp_dir: str = TMP_DIR,
) -> SystemdUnit:
    folder = tmp_path / name.replace(".", "_")
    folder.mkdir(parents=True, exist_ok=True)
    source = folder / (source_name or name)
    source.write_text("[Unit]\n", encoding="utf-8")
    return SystemdUnit(name, source, unit_dir, tmp_dir)


def test_validate_units_rejects_invalid_local_and_remote_inputs(
    tmp_path: Path,
) -> None:
    valid = _mkunit(tmp_path)
    assert validate_units((valid,)) == (valid,)
    assert validate_units(()) == ()

    cases = (
        SystemdUnit("-bad.service", valid.local_path, UNIT_DIR, TMP_DIR),
        SystemdUnit("bad name.service", valid.local_path, UNIT_DIR, TMP_DIR),
        SystemdUnit(UNIT_NAME, tmp_path / "missing.service", UNIT_DIR, TMP_DIR),
        SystemdUnit(UNIT_NAME, tmp_path, UNIT_DIR, TMP_DIR),
        SystemdUnit(UNIT_NAME, valid.local_path, "relative", TMP_DIR),
        SystemdUnit(UNIT_NAME, valid.local_path, "/tmp/../etc", TMP_DIR),
        SystemdUnit(UNIT_NAME, valid.local_path, UNIT_DIR, ""),
    )
    for unit in cases:
        with pytest.raises(ConfigError):
            validate_units((unit,))

    duplicate = _mkunit(tmp_path, UNIT_NAME, unit_dir=f"{UNIT_DIR}/")
    with pytest.raises(ConfigError, match="duplicate"):
        validate_units((valid, duplicate))

    ssh = FakeSsh()
    executor = CommandExecutor(tmp_path)
    with pytest.raises(ConfigError, match="source file"):
        install_units(
            ssh,
            (
                valid,
                SystemdUnit(
                    SECOND_UNIT_NAME,
                    tmp_path / "missing.service",
                    UNIT_DIR,
                    TMP_DIR,
                ),
            ),
            executor=executor,
        )
    assert ssh.runs == []
    assert ssh.puts == []
    install_units(ssh, (), executor=executor)
    assert ssh.runs == []
    assert ssh.puts == []


def test_install_unit_stages_privately_and_cleans(
    tmp_path: Path,
) -> None:
    unit = _mkunit(tmp_path)
    ssh = FakeSsh()
    install_unit(
        ssh,
        unit,
        executor=CommandExecutor(tmp_path),
        sudo=True,
    )
    assert len(ssh.puts) == 1
    source, remote_file, mkdir, timeout = ssh.puts[0]
    assert source == unit.local_path
    assert mkdir is False
    assert timeout == UPLOAD_TIMEOUT
    stage_path = Path(remote_file).parent
    assert STAGE_DIR_RE.fullmatch(str(stage_path))
    assert remote_file == f"{stage_path}/{unit.local_path.name}"
    assert ssh.runs == [
        (
            f"mkdir -m 700 -- {stage_path}",
            STAGE_TIMEOUT,
            False,
        ),
        (
            f"cp -f {remote_file} {UNIT_DIR}/{UNIT_NAME}",
            STAGE_TIMEOUT,
            True,
        ),
        (
            f"rm -f -- {remote_file} && rmdir -- {stage_path}",
            CLEANUP_TIMEOUT,
            False,
        ),
    ]


def test_install_unit_cleans_on_failure_and_keeps_original_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    unit = _mkunit(tmp_path)
    executor = CommandExecutor(tmp_path)
    ssh = FakeSsh([_ok(), RunResult(1, "", "copy failed"), _ok()])
    with pytest.raises(CommandError):
        install_unit(ssh, unit, executor=executor, sudo=True)
    assert len(ssh.puts) == 1
    assert len(ssh.runs) == 3
    assert ssh.runs[-1][0].startswith("rm -f -- ")

    ssh_cleanup_fail = FakeSsh(
        [_ok(), RunResult(1, "", "copy failed"), RunResult(1, "", "rm failed")]
    )
    with pytest.raises(CommandError) as caught:
        install_unit(ssh_cleanup_fail, unit, executor=executor, sudo=True)
    output = capsys.readouterr().out
    assert "systemd unit staging cleanup failed" in output
    assert "copy failed" not in str(caught.value)
    assert len(ssh_cleanup_fail.runs) == 3

    ssh_mkdir_fail = FakeSsh([RunResult(1, "", "exists")])
    with pytest.raises(CommandError):
        install_unit(ssh_mkdir_fail, unit, executor=executor, sudo=True)
    assert ssh_mkdir_fail.puts == []
    assert len(ssh_mkdir_fail.runs) == 1

    ssh_put_fail = PutFailSsh()
    with pytest.raises(SshError, match="upload failed"):
        install_unit(ssh_put_fail, unit, executor=executor, sudo=True)
    assert len(ssh_put_fail.puts) == 1
    assert len(ssh_put_fail.runs) == 2
    assert ssh_put_fail.runs[-1][0].startswith("rm -f -- ")


def test_install_units_batches_validates_first_and_reloads_once(
    tmp_path: Path,
) -> None:
    first = _mkunit(tmp_path, UNIT_NAME, source_name="same.service")
    second = _mkunit(tmp_path, SECOND_UNIT_NAME, source_name="same.service")
    ssh = FakeSsh()
    executor = CommandExecutor(tmp_path)
    install_units(ssh, (first, second), executor=executor, sudo=True)

    assert len(ssh.puts) == 2
    first_stage = Path(ssh.puts[0][1]).parent
    second_stage = Path(ssh.puts[1][1]).parent
    assert first_stage != second_stage
    assert STAGE_DIR_RE.fullmatch(str(first_stage))
    assert STAGE_DIR_RE.fullmatch(str(second_stage))
    commands = [command for command, _, _ in ssh.runs]
    assert commands[-1] == "systemctl daemon-reload"
    assert ssh.runs[-1][2] is True
    assert commands[1].startswith("cp -f ")
    assert commands[4].startswith("cp -f ")
    assert commands[0].startswith("mkdir -m 700 -- ")
    assert commands[2].startswith("rm -f -- ")
    assert commands[3].startswith("mkdir -m 700 -- ")
    assert commands[5].startswith("rm -f -- ")
    assert sum("daemon-reload" in command for command in commands) == 1
    assert all(call[2] is True for call in ssh.runs if call[0].startswith("cp -f "))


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
        (SERVICE_A, SECOND_SERVICE),
        executor=executor,
        sudo=True,
        timeout=TIMEOUT,
    )
    assert [call[0] for call in ssh.runs] == [
        "systemctl daemon-reload",
        f"systemctl restart {SERVICE_A}",
        f"systemctl restart {SECOND_SERVICE}",
    ]
    assert all(call[1] == TIMEOUT and call[2] for call in ssh.runs)

    before = len(ssh.runs)
    with pytest.raises(ConfigError, match="invalid systemd action"):
        service_action(
            ssh,
            INVALID_ACTION,
            (SERVICE_A,),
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
            (SERVICE_A, SECOND_SERVICE, THIRD_SERVICE),
            executor=CommandExecutor(tmp_path),
            timeout=TIMEOUT,
        )
    assert len(ssh.runs) == 3
    assert all(call[1] == TIMEOUT and not call[2] for call in ssh.runs)
    message = str(caught.value)
    assert SERVICE_A in message and SECOND_SERVICE in message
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
        (SERVICE_A, SECOND_SERVICE),
        executor=CommandExecutor(tmp_path),
    )
    assert len(ssh.runs) == 2


def test_pause_services_discovers_filters_and_returns_paused(
    tmp_path: Path,
) -> None:
    ssh = FakeSsh(
        [
            _listing(SERVICE_A, SERVICE_B, EXCLUDED_SERVICE, OTHER_SERVICE),
            _state(ACTIVE),
            _state(ACTIVE),
            _ok(),
            _state(INACTIVE),
            _ok(),
            _state(INACTIVE),
        ]
    )
    messages: list[str] = []
    paused = pause_services(
        ssh,
        executor=CommandExecutor(tmp_path),
        pattern=PATTERN,
        exclude=(EXCLUDED_SERVICE,),
        timeout=TIMEOUT,
        sudo=True,
        echo=messages.append,
        label=lambda name: name.removeprefix("demo-").removesuffix(".service"),
    )
    assert paused == [SERVICE_A, SERVICE_B]
    assert [call[0] for call in ssh.runs] == [
        _list_command(),
        _show_command(SERVICE_A),
        _show_command(SERVICE_B),
        f"systemctl stop {SERVICE_A}",
        _show_command(SERVICE_A),
        f"systemctl stop {SERVICE_B}",
        _show_command(SERVICE_B),
    ]
    assert all(call[1] == TIMEOUT and call[2] for call in ssh.runs)
    assert any("paused a" in message for message in messages)
    assert any("paused b" in message for message in messages)


def test_pause_services_skips_inactive_and_empty_listing(
    tmp_path: Path,
) -> None:
    ssh = FakeSsh(
        [
            _listing(SERVICE_A, SERVICE_B, SERVICE_A),
            _state(INACTIVE),
            _state(ACTIVE),
            _ok(),
            _state(INACTIVE),
        ]
    )
    messages: list[str] = []
    paused = pause_services(
        ssh,
        executor=CommandExecutor(tmp_path),
        pattern=PATTERN,
        echo=messages.append,
    )
    assert paused == [SERVICE_B]
    assert [call[0] for call in ssh.runs] == [
        _list_command(),
        _show_command(SERVICE_A),
        _show_command(SERVICE_B),
        f"systemctl stop {SERVICE_B}",
        _show_command(SERVICE_B),
    ]
    assert any("not running" in message for message in messages)

    empty = FakeSsh([_ok("\n")])
    assert (
        pause_services(
            empty,
            executor=CommandExecutor(tmp_path),
            pattern=PATTERN,
        )
        == []
    )
    assert [call[0] for call in empty.runs] == [_list_command()]


def test_pause_services_validates_before_any_remote_side_effect(
    tmp_path: Path,
) -> None:
    executor = CommandExecutor(tmp_path)
    for kwargs in (
        {"pattern": ""},
        {"pattern": "-bad"},
        {"pattern": "bad pattern"},
        {"pattern": "bad\npattern"},
        {"pattern": PATTERN, "exclude": ("-bad.service",)},
        {"pattern": PATTERN, "exclude": ("bad name",)},
        {"pattern": PATTERN, "timeout": 0.0},
        {"pattern": PATTERN, "timeout": False},
    ):
        ssh = FakeSsh()
        with pytest.raises(ConfigError):
            pause_services(ssh, executor=executor, **kwargs)  # type: ignore[arg-type]
        assert ssh.runs == []

    malformed = FakeSsh([_ok("garbage\n")])
    with pytest.raises(CommandError, match="unrecognized service list output"):
        pause_services(malformed, executor=executor, pattern=PATTERN)
    assert len(malformed.runs) == 1

    invalid_name = FakeSsh([_ok("-demo.service loaded active running\n")])
    with pytest.raises(CommandError, match="invalid service unit name"):
        pause_services(invalid_name, executor=executor, pattern=PATTERN)
    assert len(invalid_name.runs) == 1

    failed_list = FakeSsh([RunResult(1, "", "raw secret")])
    with pytest.raises(CommandError) as caught:
        pause_services(failed_list, executor=executor, pattern=PATTERN)
    assert "raw secret" not in str(caught.value)
    assert len(failed_list.runs) == 1

    unknown_state = FakeSsh(
        [
            _listing(SERVICE_A),
            _state(INACTIVE, load_state="not-found"),
        ]
    )
    with pytest.raises(CommandError, match="unrecognized service state"):
        pause_services(unknown_state, executor=executor, pattern=PATTERN)
    assert all("stop" not in call[0] for call in unknown_state.runs)

    unsupported = FakeSsh(
        [
            _listing(SERVICE_A, SERVICE_B),
            _state(ACTIVE),
            _state("deactivating"),
        ]
    )
    with pytest.raises(CommandError, match="unsupported service state"):
        pause_services(unsupported, executor=executor, pattern=PATTERN)
    assert all("stop" not in call[0] for call in unsupported.runs)


def test_pause_services_restores_previous_on_stop_failure(
    tmp_path: Path,
) -> None:
    ssh = FakeSsh(
        [
            _listing(SERVICE_A, SERVICE_B),
            _state(ACTIVE),
            _state(ACTIVE),
            _ok(),
            _state(INACTIVE),
            RunResult(1, "", "stop failed"),
            _state(ACTIVE),
            _ok(),
            _state(ACTIVE),
        ]
    )
    messages: list[str] = []
    with pytest.raises(CommandError, match="failed to stop service"):
        pause_services(
            ssh,
            executor=CommandExecutor(tmp_path),
            pattern=PATTERN,
            echo=messages.append,
            label=lambda name: name.removesuffix(".service"),
        )
    commands = [call[0] for call in ssh.runs]
    assert commands == [
        _list_command(),
        _show_command(SERVICE_A),
        _show_command(SERVICE_B),
        f"systemctl stop {SERVICE_A}",
        _show_command(SERVICE_A),
        f"systemctl stop {SERVICE_B}",
        _show_command(SERVICE_B),
        f"systemctl start {SERVICE_A}",
        _show_command(SERVICE_A),
    ]
    assert any("restored demo-a" in message for message in messages)


def test_pause_services_stop_timeout_confirmed_stopped_is_restored(
    tmp_path: Path,
) -> None:
    ssh = FakeSsh(
        [
            _listing(SERVICE_A, SERVICE_B),
            _state(ACTIVE),
            _state(ACTIVE),
            _ok(),
            _state(INACTIVE),
            SshTimeoutError(TIMEOUT),
            _state(INACTIVE),
            _ok(),
            _state(ACTIVE),
            _ok(),
            _state(ACTIVE),
        ]
    )
    with pytest.raises(SshTimeoutError):
        pause_services(
            ssh,
            executor=CommandExecutor(tmp_path),
            pattern=PATTERN,
            timeout=TIMEOUT,
        )
    commands = [call[0] for call in ssh.runs]
    assert f"systemctl start {SERVICE_A}" in commands
    assert f"systemctl start {SERVICE_B}" in commands
    assert commands[-1] == _show_command(SERVICE_B)


def test_pause_services_stop_timeout_unknown_state_requires_manual_check(
    tmp_path: Path,
) -> None:
    ssh = FakeSsh(
        [
            _listing(SERVICE_A, SERVICE_B),
            _state(ACTIVE),
            _state(ACTIVE),
            _ok(),
            _state(INACTIVE),
            SshTimeoutError(TIMEOUT),
            SshError("connection lost"),
            _ok(),
            _state(ACTIVE),
        ]
    )
    messages: list[str] = []
    with pytest.raises(SshTimeoutError):
        pause_services(
            ssh,
            executor=CommandExecutor(tmp_path),
            pattern=PATTERN,
            echo=messages.append,
        )
    commands = [call[0] for call in ssh.runs]
    assert f"systemctl start {SERVICE_A}" in commands
    assert f"systemctl start {SERVICE_B}" not in commands
    assert any(
        SERVICE_B in message and "manual check" in message for message in messages
    )


def test_pause_services_stop_nonzero_but_inactive_is_restored(
    tmp_path: Path,
) -> None:
    ssh = FakeSsh(
        [
            _listing(SERVICE_A, SERVICE_B),
            _state(ACTIVE),
            _state(ACTIVE),
            _ok(),
            _state(INACTIVE),
            RunResult(1, "", "failed"),
            _state(INACTIVE),
            _ok(),
            _state(ACTIVE),
            _ok(),
            _state(ACTIVE),
        ]
    )
    with pytest.raises(CommandError, match="failed to stop service"):
        pause_services(
            ssh,
            executor=CommandExecutor(tmp_path),
            pattern=PATTERN,
        )
    commands = [call[0] for call in ssh.runs]
    assert f"systemctl start {SERVICE_A}" in commands
    assert f"systemctl start {SERVICE_B}" in commands


def test_resume_services_warns_and_continues_on_failures(
    tmp_path: Path,
) -> None:
    ssh = FakeSsh(
        [
            SshTimeoutError(TIMEOUT),
            _state(INACTIVE),
            _ok(),
            _state(ACTIVE),
        ]
    )
    messages: list[str] = []
    resume_services(
        ssh,
        (SERVICE_A, SERVICE_A, SERVICE_B),
        executor=CommandExecutor(tmp_path),
        timeout=TIMEOUT,
        sudo=True,
        echo=messages.append,
    )
    assert [call[0] for call in ssh.runs] == [
        f"systemctl start {SERVICE_A}",
        _show_command(SERVICE_A),
        f"systemctl start {SERVICE_B}",
        _show_command(SERVICE_B),
    ]
    assert all(call[1] == TIMEOUT and call[2] for call in ssh.runs)
    assert any("failed to restore demo-a" in message for message in messages)
    assert any("restored demo-b" in message for message in messages)


def test_resume_services_accepts_active_after_nonzero_start(
    tmp_path: Path,
) -> None:
    ssh = FakeSsh([RunResult(1, "", "already active"), _state(ACTIVE)])
    messages: list[str] = []
    resume_services(
        ssh,
        (SERVICE_A,),
        executor=CommandExecutor(tmp_path),
        echo=messages.append,
    )
    assert any("restored demo-a" in message for message in messages)
    assert not any("failed to restore" in message for message in messages)


def test_resume_services_echo_errors_do_not_stop_remaining_restore(
    tmp_path: Path,
) -> None:
    ssh = FakeSsh(
        [
            _ok(),
            _state(ACTIVE),
            _ok(),
            _state(ACTIVE),
        ]
    )
    calls: list[str] = []

    def broken_echo(message: str) -> None:
        calls.append(message)
        raise RuntimeError("terminal closed")

    resume_services(
        ssh,
        (SERVICE_A, SERVICE_B),
        executor=CommandExecutor(tmp_path),
        echo=broken_echo,
    )
    assert len(ssh.runs) == 4
    assert any("demo-a" in message for message in calls)
    assert any("demo-b" in message for message in calls)

    bad = FakeSsh()
    with pytest.raises(ConfigError):
        resume_services(bad, ("bad name",), executor=CommandExecutor(tmp_path))
    assert bad.runs == []


def test_services_paused_restores_on_normal_and_exception(
    tmp_path: Path,
) -> None:
    responses = [
        _listing(SERVICE_A),
        _state(ACTIVE),
        _ok(),
        _state(INACTIVE),
        _ok(),
        _state(ACTIVE),
    ]
    ssh = FakeSsh(list(responses))
    order: list[str] = []
    with services_paused(
        ssh,
        executor=CommandExecutor(tmp_path),
        pattern=PATTERN,
        echo=lambda message: order.append(f"echo:{message}"),
    ):
        order.append("body")
    assert "body" in order
    runs = [call[0] for call in ssh.runs]
    assert runs[2] == f"systemctl stop {SERVICE_A}"
    assert runs[4] == f"systemctl start {SERVICE_A}"
    assert order.index("body") < len(order)

    failing = FakeSsh(
        [
            _listing(SERVICE_A),
            _state(ACTIVE),
            _ok(),
            _state(INACTIVE),
            _ok(),
            _state(INACTIVE),
        ]
    )
    messages: list[str] = []
    with pytest.raises(ValueError, match="body failure"):
        with services_paused(
            failing,
            executor=CommandExecutor(tmp_path),
            pattern=PATTERN,
            echo=messages.append,
        ):
            raise ValueError("body failure")
    assert any("failed to restore" in message for message in messages)
    commands = [call[0] for call in failing.runs]
    assert f"systemctl start {SERVICE_A}" in commands
