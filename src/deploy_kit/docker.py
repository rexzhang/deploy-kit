"""Docker container rendering, image delivery and observability helpers.

Repository guide: https://github.com/rexzhang/deploy-kit/blob/main/docs/containers.md
"""

from __future__ import annotations

import ipaddress
import json
import re
import shlex
import signal
import subprocess
import threading
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, BinaryIO, cast

from deploy_kit.config import (
    DEFAULT_CONTAINER_ENV_FILE,
    DEFAULT_CONTAINER_NETWORK,
    DEFAULT_CONTAINER_PLATFORM,
    DEFAULT_CONTAINER_RESTART_POLICY,
    DEFAULT_HEALTHCHECK_OPTIONS,
    BuildConfigAbc,
    Compressor,
    ContainerMount,
    DeployConfigAbc,
    EnvContainerConfigAbc,
    ImageRef,
    PullPolicy,
    select_deploy_roles,
)
from deploy_kit.errors import (
    CommandError,
    ConfigError,
    DockerError,
    SshError,
    ValidationError,
)
from deploy_kit.execution import Executor, run_checked
from deploy_kit.paths import path_expr, validate_absolute_path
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
    "ContainerStop",
    "ImageRef",
    "build_image",
    "format_container_stats",
    "format_container_statuses",
    "list_local_image_tags",
    "logs_command",
    "one_shot_command",
    "parse_container_stats",
    "parse_container_statuses",
    "pull_image",
    "push_image",
    "recreate_container",
    "remove_local_image_tags",
    "render_run_command",
    "resolve_container_spec",
    "resolve_container_specs",
    "run_one_shot",
    "stop_containers",
    "stream_image",
]

# Shared Docker command defaults and labels used by deployment tooling.
DOCKER_PULL_CMD = f"docker pull --platform={DEFAULT_CONTAINER_PLATFORM}"
DOCKER_BUILD_CMD = f"docker buildx build --platform={DEFAULT_CONTAINER_PLATFORM}"
WATCHTOWER_DISABLE_LABEL = "com.centurylinklabs.watchtower.enable=false"
DOCKER_PS_JSON = "docker ps -a --no-trunc --format '{{json .}}'"
DOCKER_STATS_JSON = "docker stats --no-stream --format '{{json .}}'"
# Diagnostic command used to inspect host CPU, memory, pressure and top processes.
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
    """Docker status row for one configured role.

    Fields come from ``docker ps`` JSON, except that a configured container
    absent from the output has ``state="missing"`` and ``"-"`` for the other
    display fields.
    """

    role: str
    name: str
    state: str
    status: str
    image: str
    ports: str


@dataclass(frozen=True, slots=True)
class ContainerStat:
    """Docker resource usage row parsed from ``docker stats`` JSON.

    Display strings retain Docker's formatting; missing fields become ``"-"``.
    Rows are sorted by container name by ``parse_container_stats``.
    """

    name: str
    cpu_percent: str
    mem_usage: str
    mem_percent: str
    net_io: str
    block_io: str
    pids: str


@dataclass(frozen=True, slots=True)
class ContainerStop:
    """Result of one container stop issued in a concurrent batch.

    ``ok`` is true only when the stop command exited with return code zero.
    """

    name: str
    result: RunResult

    @property
    def ok(self) -> bool:
        """Return true when the underlying stop command succeeded."""
        return self.result.ok


