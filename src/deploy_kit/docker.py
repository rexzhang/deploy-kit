"""Docker container rendering, image delivery and observability helpers."""

from __future__ import annotations

import json
import shlex
import signal
import subprocess
import threading
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, cast

from deploy_kit.config import (
    DEFAULT_CONTAINER_ENV_FILE,
    DEFAULT_CONTAINER_NETWORK,
    DEFAULT_CONTAINER_PLATFORM,
    DEFAULT_CONTAINER_RESTART_POLICY,
    DEFAULT_HEALTHCHECK_OPTIONS,
    BuildConfigAbc,
    Compressor,
    EnvContainerConfigAbc,
    RegistryConfigAbc,
)
from deploy_kit.errors import CommandError, ConfigError, SshError
from deploy_kit.execution import Executor
from deploy_kit.paths import path_expr
from deploy_kit.ssh import RunResult, SshSession

__all__ = [
    "DEFAULT_HEALTHCHECK_OPTIONS",
    "DOCKER_BUILD_CMD",
    "DOCKER_PS_JSON",
    "DOCKER_PULL_CMD",
    "DOCKER_STATS_JSON",
    "HOST_STATS_CMD",
    "WATCHTOWER_DISABLE_LABEL",
    "ContainerSpec",
    "ContainerStat",
    "ContainerStatus",
    "ImageRef",
    "build_image",
    "format_container_stats",
    "format_container_statuses",
    "one_shot_command",
    "parse_container_stats",
    "parse_container_statuses",
    "push_image",
    "recreate_container",
    "render_run_command",
    "stream_image",
]

DOCKER_PULL_CMD = f"docker pull --platform={DEFAULT_CONTAINER_PLATFORM}"
DOCKER_BUILD_CMD = f"docker buildx build --platform={DEFAULT_CONTAINER_PLATFORM}"
WATCHTOWER_DISABLE_LABEL = "com.centurylinklabs.watchtower.enable=false"
DOCKER_PS_JSON = "docker ps -a --no-trunc --format '{{json .}}'"
DOCKER_STATS_JSON = "docker stats --no-stream --format '{{json .}}'"
HOST_STATS_CMD = (
    "printf '=== Host ===\\n'; "
    "nproc; uptime; free -m; "
    "printf '=== Memory info ===\\n'; "
    "grep -E '^(MemTotal|MemFree|MemAvailable|Buffers|Cached|SReclaimable|SUnreclaim|Shmem|Slab|SwapTotal|SwapFree):' /proc/meminfo; "
    "printf '=== Pressure ===\\n'; "
    "cat /proc/pressure/cpu /proc/pressure/memory 2>/dev/null || true; "
    "printf '=== Top CPU processes ===\\n'; "
    "ps -eo pid,comm,%cpu,%mem,rss --sort=-%cpu | head -n 15; "
    "printf '=== Top memory processes ===\\n'; "
    "ps -eo pid,comm,%cpu,%mem,rss --sort=-rss | head -n 15; "
    "printf '=== Memory by command (RSS KiB) ===\\n'; "
    "ps -eo rss=,comm= | awk '{sum[$2]+=$1} END {for (k in sum) print sum[k], k}' | sort -rn | head -n 15"
)


@dataclass(frozen=True, slots=True)
class ContainerStatus:
    """Docker status row for one configured role."""

    role: str
    name: str
    state: str
    status: str
    image: str
    ports: str


@dataclass(frozen=True, slots=True)
class ContainerStat:
    """Docker resource usage row for one running container."""

    name: str
    cpu_percent: str
    mem_usage: str
    mem_percent: str
    net_io: str
    block_io: str
    pids: str


@dataclass(frozen=True, slots=True)
class ImageRef:
    """Fully qualified image reference; an empty tag omits the colon."""

    host: str
    namespace: str
    image: str
    tag: str | None = None

    def __post_init__(self) -> None:
        for value in (self.host, self.namespace, self.image):
            if not value or any(ch.isspace() or ch in "\x00'\";$`" for ch in value):
                raise ValueError("invalid image reference component")
        if self.tag is not None and (
            not self.tag or any(ch.isspace() or ch in "\x00'\";$`" for ch in self.tag)
        ):
            raise ValueError("invalid image tag")

    @classmethod
    def for_env(
        cls,
        registry: RegistryConfigAbc,
        env: str,
        *,
        tag: str | None = None,
    ) -> ImageRef:
        registry.require_components()
        if tag is not None:
            selected_tag: str | None = tag
        elif env == registry.untagged_env:
            selected_tag = None
        else:
            selected_tag = env
        try:
            return cls(registry.host, registry.namespace, registry.image, selected_tag)
        except ValueError:
            raise ConfigError("container.registry: invalid image reference") from None

    def full_name(self) -> str:
        base = f"{self.host}/{self.namespace}/{self.image}"
        return base if self.tag is None else f"{base}:{self.tag}"


