"""Docker container command rendering and observability parsing."""

import json
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from deploy_kit.runner import DEFAULT_RUNNER, Runner
from deploy_kit.ssh import SshConnection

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
HEALTHCHECK_OPTIONS = (
    " --health-interval 60s --health-timeout 10s --health-retries 3"
    " --health-start-period 60s"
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
class ContainerRunSpec:
    """Parameters used to render and recreate a single Docker container."""

    name: str
    image: str
    network: str
    command: str
    publish: str | None = None
    env_file: str = ".env"
    env_vars: tuple[tuple[str, str], ...] = ()
    healthcheck_cmd: str | None = None
    labels: tuple[str, ...] = ()
    platform: str = "linux/amd64"
    restart_policy: str = "unless-stopped"


def _parse_json_lines(output: str, *, command: str) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"invalid {command} output: {line!r}") from exc
        if not isinstance(item, dict):
            raise RuntimeError(f"invalid {command} output: {line!r}")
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
        ("NAME", "CPU %", "MEM USAGE", "MEM %", "NET I/O", "BLOCK I/O", "PIDS"), rows
    )


def container_run_command(spec: ContainerRunSpec) -> str:
    """Render the ``docker run`` command for a container spec."""
    parts = [
        f"docker run --platform={spec.platform}",
        "-dit",
        f"--restart {spec.restart_policy}",
        f"--network {spec.network}",
    ]
    if spec.publish:
        parts.append(f"-p {spec.publish}")
    if spec.healthcheck_cmd:
        parts.append(
            f"--health-cmd {shlex.quote(spec.healthcheck_cmd)}{HEALTHCHECK_OPTIONS}"
        )
    parts.append(f"--env-file {spec.env_file}")
    for key, value in spec.env_vars:
        parts.append(f"-e {key}={value}")
    parts.append(f"--name {spec.name}")
    for label in spec.labels:
        parts.append(f"--label {label}")
    parts.append(spec.image)
    parts.append(spec.command)
    return " ".join(parts)


def recreate_container(
    conn: SshConnection,
    spec: ContainerRunSpec,
    *,
    workdir: str | None = None,
    runner: Runner = DEFAULT_RUNNER,
) -> None:
    """Stop (tolerated), remove (tolerated), then run the container (checked)."""
    runner.run_warn(conn, f"docker container stop {spec.name}")
    runner.run_warn(conn, f"docker container rm {spec.name}")
    command = container_run_command(spec)
    if workdir is not None:
        command = f"cd {workdir} && {command}"
    runner.run_checked(conn, command)