@dataclass(frozen=True, slots=True)
class ContainerSpec:
    """Validated parameters for rendering and recreating a Docker container.

    ``volumes`` are named volume arguments; ``mounts`` are structured
    ``ContainerMount`` bind mounts. Mounts reject controls, edge whitespace,
    ``..`` segments, and colons; host paths must be absolute or ``~``/``~/...``,
    while targets must be normalized absolute paths. Images and names reject
    whitespace, env keys must be non-empty without ``=``, and a non-empty
    ``ip`` must be a valid IPv4 address on a non-empty network.
    """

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
    mounts: tuple[ContainerMount, ...] = ()
    healthcheck_cmd: str = ""
    healthcheck_options: str = DEFAULT_HEALTHCHECK_OPTIONS
    restart_policy: str = DEFAULT_CONTAINER_RESTART_POLICY
    ip: str = ""

    @classmethod
    def from_config(
        cls,
        container: EnvContainerConfigAbc,
        *,
        image: str,
        name: str,
        env_file: str,
        network: str,
        platform: str,
        restart_policy: str,
    ) -> ContainerSpec:
        """Build a spec from role container config and resolved defaults.

        ``image`` and ``name`` are the resolved spec identity. ``env_file``,
        ``network``, ``platform``, and ``restart_policy`` are the environment
        defaults used when the matching container fields are ``None``; explicit
        empty strings remain empty. Other fields are copied verbatim.
        """
        return cls(
            image=image,
            name=name,
            command=container.command or (),
            network=network if container.network is None else container.network,
            platform=platform if container.platform is None else container.platform,
            publish=container.publish,
            env_file=env_file if container.env_file is None else container.env_file,
            env_vars=container.env_vars,
            labels=container.labels,
            volumes=container.volumes,
            mounts=container.mounts,
            healthcheck_cmd=container.healthcheck_cmd,
            healthcheck_options=container.healthcheck_options,
            restart_policy=(
                restart_policy
                if container.restart_policy is None
                else container.restart_policy
            ),
            ip=container.ip,
        )

    def _validate(self) -> None:
        if not self.image or any(ch.isspace() for ch in self.image):
            raise ValidationError("invalid container image")
        if self.name and any(ch.isspace() for ch in self.name):
            raise ValidationError("invalid container name")
        for key, _ in self.env_vars:
            if not key or "=" in key:
                raise ValidationError("invalid environment key")
        if self.ip:
            if not self.network:
                raise ValidationError("container ip requires network")
            try:
                ipaddress.IPv4Address(self.ip)
            except ValueError:
                raise ValidationError("invalid container ip") from None
        _mount_options(self.mounts)


_REPLICA_PLACEHOLDER_RE = re.compile(r"\{(project|env|role|instance|host_port)\}")


def _render_replica_template(
    value: str,
    *,
    project: str,
    env: str,
    role: str,
    instance: int,
    publish_port_base: int | None,
    container_path: str,
) -> str:
    values = {
        "project": project,
        "env": env,
        "role": role,
        "instance": str(instance),
    }
    if "{host_port}" in value:
        if publish_port_base is None:
            raise ConfigError(
                f"{container_path}.publish_port_base: required when template uses {{host_port}}"
            )
        host_port = publish_port_base + instance - 1
        if host_port > 65535:
            raise ConfigError(
                f"{container_path}.publish_port_base: replica host port exceeds 65535"
            )
        values["host_port"] = str(host_port)
    return _REPLICA_PLACEHOLDER_RE.sub(lambda match: values[match.group(1)], value)


def _merged_container_labels(labels: Sequence[str]) -> tuple[str, ...]:
    merged = [WATCHTOWER_DISABLE_LABEL]
    for label in labels:
        if label not in merged:
            merged.append(label)
    return tuple(merged)