@dataclass(frozen=True, slots=True)
class ContainerSpec:
    """Parameters used to render and recreate a Docker container."""

    image: str
    name: str = ""
    command: tuple[str, ...] = ()
    network: str = DEFAULT_CONTAINER_NETWORK
    platform: str = DEFAULT_CONTAINER_PLATFORM
    publish: str = ""
    env_file: str = DEFAULT_CONTAINER_ENV_FILE
    env_vars: tuple[tuple[str, str], ...] = ()
    labels: tuple[str, ...] = ()
    volumes: tuple[str, ...] = ()
    healthcheck_cmd: str = ""
    healthcheck_options: str = DEFAULT_HEALTHCHECK_OPTIONS
    restart_policy: str = DEFAULT_CONTAINER_RESTART_POLICY

    @classmethod
    def from_config(
        cls, container: EnvContainerConfigAbc, *, image: str
    ) -> ContainerSpec:
        return cls(
            image=image,
            name=container.name,
            command=container.command or (),
            network=container.network,
            platform=container.platform,
            publish=container.publish,
            env_file=container.env_file,
            env_vars=container.env_vars,
            labels=container.labels,
            volumes=container.volumes,
            healthcheck_cmd=container.healthcheck_cmd,
            healthcheck_options=container.healthcheck_options,
            restart_policy=container.restart_policy,
        )

    def _validate(self) -> None:
        if not self.image or any(ch.isspace() for ch in self.image):
            raise ValueError("invalid container image")
        if self.name and any(ch.isspace() for ch in self.name):
            raise ValueError("invalid container name")
        for key, _ in self.env_vars:
            if not key or "=" in key:
                raise ValueError("invalid environment key")


def _render_command(spec: ContainerSpec, *, one_shot: bool) -> str:
    spec._validate()
    parts = ["docker run"]
    network_option = f"--network {shlex.quote(spec.network)}" if spec.network else None
    platform_option = (
        f"--platform={shlex.quote(spec.platform)}" if spec.platform else None
    )
    if one_shot:
        parts.append("--rm")
        if network_option is not None:
            parts.append(network_option)
        if platform_option is not None:
            parts.append(platform_option)
    else:
        if platform_option is not None:
            parts.append(platform_option)
        parts.extend(("-dit", f"--restart {shlex.quote(spec.restart_policy)}"))
        if network_option is not None:
            parts.append(network_option)
        if spec.publish:
            parts.append(f"-p {shlex.quote(spec.publish)}")
        if spec.healthcheck_cmd:
            parts.append(
                f"--health-cmd {shlex.quote(spec.healthcheck_cmd)}{spec.healthcheck_options}"
            )
    if spec.env_file:
        parts.append(f"--env-file {shlex.quote(spec.env_file)}")
    for key, value in spec.env_vars:
        parts.append(f"-e {shlex.quote(f'{key}={value}')}")
    if spec.name:
        parts.append(f"--name {shlex.quote(spec.name)}")
    for label in spec.labels:
        parts.append(f"--label {shlex.quote(label)}")
    for volume in spec.volumes:
        parts.append(f"-v {shlex.quote(volume)}")
    parts.append(shlex.quote(spec.image))
    parts.extend(shlex.quote(part) for part in spec.command)
    return " ".join(parts)


def render_run_command(spec: ContainerSpec, *, workdir: str | None = None) -> str:
    command = _render_command(spec, one_shot=False)
    if workdir is not None:
        return f"cd {path_expr(workdir)} && {command}"
    return command


def one_shot_command(spec: ContainerSpec, *, workdir: str) -> str:
    command = _render_command(spec, one_shot=True)
    return f"cd {path_expr(workdir)} && {command}"


def recreate_container(
    conn: SshSession | None,
    spec: ContainerSpec,
    *,
    executor: Executor,
    workdir: str | None = None,
    timeout: float | None = 30.0,
) -> None:
    if not spec.name:
        raise ValueError("container name is required for recreate")
    command = render_run_command(spec, workdir=workdir)
    # Validate the complete command before the first destructive action.
    shlex.split(command)
    if conn is None:
        executor.local_warn(f"docker container stop {spec.name}")
        executor.local_warn(f"docker container rm {spec.name}")
        executor.local(command)
        return
    executor.remote(
        conn,
        f"docker container stop {shlex.quote(spec.name)}",
        timeout=timeout,
        check=False,
    )
    executor.remote(
        conn,
        f"docker container rm {shlex.quote(spec.name)}",
        timeout=timeout,
        check=False,
    )
    executor.remote(conn, command, timeout=timeout)


def _parse_json_lines(output: str, *, command: str) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            raise RuntimeError(f"invalid {command} output") from None
        if not isinstance(item, dict):
            raise RuntimeError(f"invalid {command} output")
        items.append(item)
    return items


