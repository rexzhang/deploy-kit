"""Wheel building, upload and remote installation primitives."""

from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from deploy_kit.config import WheelConfig
from deploy_kit.errors import CommandError, ConfigError
from deploy_kit.execution import Executor
from deploy_kit.ssh import RunResult, SshSession
from deploy_kit.systemd import require_active

__all__ = [
    "UploadedWheel",
    "WheelConfig",
    "build_wheel",
    "deploy_remote_wheel",
    "deploy_wheel",
    "find_wheel",
    "remote_version",
    "upload_wheel",
]


@dataclass(frozen=True, slots=True)
class UploadedWheel:
    remote_path: str
    dist_name: str
    version: str


def _normalize_dist(value: str) -> str:
    return value.lower().replace("-", "_").replace(".", "_")


def _wheel_identity(wheel: Path) -> tuple[str, str]:
    stem = wheel.name[:-4] if wheel.name.endswith(".whl") else wheel.stem
    parts = stem.split("-")
    if len(parts) < 2 or not parts[0] or not parts[1]:
        raise ConfigError("wheel filename cannot be parsed")
    return parts[0], parts[1]


def find_wheel(dist_dir: Path, pattern: str, *, dist_name: str | None = None) -> Path:
    matches = sorted(dist_dir.glob(pattern), key=lambda path: path.stat().st_mtime)
    if dist_name is not None:
        matches = [
            path
            for path in matches
            if _normalize_dist(_wheel_identity(path)[0]) == _normalize_dist(dist_name)
        ]
    if not matches:
        raise ConfigError(f"{dist_dir}: no wheel matches {pattern}")
    return matches[-1]


def build_wheel(
    repo_dir: Path,
    dist_name: str,
    *,
    command: Sequence[str] | None = None,
) -> Path:
    repo = repo_dir.expanduser().resolve()
    if not (repo / "pyproject.toml").is_file():
        raise ConfigError(f"{repo}: pyproject.toml is missing")
    dist_dir = repo / "dist"
    shutil.rmtree(repo / "build", ignore_errors=True)
    shutil.rmtree(dist_dir, ignore_errors=True)
    argv = (
        [str(part) for part in command]
        if command is not None
        else [sys.executable, "-m", "build", "--wheel"]
    )
    try:
        subprocess.run(argv, cwd=repo, check=True)
    except (OSError, subprocess.CalledProcessError):
        raise CommandError("build wheel", -1, detail="build command failed") from None
    wheels = sorted(dist_dir.glob("*.whl"))
    if len(wheels) != 1:
        raise ConfigError(f"{dist_dir}: expected exactly one wheel")
    actual_name, _ = _wheel_identity(wheels[0])
    if _normalize_dist(actual_name) != _normalize_dist(dist_name):
        raise ConfigError(
            f"{dist_dir}: wheel distribution name does not match dist_name"
        )
    return wheels[0]


def _pip_prefix(config: WheelConfig) -> list[str]:
    if config.pip_command is not None:
        return list(config.pip_command)
    if config.venv_path:
        return [f"{config.venv_path.rstrip('/')}/bin/python", "-m", "pip"]
    return [config.remote_python, "-m", "pip"]


def _is_missing_package(result: RunResult, dist_name: str) -> bool:
    if result.return_code != 1 or result.stdout.strip():
        return False
    lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
    prefix = "WARNING: Package(s) not found: "
    if len(lines) != 1 or not lines[0].startswith(prefix):
        return False
    names = [
        item.strip() for item in lines[0][len(prefix) :].split(",") if item.strip()
    ]
    return len(names) == 1 and _normalize_dist(names[0]) == _normalize_dist(dist_name)