def resolve_container_specs(
    project: DeployConfigAbc[Any],
    role: str,
    *,
    image: str | None = None,
) -> tuple[ContainerSpec, ...]:
    """Resolve all replica specs for one configured role.

    Requires project and environment names and an explicitly selectable role
    entry. ``replicas`` expands to ``{project}-{env}-{role}`` for one replica or
    indexed names ``-1``..``-N`` for multiple replicas; ``instance_suffix``
    keeps the ``-1`` suffix for a single replica. ``command`` and ``publish``
    support ``{project}``, ``{env}``, ``{role}``, ``{instance}``, and
    ``{host_port}`` placeholders, with ``{host_port}`` requiring
    ``publish_port_base``. ``None`` container fields inherit environment-level
    defaults and labels include ``WATCHTOWER_DISABLE_LABEL`` first without
    duplicates.
    """
    env = project.env
    if not project.name:
        raise ConfigError("name: required")
    if not env.name:
        raise ConfigError("env.name: required")
    select_deploy_roles(project, (role,))
    container = env.containers[role]
    container_path = f"env.{env.name}.containers.{role}"
    if not container.command:
        raise ConfigError(f"{container_path}.command: required")
    replicas = container.replicas
    if isinstance(replicas, bool) or not isinstance(replicas, int) or replicas < 1:
        raise ConfigError(f"{container_path}.replicas: must be a positive integer")
    base_port = container.publish_port_base
    if base_port is not None and (
        isinstance(base_port, bool)
        or not isinstance(base_port, int)
        or not 1 <= base_port <= 65535
    ):
        raise ConfigError(f"{container_path}.publish_port_base: invalid port")
    if (
        replicas > 1
        and container.publish
        and "{host_port}" not in container.publish
        and "{instance}" not in container.publish
    ):
        raise ConfigError(
            f"{container_path}.publish: replicas require {{host_port}} or {{instance}}"
        )
    resolved_image = project.image_full_name if image is None else image
    base_name = project.container_name(role)
    use_instance_suffix = replicas > 1 or container.instance_suffix
    specs: list[ContainerSpec] = []
    for instance in range(1, replicas + 1):
        spec_name = f"{base_name}-{instance}" if use_instance_suffix else base_name
        command = tuple(
            _render_replica_template(
                token,
                project=project.name,
                env=env.name,
                role=role,
                instance=instance,
                publish_port_base=base_port,
                container_path=container_path,
            )
            for token in container.command
        )
        publish = _render_replica_template(
            container.publish,
            project=project.name,
            env=env.name,
            role=role,
            instance=instance,
            publish_port_base=base_port,
            container_path=container_path,
        )
        spec = ContainerSpec.from_config(
            container,
            image=resolved_image,
            name=spec_name,
            env_file=env.container_env_file,
            network=env.container_network,
            platform=env.container_platform,
            restart_policy=env.container_restart_policy,
        )
        specs.append(
            replace(
                spec,
                command=command,
                publish=publish,
                labels=_merged_container_labels(container.labels),
            )
        )
    return tuple(specs)


def resolve_container_spec(
    project: DeployConfigAbc[Any],
    role: str,
    *,
    image: str | None = None,
) -> ContainerSpec:
    """Resolve one configured role container into a single deployment spec.

    Raises ``ConfigError`` when the role expands to multiple replicas; use
    :func:`resolve_container_specs` for multi-replica roles.
    """
    specs = resolve_container_specs(project, role, image=image)
    if len(specs) != 1:
        raise ConfigError(
            f"env.{project.env.name}.containers.{role}.replicas: multiple replicas; use resolve_container_specs"
        )
    return specs[0]