def _render_table(headers: tuple[str, ...], rows: Sequence[tuple[str, ...]]) -> str:
    all_rows = [headers, *rows]
    widths = [max(len(row[index]) for row in all_rows) for index in range(len(headers))]
    return "\n".join(
        "  ".join(cell.ljust(widths[index]) for index, cell in enumerate(row)).rstrip()
        for row in all_rows
    )


def parse_container_statuses(
    output: str, container_names: Mapping[str, str]
) -> list[ContainerStatus]:
    containers: dict[str, dict[str, object]] = {}
    for entry in _parse_json_lines(output, command="docker ps"):
        names = str(entry.get("Names") or "")
        for name in names.split(","):
            if name.strip():
                containers[name.strip()] = entry
    statuses: list[ContainerStatus] = []
    for role, name in container_names.items():
        item = containers.get(name)
        if item is None:
            statuses.append(ContainerStatus(role, name, "missing", "-", "-", "-"))
            continue
        statuses.append(
            ContainerStatus(
                role=role,
                name=name,
                state=str(item.get("State") or "unknown"),
                status=str(item.get("Status") or "-"),
                image=str(item.get("Image") or "-"),
                ports=str(item.get("Ports") or "-"),
            )
        )
    return statuses


def format_container_statuses(statuses: list[ContainerStatus]) -> str:
    rows = [
        (item.role, item.name, item.state, item.status, item.image, item.ports)
        for item in statuses
    ]
    return _render_table(
        ("ROLE", "CONTAINER", "STATE", "STATUS", "IMAGE", "PORTS"), rows
    )


def parse_container_stats(output: str) -> list[ContainerStat]:
    stats = [
        ContainerStat(
            name=str(item.get("Name") or "-"),
            cpu_percent=str(item.get("CPUPerc") or "-"),
            mem_usage=str(item.get("MemUsage") or "-"),
            mem_percent=str(item.get("MemPerc") or "-"),
            net_io=str(item.get("NetIO") or "-"),
            block_io=str(item.get("BlockIO") or "-"),
            pids=str(item.get("PIDs") or "-"),
        )
        for item in _parse_json_lines(output, command="docker stats")
    ]
    return sorted(stats, key=lambda item: item.name)


def format_container_stats(stats: list[ContainerStat]) -> str:
    rows = [
        (
            item.name,
            item.cpu_percent,
            item.mem_usage,
            item.mem_percent,
            item.net_io,
            item.block_io,
            item.pids,
        )
        for item in stats
    ]
    return _render_table(
        ("NAME", "CPU %", "MEM USAGE", "MEM %", "NET I/O", "BLOCK I/O", "PIDS"),
        rows,
    )


def _policy_command(
    executor: Executor,
    command: str,
    policy: str,
    *,
    quiet: bool,
) -> None:
    if policy == "skip":
        return
    check = policy == "check"
    executor.local(command, check=check, quiet=quiet)


def _require_build_config(build: BuildConfigAbc) -> None:
    if not build.platform:
        raise ConfigError("container.build.platform: required")
    if (build.pull_base != "skip" or build.inspect_base) and not build.base_image:
        raise ConfigError("container.build.base_image: required")


def build_image(
    build: BuildConfigAbc,
    image: ImageRef,
    *,
    executor: Executor,
    extra_build_args: Mapping[str, str] | None = None,
    extra_tags: Sequence[ImageRef] = (),
) -> None:
    _require_build_config(build)
    pull_command = (
        f"docker pull --platform={shlex.quote(build.platform)} "
        f"{shlex.quote(build.base_image)}"
    )
    _policy_command(
        executor, pull_command, build.pull_base, quiet=build.pull_base_quiet
    )
    if build.inspect_base:
        executor.local(
            f"docker image inspect {shlex.quote(build.base_image)} >/dev/null"
        )
    for command in build.pre_commands:
        executor.local(command)
    merged = dict(build.build_args)
    if extra_build_args:
        merged.update(extra_build_args)
    tokens = [
        "docker",
        "buildx",
        "build",
        f"--platform={build.platform}",
    ]
    for key, value in merged.items():
        tokens.extend(("--build-arg", f"{key}={value}"))
    for ref in (image, *extra_tags):
        tokens.extend(("-t", ref.full_name()))
    tokens.append(".")
    executor.local(tokens)
    _policy_command(
        executor, "docker image prune -f", build.prune, quiet=build.prune_quiet
    )


def push_image(
    image: ImageRef,
    *,
    executor: Executor,
    extra_tags: Sequence[ImageRef] = (),
) -> None:
    for ref in (image, *extra_tags):
        executor.local(("docker", "push", ref.full_name()))


@dataclass
class _LocalProcess:
    proc: subprocess.Popen[bytes]
    stderr: list[bytes] = field(default_factory=list)
    drain: threading.Thread | None = None


