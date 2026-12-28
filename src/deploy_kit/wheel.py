"""Wheel building, upload and remote installation primitives.

Repository guide: https://gitea.h.rexzhang.com:55555/rex/deploy-kit/src/branch/main/docs/wheel.md
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from deploy_kit.config import (
    _DIST_NAME_RE,
    ReinstallMode,
    UninstallFailurePolicy,
    WheelConfigAbc,
    _normalize_dist_name,
)
from deploy_kit.errors import CommandError, ConfigError
from deploy_kit.execution import Executor
from deploy_kit.ssh import RunResult, SshSession
from deploy_kit.systemd import require_active

__all__ = [
    "UploadedWheel",
    "WheelPlanItem",
    "build_wheel",
    "deploy_remote_wheel",
    "deploy_wheel",
    "find_wheel",
    "plan_wheels",
    "remote_version",
    "upload_wheel",
]


@dataclass(frozen=True, slots=True)
class UploadedWheel:
    """Metadata for a wheel uploaded to its remote staging path.

    ``remote_path`` is the uploaded wheel file, ``dist_name`` is the
    validated distribution name, and ``version`` is parsed from the local
    wheel filename.
    """

    remote_path: str
    dist_name: str
    version: str


@dataclass(frozen=True, slots=True)
class WheelPlanItem:
    """One entry in an expanded wheel installation plan."""

    config: WheelConfigAbc
    wheel: Path


def _normalize_dist(value: str) -> str:
    return _normalize_dist_name(value)


def _require_dist_name(config: WheelConfigAbc) -> str:
    dist_name = config.build.dist_name
    if not dist_name:
        raise ConfigError("wheel.build.dist_name: required")
    if not _DIST_NAME_RE.fullmatch(dist_name):
        raise ConfigError("wheel.build.dist_name: invalid distribution name")
    return dist_name


def _require_plan_expanded(config: WheelConfigAbc) -> None:
    if config.dependencies:
        raise ConfigError(
            "wheel.dependencies: expand with plan_wheels before deploying"
        )


def _require_upload_config(config: WheelConfigAbc) -> str:
    _require_plan_expanded(config)
    dist_name = _require_dist_name(config)
    if not config.delivery.remote_dir:
        raise ConfigError("wheel.delivery.remote_dir: required")
    return dist_name


def _require_install_config(config: WheelConfigAbc) -> tuple[str, list[str]]:
    _require_plan_expanded(config)
    dist_name = _require_dist_name(config)
    return dist_name, _pip_prefix(config)


def _wheel_identity(wheel: Path) -> tuple[str, str]:
    stem = wheel.name[:-4] if wheel.name.endswith(".whl") else wheel.stem
    parts = stem.split("-")
    if len(parts) < 2 or not parts[0] or not parts[1]:
        raise ConfigError("wheel filename cannot be parsed")
    return parts[0], parts[1]


def find_wheel(dist_dir: Path, pattern: str, *, dist_name: str | None = None) -> Path:
    """Return the newest wheel matching ``pattern`` in ``dist_dir``.

    Only regular ``.whl`` files with parseable distribution/version names are
    considered. If ``dist_name`` is supplied, comparison uses the normalized
    distribution name. Ties in modification time are broken by filename.
    Raises ``ConfigError`` when no matching wheel exists or the directory
    cannot be scanned.
    """
    try:
        paths = list(dist_dir.glob(pattern))
    except OSError:
        raise ConfigError(f"{dist_dir}: failed to scan wheels") from None
    matches: list[tuple[float, str, Path]] = []
    for path in paths:
        if path.suffix != ".whl" or not path.is_file():
            continue
        try:
            dist, _ = _wheel_identity(path)
            stamp = path.stat().st_mtime
        except (ConfigError, OSError):
            continue
        if dist_name is not None and _normalize_dist(dist) != _normalize_dist(
            dist_name
        ):
            continue
        matches.append((stamp, path.name, path))
    if not matches:
        detail = f"{dist_dir}: no wheel matches {pattern}"
        if dist_name is not None:
            detail = f"{detail} for {dist_name}"
        raise ConfigError(detail)
    matches.sort(key=lambda item: (item[0], item[1]))
    return matches[-1][2]


def _resolve_wheel_configs(config: WheelConfigAbc) -> tuple[WheelConfigAbc, ...]:
    configs: list[WheelConfigAbc] = []
    for dependency in config.dependencies:
        configs.append(
            replace(
                config,
                build=replace(config.build, dist_name=dependency),
                dependencies=(),
            )
        )
    primary = replace(config, dependencies=()) if config.dependencies else config
    configs.append(primary)
    return tuple(configs)


def plan_wheels(
    config: WheelConfigAbc,
    *,
    repo_root: Path,
    pattern: str = "*.whl",
) -> tuple[WheelPlanItem, ...]:
    """Plan dependency wheels first, followed by the primary wheel.

    Every entry is validated for upload and install settings before its wheel
    is selected. Dependency entries clear ``dependencies`` after expansion so
    they can be deployed individually. Raises ``ConfigError`` with the
    offending package label when validation or selection fails; duplicate
    entries are not removed.
    """
    dist_dir = (config.build.repo_dir or Path(repo_root)) / "dist"
    items: list[WheelPlanItem] = []
    for entry in _resolve_wheel_configs(config):
        dist_name = entry.build.dist_name
        try:
            _require_upload_config(entry)
            _require_install_config(entry)
            wheel = find_wheel(dist_dir, pattern, dist_name=dist_name)
        except ConfigError as exc:
            label = dist_name or "primary"
            raise ConfigError(f"wheel package {label}: {exc}") from None
        items.append(WheelPlanItem(entry, wheel))
    return tuple(items)


def build_wheel(
    repo_dir: Path,
    dist_name: str,
    *,
    command: Sequence[str] | None = None,
) -> Path:
    """Build a wheel in ``repo_dir`` and return the single matching artifact.

    The build and ``dist`` directories are cleared first. With ``command``
    unset, ``python -m build --wheel`` is used; a custom command is executed
    directly without a shell. Requires ``pyproject.toml``, exactly one built
    wheel, and a normalized distribution name matching ``dist_name``.
    Raises ``ConfigError`` for configuration/artifact mismatches and
    ``CommandError`` when the build command cannot start or exits non-zero.
    """
    if not dist_name:
        raise ConfigError("wheel.build.dist_name: required")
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


def _pip_prefix(config: WheelConfigAbc) -> list[str]:
    delivery = config.delivery
    if delivery.pip_command is not None:
        if not delivery.pip_command or any(
            not part.strip() for part in delivery.pip_command
        ):
            raise ConfigError("wheel.delivery.pip_command: must be non-empty")
        return list(delivery.pip_command)
    if delivery.venv_path and delivery.venv_path.strip():
        return [f"{delivery.venv_path.rstrip('/')}/bin/python", "-m", "pip"]
    if not delivery.remote_python.strip():
        raise ConfigError("wheel.delivery.remote_python: required")
    return [delivery.remote_python, "-m", "pip"]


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
    config: WheelConfigAbc,
    *,
    executor: Executor,
    sudo: bool = False,
) -> str:
    """Query the installed version of the configured wheel distribution.

    Runs ``pip show`` through ``executor.remote`` with the configured pip
    timeout and ``sudo``. Returns the stripped ``Version:`` value, or ``""``
    only when pip reports the exact single-package not-found shape. Raises
    ``ConfigError`` when wheel configuration is incomplete or unexpanded,
    and ``CommandError`` for missing version lines or unexpected failures.
    """
    dist_name, pip = _require_install_config(config)
    argv = [*pip, "show", dist_name]
    command = shlex.join(argv)
    result = executor.remote(
        conn,
        command,
        timeout=config.delivery.pip_timeout,
        check=False,
        quiet=True,
        sudo=sudo,
    )
    if result.return_code == 0:
        for line in result.stdout.splitlines():
            if line.startswith("Version:"):
                return line.split(":", 1)[1].strip()
        raise CommandError("pip show", 1, detail="version line is missing")
    if _is_missing_package(result, dist_name):
        return ""
    raise CommandError(
        "pip show",
        result.return_code or 1,
        detail="version query failed",
    )


def upload_wheel(
    conn: SshSession,
    wheel: Path,
    config: WheelConfigAbc,
    *,
    executor: Executor,
    staging_id: str | None = None,
) -> UploadedWheel:
    """Upload a local wheel to a validated remote staging directory.

    Validates expanded configuration, ``remote_dir``, the local file, and the
    normalized distribution name before using SFTP. ``staging_id`` defaults
    to a random value and may not contain whitespace or path separators.
    Uploads never use sudo. Raises ``ConfigError`` for invalid input or
    staging identifiers; transport failures propagate from ``conn.put``.
    """
    dist_name = _require_upload_config(config)
    source = Path(wheel)
    if not source.is_file():
        raise ConfigError("wheel file does not exist")
    dist, version = _wheel_identity(source)
    if _normalize_dist(dist) != _normalize_dist(dist_name):
        raise ConfigError("wheel distribution name does not match dist_name")
    token = staging_id or uuid.uuid4().hex
    if any(ch.isspace() or ch in "/\\" for ch in token):
        raise ConfigError("invalid staging id")
    remote_path = f"{config.delivery.remote_dir.rstrip('/')}/{token}/{source.name}"
    conn.put(source, remote_path, mkdir=True, timeout=config.delivery.upload_timeout)
    return UploadedWheel(remote_path, dist_name, version)


def _run_remote_command(
    conn: SshSession,
    executor: Executor,
    command: str,
    config: WheelConfigAbc,
    *,
    sudo: bool,
    pip: bool,
) -> None:
    executor.remote(
        conn,
        command,
        timeout=config.delivery.pip_timeout if pip else config.delivery.command_timeout,
        sudo=sudo,
    )


def _should_uninstall(
    reinstall: ReinstallMode, installed: str, target_version: str
) -> bool:
    if reinstall is ReinstallMode.ALWAYS:
        return bool(installed)
    if reinstall is ReinstallMode.SAME_VERSION:
        return installed == target_version
    return False


def _uninstall_package(
    conn: SshSession,
    uploaded: UploadedWheel,
    config: WheelConfigAbc,
    pip: Sequence[str],
    *,
    executor: Executor,
    sudo: bool,
) -> None:
    uninstall = shlex.join(
        [*pip, "uninstall", "-y", *config.delivery.pip_args, uploaded.dist_name]
    )
    result = conn.run(uninstall, timeout=config.delivery.pip_timeout, sudo=sudo)
    if result.ok:
        return
    if config.delivery.uninstall_failure is not UninstallFailurePolicy.WARN:
        raise CommandError(
            "pip uninstall", result.return_code, detail="uninstall failed"
        )
    remaining = remote_version(conn, config, executor=executor, sudo=sudo)
    if remaining:
        raise CommandError(
            "pip uninstall",
            result.return_code,
            detail="uninstall failed and package is still installed",
        )


def deploy_remote_wheel(
    conn: SshSession,
    uploaded: UploadedWheel,
    config: WheelConfigAbc,
    *,
    executor: Executor,
    sudo: bool = False,
) -> str:
    """Install an uploaded wheel and verify the resulting version.

    Runs pre-install commands, queries and conditionally uninstalls the
    package according to ``ReinstallMode`` and ``UninstallFailurePolicy``,
    installs with ``pip install -U``, runs post-install commands, restarts
    configured services, requires verification services to be active, and
    compares the final version with ``uploaded.version``. Every remote command
    receives ``sudo``; SFTP upload is not part of this operation. Returns the
    verified version or raises ``ConfigError``, ``CommandError``, or SSH
    failures.
    """
    _, pip = _require_install_config(config)
    for command in config.delivery.pre_install_commands:
        _run_remote_command(conn, executor, command, config, sudo=sudo, pip=False)
    installed = remote_version(conn, config, executor=executor, sudo=sudo)
    if _should_uninstall(config.delivery.reinstall, installed, uploaded.version):
        _uninstall_package(conn, uploaded, config, pip, executor=executor, sudo=sudo)
    install = shlex.join(
        [*pip, "install", "-U", *config.delivery.pip_args, uploaded.remote_path]
    )
    _run_remote_command(conn, executor, install, config, sudo=sudo, pip=True)
    for command in config.delivery.post_install_commands:
        _run_remote_command(conn, executor, command, config, sudo=sudo, pip=False)
    for service in config.delivery.restart_services:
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
        config.delivery.verify_services,
        executor=executor,
        sudo=sudo,
        timeout=config.delivery.command_timeout,
    )
    final_version = remote_version(conn, config, executor=executor, sudo=sudo)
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
    config: WheelConfigAbc,
    *,
    executor: Executor,
    sudo: bool = False,
) -> str:
    """Validate configuration, upload ``wheel``, and deploy it remotely.

    Both upload and install configuration are checked before the first upload.
    The wheel is uploaded with a fresh staging identifier and then passed to
    ``deploy_remote_wheel``. Returns the verified installed version.
    """
    _require_upload_config(config)
    _require_install_config(config)
    uploaded = upload_wheel(
        conn,
        wheel,
        config,
        executor=executor,
    )
    return deploy_remote_wheel(conn, uploaded, config, executor=executor, sudo=sudo)