def _has_control(value: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def _mount_options(mounts: Sequence[ContainerMount]) -> list[str]:
    options: list[str] = []
    for mount in mounts:
        if not isinstance(mount, ContainerMount):
            raise ValidationError("invalid container mount")
        source = mount.source
        target = mount.target
        if (
            not isinstance(source, str)
            or not isinstance(target, str)
            or not source
            or source != source.strip()
            or _has_control(source)
            or ":" in source
            or ".." in source.split("/")
        ):
            raise ValidationError("invalid container mount source")
        if source == "~" or source.startswith("~/"):
            normalized_source = source
        else:
            try:
                normalized_source = validate_absolute_path(source)
            except ValidationError:
                raise ValidationError("invalid container mount source") from None
            if ":" in normalized_source:
                raise ValidationError("invalid container mount source")
        try:
            normalized_target = validate_absolute_path(target)
        except ValidationError:
            raise ValidationError("invalid container mount target") from None
        if ":" in normalized_target:
            raise ValidationError("invalid container mount target")
        if type(mount.read_only) is not bool:
            raise ValidationError("invalid container mount read_only")
        option = f"-v {path_expr(normalized_source)}:{shlex.quote(normalized_target)}"
        if mount.read_only:
            option = f"{option}:ro"
        options.append(option)
    return options


def _render_command(spec: ContainerSpec, *, one_shot: bool) -> str:
    spec._validate()
    parts = ["docker run"]
    network_option = f"--network {shlex.quote(spec.network)}" if spec.network else None
    ip_option = f"--ip {shlex.quote(spec.ip)}" if spec.ip else None
    platform_option = (
        f"--platform={shlex.quote(spec.platform)}" if spec.platform else None
    )
    if one_shot:
        parts.append("--rm")
        if network_option is not None:
            parts.append(network_option)
        if ip_option is not None:
            parts.append(ip_option)
        if platform_option is not None:
            parts.append(platform_option)
    else:
        if platform_option is not None:
            parts.append(platform_option)
        parts.extend(("-dit", f"--restart {shlex.quote(spec.restart_policy)}"))
        if network_option is not None:
            parts.append(network_option)
        if ip_option is not None:
            parts.append(ip_option)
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
    parts.extend(_mount_options(spec.mounts))
    parts.append(shlex.quote(spec.image))
    parts.extend(shlex.quote(part) for part in spec.command)
    return " ".join(parts)


def render_run_command(spec: ContainerSpec, *, workdir: str | None = None) -> str:
    """Render a detached long-running ``docker run`` command.

    The spec is validated before rendering. Optional groups with empty values
    are omitted. When ``workdir`` is set, the command is prefixed with a safely
    quoted ``cd`` expression. Images and arguments are shell-quoted.
    """
    command = _render_command(spec, one_shot=False)
    if workdir is not None:
        return f"cd {path_expr(workdir)} && {command}"
    return command


def one_shot_command(spec: ContainerSpec, *, workdir: str, prelude: str = "") -> str:
    """Render a disposable ``docker run --rm`` command in ``workdir``.

    One-shot rendering omits detach mode, restart policy, port publishing,
    and healthcheck options. ``prelude`` is trusted shell text placed before
    the directory change; callers must generate or validate it separately.
    """
    command = _render_command(spec, one_shot=True)
    return f"{prelude}cd {path_expr(workdir)} && {command}"


def run_one_shot(
    conn: SshSession,
    spec: ContainerSpec,
    *,
    executor: Executor,
    workdir: str,
    prelude: str = "",
    timeout: float | None = None,
    quiet: bool = False,
    sudo: bool = False,
) -> RunResult:
    """Render and execute a disposable remote container via ``run_checked``.

    Returns the raw ``RunResult`` for output parsing. A non-zero exit raises
    ``CommandError``; SSH failures propagate. The caller owns the connection.
    """
    command = one_shot_command(spec, workdir=workdir, prelude=prelude)
    return run_checked(
        conn,
        command,
        executor=executor,
        timeout=timeout,
        quiet=quiet,
        sudo=sudo,
    )


_CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def logs_command(
    container: str,
    *,
    since: str = "",
    grep: str = "",
    tail: int | None = None,
) -> str:
    """Build a quoted remote ``docker logs`` pipeline.

    ``container`` must match Docker's safe container-name subset. Non-empty
    ``since`` adds ``--since``; ``grep`` adds a case-insensitive extended-regex
    filter; ``tail`` adds a positive line limit. Stderr is always merged via
    ``2>&1``, and all values are shell-quoted.
    """
    if not isinstance(container, str) or not _CONTAINER_NAME_RE.fullmatch(container):
        raise ValidationError("invalid container name")
    for value in (since, grep):
        if not isinstance(value, str) or _has_control(value):
            raise ValidationError("invalid logs option")
    if tail is not None and (
        isinstance(tail, bool) or not isinstance(tail, int) or tail < 1
    ):
        raise ValidationError("tail must be a positive integer")
    parts = ["docker logs"]
    if since:
        parts.extend(("--since", shlex.quote(since)))
    parts.extend((shlex.quote(container), "2>&1"))
    if grep:
        parts.extend(("|", "grep", "-iE", shlex.quote(grep)))
    if tail is not None:
        parts.extend(("|", "tail", "-n", str(tail)))
    return " ".join(parts)


def recreate_container(
    conn: SshSession | None,
    spec: ContainerSpec,
    *,
    executor: Executor,
    workdir: str | None = None,
    timeout: float | None = 30.0,
) -> None:
    """Replace one container by stopping, removing, then running the spec.

    The spec name is required and the complete rendered command is validated
    before the first destructive action. Stop/remove failures are ignored;
    starting the new container is checked. ``conn=None`` uses local warning
    helpers for stop/remove and a local checked run. ``workdir`` and
    ``timeout`` apply to remote commands where relevant.
    """
    if not spec.name:
        raise ValidationError("container name is required for recreate")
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
            raise DockerError(f"invalid {command} output") from None
        if not isinstance(item, dict):
            raise DockerError(f"invalid {command} output")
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
    """Parse Docker ps JSON lines into rows ordered by configured role.

    ``container_names`` maps roles to container names. Missing containers
    become ``state="missing"`` rows with ``"-"`` display fields. For present
    entries, missing ``State`` becomes ``"unknown"`` and other absent display
    fields become ``"-"``. Invalid JSON or non-object lines raise
    ``DockerError``.
    """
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
    """Format container status rows as a fixed-column text table."""
    rows = [
        (item.role, item.name, item.state, item.status, item.image, item.ports)
        for item in statuses
    ]
    return _render_table(
        ("ROLE", "CONTAINER", "STATE", "STATUS", "IMAGE", "PORTS"), rows
    )


def parse_container_stats(output: str) -> list[ContainerStat]:
    """Parse ``docker stats`` JSON lines into rows sorted by name.

    Missing display fields become ``"-"``. Invalid JSON or non-object lines
    raise ``DockerError``.
    """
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
    """Format container resource rows as a fixed-column text table."""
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
    policy: PullPolicy,
    *,
    quiet: bool,
) -> None:
    if policy is PullPolicy.SKIP:
        return
    executor.local(command, check=policy is PullPolicy.CHECK, quiet=quiet)