def remote_version(
    conn: SshSession,
    config: WheelConfig,
    *,
    executor: Executor,
) -> str:
    argv = [*_pip_prefix(config), "show", config.dist_name]
    command = shlex.join(argv)
    result = executor.remote(
        conn,
        command,
        timeout=config.pip_timeout,
        check=False,
        quiet=True,
    )
    if result.return_code == 0:
        for line in result.stdout.splitlines():
            if line.startswith("Version:"):
                return line.split(":", 1)[1].strip()
        raise CommandError("pip show", 1, detail="version line is missing")
    if _is_missing_package(result, config.dist_name):
        return ""
    raise CommandError(
        "pip show",
        result.return_code or 1,
        detail="version query failed",
    )


def upload_wheel(
    conn: SshSession,
    wheel: Path,
    config: WheelConfig,
    *,
    executor: Executor,
    staging_id: str | None = None,
) -> UploadedWheel:
    source = Path(wheel)
    if not source.is_file():
        raise ConfigError("wheel file does not exist")
    dist, version = _wheel_identity(source)
    if _normalize_dist(dist) != _normalize_dist(config.dist_name):
        raise ConfigError("wheel distribution name does not match dist_name")
    token = staging_id or uuid.uuid4().hex
    if any(ch.isspace() or ch in "/\\" for ch in token):
        raise ConfigError("invalid staging id")
    remote_path = f"{config.remote_dir.rstrip('/')}/{token}/{source.name}"
    conn.put(source, remote_path, mkdir=True, timeout=config.upload_timeout)
    return UploadedWheel(remote_path, config.dist_name, version)


def _run_remote_command(
    conn: SshSession,
    executor: Executor,
    command: str,
    config: WheelConfig,
    *,
    sudo: bool,
    pip: bool,
) -> None:
    executor.remote(
        conn,
        command,
        timeout=config.pip_timeout if pip else config.command_timeout,
        sudo=sudo,
    )


def deploy_remote_wheel(
    conn: SshSession,
    uploaded: UploadedWheel,
    config: WheelConfig,
    *,
    executor: Executor,
    sudo: bool = False,
) -> str:
    pip = _pip_prefix(config)
    for command in config.pre_install_commands:
        _run_remote_command(conn, executor, command, config, sudo=sudo, pip=False)
    installed = remote_version(conn, config, executor=executor)
    should_uninstall = (config.reinstall == "always" and bool(installed)) or (
        config.reinstall == "same_version" and installed == uploaded.version
    )
    if should_uninstall:
        uninstall = shlex.join(
            [*pip, "uninstall", "-y", *config.pip_args, uploaded.dist_name]
        )
        result = conn.run(uninstall, timeout=config.pip_timeout, sudo=sudo)
        if not result.ok:
            if config.uninstall_failure != "warn":
                raise CommandError(
                    "pip uninstall", result.return_code, detail="uninstall failed"
                )
            remaining = remote_version(conn, config, executor=executor)
            if remaining:
                raise CommandError(
                    "pip uninstall",
                    result.return_code,
                    detail="uninstall failed and package is still installed",
                )
    install = shlex.join(
        [*pip, "install", "-U", *config.pip_args, uploaded.remote_path]
    )
    _run_remote_command(conn, executor, install, config, sudo=sudo, pip=True)
    for command in config.post_install_commands:
        _run_remote_command(conn, executor, command, config, sudo=sudo, pip=False)
    for service in config.restart_services:
        _run_remote_command(
            conn,
            executor,
            f"systemctl restart {shlex.quote(service)}",
            config,
            sudo=sudo,
            pip=False,
        )
    require_active(
        conn,
        config.verify_services,
        executor=executor,
        timeout=config.command_timeout,
    )
    final_version = remote_version(conn, config, executor=executor)
    if final_version != uploaded.version:
        raise CommandError(
            "pip version verify",
            1,
            detail="installed version does not match uploaded wheel",
        )
    return final_version


def deploy_wheel(
    conn: SshSession,
    wheel: Path,
    config: WheelConfig,
    *,
    executor: Executor,
    sudo: bool = False,
) -> str:
    uploaded = upload_wheel(
        conn,
        wheel,
        config,
        executor=executor,
    )
    return deploy_remote_wheel(conn, uploaded, config, executor=executor, sudo=sudo)