def _drain_stderr(stream: BinaryIO, target: list[bytes]) -> None:
    try:
        for chunk in iter(lambda: stream.read(8192), b""):
            target.append(chunk)
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _close_stream(stream: BinaryIO | None) -> None:
    if stream is None:
        return
    try:
        stream.close()
    except OSError:
        pass


def _start_local_process(
    argv: Sequence[str],
    *,
    cwd: Path,
    label: str,
    stdin: BinaryIO | None = None,
) -> _LocalProcess:
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError:
        raise CommandError(label, -1, detail="could not start local process") from None
    if proc.stderr is None or proc.stdout is None:
        raise CommandError(label, -1, detail="local process pipes are unavailable")
    process = _LocalProcess(proc)
    thread = threading.Thread(
        target=_drain_stderr,
        args=(cast(BinaryIO, proc.stderr), process.stderr),
        daemon=True,
    )
    process.drain = thread
    thread.start()
    return process


def _finish_local_process(process: _LocalProcess) -> None:
    proc = process.proc
    try:
        _close_stream(cast(BinaryIO | None, proc.stdout))
        if proc.poll() is None:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    proc.terminate()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=10)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
    finally:
        thread = process.drain
        if thread is not None:
            thread.join(timeout=5)
            if thread.is_alive():
                _close_stream(cast(BinaryIO | None, proc.stderr))
                thread.join(timeout=5)


def _return_code(process: _LocalProcess) -> int:
    code = process.proc.returncode
    return code if code is not None else -1


def _downstream_closed(return_code: int, stderr_chunks: Sequence[bytes]) -> bool:
    sigpipe = -getattr(signal, "SIGPIPE", 13)
    if return_code == sigpipe:
        return True
    return b"broken pipe" in b"".join(stderr_chunks).lower()


_COMPRESSOR_COMMANDS: dict[Compressor, tuple[tuple[str, ...], str]] = {
    Compressor.ZSTD: (
        ("zstd", "-19", "-c"),
        "bash -o pipefail -c 'zstd -d -c | docker load'",
    ),
    Compressor.GZIP: (
        ("gzip", "-c"),
        "bash -o pipefail -c 'gzip -d -c | docker load'",
    ),
}


def stream_image(
    conn: SshSession,
    image: ImageRef,
    *,
    executor: Executor,
    compressor: str | Compressor = "zstd",
    remote_load_command: str | None = None,
) -> None:
    try:
        selected_compressor = Compressor(compressor)
    except ValueError:
        raise ValueError("unsupported compressor") from None
    local_compress, default_remote = _COMPRESSOR_COMMANDS[selected_compressor]
    remote_cmd = remote_load_command or default_remote
    remote_error: Exception | None = None
    result: RunResult | None = None
    save: _LocalProcess | None = None
    compressed: _LocalProcess | None = None
    with ExitStack() as stack:
        save = _start_local_process(
            ["docker", "save", image.full_name()],
            cwd=executor.cwd,
            label="docker save",
        )
        stack.callback(_finish_local_process, save)
        if save.proc.stdout is None:
            raise CommandError(
                "docker save", -1, detail="local stdout pipe is unavailable"
            )
        compressed = _start_local_process(
            local_compress,
            cwd=executor.cwd,
            label="compress",
            stdin=cast(BinaryIO, save.proc.stdout),
        )
        stack.callback(_finish_local_process, compressed)
        _close_stream(cast(BinaryIO | None, save.proc.stdout))
        if compressed.proc.stdout is None:
            raise CommandError(
                "compress", -1, detail="local stdout pipe is unavailable"
            )
        try:
            result = conn.stream_to(remote_cmd, cast(BinaryIO, compressed.proc.stdout))
        except Exception as exc:
            remote_error = exc
    assert save is not None and compressed is not None
    save_code = _return_code(save)
    compress_code = _return_code(compressed)
    if save_code != 0 and not _downstream_closed(save_code, save.stderr):
        raise CommandError("docker save", save_code, detail="local image export failed")
    if compress_code != 0 and not _downstream_closed(compress_code, compressed.stderr):
        raise CommandError("compress", compress_code, detail="local compression failed")
    if remote_error is not None:
        if isinstance(remote_error, (SshError, CommandError)):
            raise remote_error
        raise CommandError(remote_cmd, -1, detail="remote image load failed") from None
    assert result is not None
    if not result.ok:
        raise CommandError(
            remote_cmd,
            result.return_code,
            detail="remote image load failed",
        )
    if compress_code != 0:
        raise CommandError(
            "compress",
            compress_code,
            detail="local compression stopped after the remote stream closed",
        )
    if save_code != 0:
        raise CommandError(
            "docker save",
            save_code,
            detail="local image export stopped after the remote stream closed",
        )