def _require_build_config(build: BuildConfigAbc) -> None:
    if not build.platform:
        raise ConfigError("container.build.platform: required")
    if (
        build.pull_base is not PullPolicy.SKIP or build.inspect_base
    ) and not build.base_image:
        raise ConfigError("container.build.base_image: required")


def build_image(
    build: BuildConfigAbc,
    image: ImageRef,
    *,
    executor: Executor,
    extra_build_args: Mapping[str, str] | None = None,
    extra_tags: Sequence[ImageRef] = (),
) -> None:
    """Build the environment image, optionally pulling and pruning first.

    Required build settings are validated before commands run. The base image
    is pulled according to ``pull_base`` (skip/warn/check), optionally
    inspected, then pre-commands run before ``docker buildx build``. Extra
    build arguments override configured keys by name; extra tags are added
    after the main tag. Pruning follows the configured policy.
    """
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
    """Push the main image and then each extra tag with local checks."""
    for ref in (image, *extra_tags):
        executor.local(("docker", "push", ref.full_name()))


def pull_image(
    conn: SshSession,
    image: ImageRef,
    *,
    executor: Executor,
    extra_tags: Sequence[ImageRef] = (),
    platform: str = DEFAULT_CONTAINER_PLATFORM,
    timeout: float | None = None,
    quiet: bool = True,
) -> None:
    """Pull an image and extra tags on a remote host.

    Runs one checked command per reference, using ``platform`` (default
    ``DEFAULT_CONTAINER_PLATFORM``) and omitting ``--platform`` when the
    platform argument is empty. ``quiet`` suppresses successful-command logs
    only; failures raise.
    """
    for ref in (image, *extra_tags):
        tokens = ["docker", "pull"]
        if platform:
            tokens.append(f"--platform={platform}")
        tokens.append(ref.full_name())
        run_checked(
            conn,
            shlex.join(tokens),
            executor=executor,
            timeout=timeout,
            quiet=quiet,
        )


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


def _wait_or_terminate(proc: subprocess.Popen[bytes]) -> None:
    try:
        proc.wait(timeout=10)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=10)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=10)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _finish_local_process(process: _LocalProcess) -> None:
    proc = process.proc
    try:
        _close_stream(cast(BinaryIO | None, proc.stdout))
        if proc.poll() is None:
            _wait_or_terminate(proc)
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
    compressor: Compressor = Compressor.ZSTD,
    remote_load_command: str | None = None,
) -> None:
    """Stream a locally saved and compressed image to a remote loader.

    Runs local ``docker save`` through zstd or gzip into ``SshSession.stream_to``
    using ``docker load`` unless ``remote_load_command`` is supplied. Upstream
    SIGPIPE/broken-pipe means the downstream closed early; remote errors take
    precedence. Processes, pipes and stderr drains are cleaned up on every
    path. An unsupported compressor raises ``ValidationError``.
    """
    if not isinstance(compressor, Compressor):
        raise ValidationError("unsupported compressor")
    local_compress, default_remote = _COMPRESSOR_COMMANDS[compressor]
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


def _validate_image_repo(image_repo: str) -> str:
    if not image_repo or any(ch.isspace() for ch in image_repo):
        raise ValidationError("invalid image repository")
    return image_repo


def list_local_image_tags(image_repo: str, *, executor: Executor) -> tuple[str, ...]:
    """Return local Docker tags for a fully qualified repository.

    Validates the repository and runs a quiet checked ``docker image ls``.
    Output is whitespace-split into a tuple; no wildcard or tag expansion is
    performed.
    """
    repo = _validate_image_repo(image_repo)
    result = executor.local(
        ["docker", "image", "ls", "--format", "{{.Tag}}", repo],
        check=True,
        quiet=True,
    )
    return tuple(result.stdout.split())


def remove_local_image_tags(
    image_repo: str,
    tags: Sequence[str],
    *,
    executor: Executor,
    check: bool = False,
) -> tuple[str, ...]:
    """Remove local Docker tags and return tags removed successfully.

    All repository and tag values are validated before the first removal.
    Each removal is a quiet local command; ``check=False`` continues after
    individual failures and omits them from the result, while ``check=True``
    raises on the first failure.
    """
    repo = _validate_image_repo(image_repo)
    for tag in tags:
        if not tag or any(ch.isspace() for ch in tag):
            raise ValidationError("invalid image tag")
    removed: list[str] = []
    for tag in tags:
        result = executor.local(
            ["docker", "image", "rm", f"{repo}:{tag}"],
            check=check,
            quiet=True,
        )
        if result.ok:
            removed.append(tag)
    return tuple(removed)


def stop_containers(
    conn: SshSession,
    names: Sequence[str],
    *,
    timeout: float | None = 30.0,
) -> tuple[ContainerStop, ...]:
    """Stop containers concurrently and return every result in input order.

    Empty input returns an empty tuple without a remote call. All names are
    validated before ``run_batch`` is called. A result-count mismatch raises
    ``DockerError``; batch execution failures propagate after sibling cleanup.
    """
    if not names:
        return ()
    checked_names: list[str] = []
    commands: list[str] = []
    for name in names:
        if not name or any(ch.isspace() for ch in name):
            raise ValidationError("invalid container name")
        checked_names.append(name)
        commands.append(f"docker container stop {shlex.quote(name)}")
    results = conn.run_batch(commands, timeout=timeout)
    if len(results) != len(commands):
        raise DockerError("container stop batch returned unexpected result count")
    return tuple(
        ContainerStop(name, result)
        for name, result in zip(checked_names, results, strict=True)
    )
