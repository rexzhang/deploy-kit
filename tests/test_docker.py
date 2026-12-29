"""Tests for Docker command rendering, observability and image helpers."""

from __future__ import annotations

import io
import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from deploy_kit.config import (
    DEFAULT_CONTAINER_ENV_FILE,
    DEFAULT_CONTAINER_NETWORK,
    DEFAULT_CONTAINER_PLATFORM,
    DEFAULT_CONTAINER_RESTART_POLICY,
)
from deploy_kit.config import (
    DEFAULT_HEALTHCHECK_OPTIONS as CONFIG_DEFAULT_HEALTHCHECK_OPTIONS,
)
from deploy_kit.config import (
    BuildConfigAbc,
    Compressor,
    ContainerMount,
    EnvConfigAbc,
    EnvContainerConfigAbc,
    RegistryConfigAbc,
)
from deploy_kit.docker import (
    DEFAULT_HEALTHCHECK_OPTIONS,
    DOCKER_BUILD_CMD,
    DOCKER_PULL_CMD,
    WATCHTOWER_DISABLE_LABEL,
    ContainerSpec,
    ImageRef,
    build_image,
    format_container_stats,
    format_container_statuses,
    list_local_image_tags,
    logs_command,
    one_shot_command,
    parse_container_stats,
    parse_container_statuses,
    pull_image,
    recreate_container,
    remove_local_image_tags,
    render_run_command,
    run_one_shot,
    stop_containers,
    stream_image,
)
from deploy_kit.errors import (
    CommandError,
    ConfigError,
    DockerError,
    SshTimeoutError,
    ValidationError,
)
from deploy_kit.execution import CommandExecutor
from deploy_kit.ssh import RunResult
from tests.fakes import RecordingSession

CONTAINER_NAME = "demo-dev-web"
TASKS_NAME = "demo-dev-tasks"
REGISTRY_HOST = "registry.example.com"
REGISTRY_NAMESPACE = "example"
IMAGE_NAME = "demo"
ENV_NAME = "dev"
UNTAGGED_ENV = "prd"
BUILD_IMAGE_NAME = "img"
VERSION_TAG = "v1"
IMAGE = f"{REGISTRY_HOST}/{REGISTRY_NAMESPACE}/{IMAGE_NAME}:{ENV_NAME}"
IMAGE_REF = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, ENV_NAME)
NETWORK = "app-network"
WORKDIR = "/srv/app"
PUBLISH = "0.0.0.0:20101:8000"
HEALTHCHECK_CMD = "python -m scripts.healthcheck_web"
OTHER_CONTAINER_NAME = "other"
INVALID_OUTPUT = "not-json\n"
REQUIRED_ENV = (("A", "1"), ("B", "two"))
INVALID_COMPRESSOR = "not-a-compressor"
STRING_COMPRESSOR = "gzip"
IMAGE_REPO = f"{REGISTRY_HOST}/{REGISTRY_NAMESPACE}/{IMAGE_NAME}"
TAG_ONE = "dev-abc1234-20261227-1200"
TAG_TWO = "dev-abc1234-20261227-1100"
EXTRA_IMAGE_REF = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, VERSION_TAG)
CUSTOM_PLATFORM = "linux/arm64"
EMPTY_PLATFORM = ""
PULL_TIMEOUT = 75.0
BIND_SOURCE = "~/app/backups"
BIND_TARGET = "/backups"
BIND_OPTION = '-v "$HOME"/app/backups:/backups'
SHOT_PRELUDE = "set -e\ncd /srv/app\n"
LOGS_SINCE = "1h"
LOGS_GREP = "error|warn"
LOGS_TAIL = 20
INVALID_BIND_MOUNTS = (
    ("relative", BIND_TARGET),
    ("/srv/app/../etc", BIND_TARGET),
    ("/srv/app:ro", BIND_TARGET),
    ("/srv/app", "relative"),
    ("/srv/app", "/../etc"),
    ("/srv/app", "/data:ro"),
)
INVALID_CONTAINER_NAMES = ("", "bad name", "-leading", "bad/name", "bad\nname")
STATIC_IP = "172.20.0.122"
INVALID_STATIC_IPS = ("not-an-ip", "999.20.0.1", "172.20.0.122/24")


class RecordingExecutor:
    def __init__(
        self,
        local_results: Sequence[RunResult] | None = None,
        remote_results: Sequence[RunResult | BaseException] | None = None,
    ) -> None:
        self.local_results = list(local_results or ())
        self.remote_results = list(remote_results or ())
        self.calls: list[tuple[str, object, bool, bool]] = []
        self.remote_timeouts: list[float | None] = []
        self.cwd = Path(".")

    def local(
        self,
        command: str | Sequence[str],
        *,
        check: bool = True,
        quiet: bool = False,
        cwd: Path | None = None,
    ) -> RunResult:
        del cwd
        self.calls.append(("local", command, check, quiet))
        if self.local_results:
            return self.local_results.pop(0)
        return RunResult(0, "", "")

    def local_warn(
        self,
        command: str | Sequence[str],
        *,
        quiet: bool = False,
        cwd: Path | None = None,
    ) -> RunResult:
        del cwd
        self.calls.append(("local_warn", command, False, quiet))
        return RunResult(0, "", "")

    def remote(
        self,
        conn: object,
        command: str,
        *,
        timeout: float | None = 30.0,
        check: bool = True,
        quiet: bool = False,
        sudo: bool = False,
    ) -> RunResult:
        del conn, sudo
        self.remote_timeouts.append(timeout)
        self.calls.append(("remote", command, check, quiet))
        if self.remote_results:
            result = self.remote_results.pop(0)
            if isinstance(result, BaseException):
                raise result
        else:
            result = RunResult(0, "", "")
        if check and not result.ok:
            raise CommandError(command, result.return_code)
        return result

    def remote_output(
        self,
        conn: object,
        command: str,
        *,
        timeout: float | None = 60.0,
        sudo: bool = False,
    ) -> str:
        del conn, timeout, sudo
        return ""


def test_render_long_and_one_shot_commands() -> None:
    spec = ContainerSpec(
        image=IMAGE,
        name=CONTAINER_NAME,
        command=("web", "instance"),
        network=NETWORK,
        platform="linux/amd64",
        publish=PUBLISH,
        env_file=".env",
        env_vars=REQUIRED_ENV,
        labels=(WATCHTOWER_DISABLE_LABEL,),
        volumes=("/data:/data",),
        healthcheck_cmd=HEALTHCHECK_CMD,
    )
    command = render_run_command(spec)
    assert "--restart unless-stopped" in command
    assert "--platform=linux/amd64" in command
    assert f"--network {NETWORK}" in command
    assert "--publish" not in command and "-p 0.0.0.0:20101:8000" in command
    assert f"--health-cmd '{HEALTHCHECK_CMD}'" in command
    assert "--health-interval 60s" in command
    assert "--env-file .env -e A=1 -e B=two" in command
    assert f"--name {CONTAINER_NAME} --label {WATCHTOWER_DISABLE_LABEL}" in command
    assert "-v /data:/data" in command
    assert command.endswith(f" {IMAGE} web instance")
    one_shot = one_shot_command(
        ContainerSpec(image=IMAGE, command=("manage.py", "migrate")), workdir=WORKDIR
    )
    assert one_shot.startswith(f"cd {WORKDIR} && docker run --rm")
    assert "--restart" not in one_shot


def test_one_shot_prelude_bind_mounts_and_execution() -> None:
    spec = ContainerSpec(
        image=IMAGE,
        command=("manage.py", "migrate"),
        env_file=".env",
        mounts=(ContainerMount(BIND_SOURCE, BIND_TARGET),),
    )
    assert BIND_OPTION in render_run_command(spec)
    command = one_shot_command(spec, workdir=WORKDIR, prelude=SHOT_PRELUDE)
    assert command == (
        f"{SHOT_PRELUDE}cd {WORKDIR} && docker run --rm "
        f"--network {DEFAULT_CONTAINER_NETWORK} --platform={DEFAULT_CONTAINER_PLATFORM} "
        f"--env-file .env {BIND_OPTION} {IMAGE} manage.py migrate"
    )
    session = RecordingSession()
    executor = RecordingExecutor(remote_results=[RunResult(0, "done", "")])
    result = run_one_shot(
        session,
        spec,
        executor=executor,
        workdir=WORKDIR,
        prelude=SHOT_PRELUDE,
        timeout=PULL_TIMEOUT,
        quiet=True,
        sudo=True,
    )
    assert result.stdout == "done"
    assert executor.calls == [("remote", command, True, True)]
    assert executor.remote_timeouts == [PULL_TIMEOUT]
    failing = RecordingExecutor(remote_results=[RunResult(1, "", "failed")])
    with pytest.raises(CommandError, match="rc=1"):
        run_one_shot(session, spec, executor=failing, workdir=WORKDIR)
    for source, target in INVALID_BIND_MOUNTS:
        with pytest.raises(ValidationError, match="container mount"):
            one_shot_command(
                ContainerSpec(
                    image=IMAGE,
                    command=("true",),
                    mounts=(ContainerMount(source, target),),
                ),
                workdir=WORKDIR,
            )


def test_logs_command_builds_quoted_pipeline() -> None:
    assert logs_command(CONTAINER_NAME) == f"docker logs {CONTAINER_NAME} 2>&1"
    assert logs_command(
        CONTAINER_NAME, since=LOGS_SINCE, grep=LOGS_GREP, tail=LOGS_TAIL
    ) == (
        f"docker logs --since {LOGS_SINCE} {CONTAINER_NAME} 2>&1 "
        f"| grep -iE '{LOGS_GREP}' | tail -n {LOGS_TAIL}"
    )
    for name in INVALID_CONTAINER_NAMES:
        with pytest.raises(ValidationError, match="container name"):
            logs_command(name)
    for tail in (0, -1, True):
        with pytest.raises(ValidationError, match="tail"):
            logs_command(CONTAINER_NAME, tail=tail)
    with pytest.raises(ValidationError, match="logs option"):
        logs_command(CONTAINER_NAME, since="1h\n")
    with pytest.raises(ValidationError, match="logs option"):
        logs_command(CONTAINER_NAME, grep="bad\x00pattern")


def test_image_ref_env_tags() -> None:
    registry = RegistryConfigAbc(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME)
    assert ImageRef.for_env(registry, UNTAGGED_ENV).full_name() == (
        "registry.example.com/example/demo"
    )
    assert ImageRef.for_env(registry, ENV_NAME).full_name() == (
        "registry.example.com/example/demo:dev"
    )
    with pytest.raises(ValidationError):
        ImageRef("host", "ns", "img", "")


def test_image_ref_for_env_rejects_missing_registry_components() -> None:
    with pytest.raises(ConfigError, match=r"container\.registry\.host"):
        ImageRef.for_env(RegistryConfigAbc(), ENV_NAME)
    with pytest.raises(ConfigError, match=r"container\.registry\.namespace"):
        ImageRef.for_env(RegistryConfigAbc(REGISTRY_HOST, "", IMAGE_NAME), ENV_NAME)
    with pytest.raises(ConfigError, match=r"container\.registry\.image"):
        ImageRef.for_env(
            RegistryConfigAbc(REGISTRY_HOST, REGISTRY_NAMESPACE, ""), ENV_NAME
        )


def test_parse_and_format_observability() -> None:
    output = "\n".join(
        [
            json.dumps(
                {
                    "Names": CONTAINER_NAME,
                    "Image": "demo:dev",
                    "State": "running",
                    "Status": "Up 3 minutes",
                    "Ports": "0.0.0.0:20101->8000/tcp",
                }
            ),
            json.dumps({"Names": OTHER_CONTAINER_NAME, "Image": "other:latest"}),
        ]
    )
    statuses = parse_container_statuses(
        output, {"web": CONTAINER_NAME, "tasks": TASKS_NAME}
    )
    assert statuses[0].state == "running"
    assert statuses[1].state == "missing"
    assert "ROLE" in format_container_statuses(statuses)
    with pytest.raises(DockerError, match="invalid docker ps output"):
        parse_container_statuses(INVALID_OUTPUT, {"web": CONTAINER_NAME})

    stats_output = json.dumps(
        {
            "Name": "demo-dev-db",
            "CPUPerc": "45.00%",
            "MemUsage": "2GiB / 4GiB",
            "MemPerc": "50.00%",
            "NetIO": "3MB / 4MB",
            "BlockIO": "5MB / 6MB",
            "PIDs": "12",
        }
    )
    stats = parse_container_stats(stats_output)
    assert "CPU %" in format_container_stats(stats)
    with pytest.raises(DockerError, match="invalid docker stats output"):
        parse_container_stats(INVALID_OUTPUT)


def test_recreate_validates_name_before_stop() -> None:
    executor = RecordingExecutor()
    with pytest.raises(ValidationError, match="name is required"):
        recreate_container(
            object(),  # type: ignore[arg-type]
            ContainerSpec(image=IMAGE),
            executor=executor,
        )
    assert executor.calls == []


def test_recreate_remote_and_local_sequences() -> None:
    executor = RecordingExecutor()
    spec = ContainerSpec(image=IMAGE, name=CONTAINER_NAME, command=("web",))
    recreate_container(
        object(),  # type: ignore[arg-type]
        spec,
        executor=executor,
        workdir=WORKDIR,
    )
    assert [call[0] for call in executor.calls] == ["remote", "remote", "remote"]
    assert executor.calls[0][1] == f"docker container stop {CONTAINER_NAME}"
    assert str(executor.calls[2][1]).startswith(f"cd {WORKDIR} && docker run")

    local = RecordingExecutor()
    recreate_container(None, spec, executor=local)
    assert [call[0] for call in local.calls] == ["local_warn", "local_warn", "local"]


def _flatten(call: object) -> str:
    if isinstance(call, (tuple, list)):
        return " ".join(_flatten(item) for item in call)
    return str(call)


def test_build_image_validates_required_config_before_commands() -> None:
    executor = RecordingExecutor()
    image = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, BUILD_IMAGE_NAME, ENV_NAME)
    with pytest.raises(ConfigError, match=r"container\.build\.base_image"):
        build_image(BuildConfigAbc(), image, executor=executor)
    assert executor.calls == []
    with pytest.raises(ConfigError, match=r"container\.build\.platform"):
        build_image(BuildConfigAbc(platform=""), image, executor=executor)
    assert executor.calls == []
    with pytest.raises(ConfigError, match=r"container\.build\.base_image"):
        build_image(
            BuildConfigAbc(pull_base="skip", inspect_base=True),
            image,
            executor=executor,
        )
    assert executor.calls == []


def test_build_image_accepts_empty_base_image_without_pull_or_inspect() -> None:
    executor = RecordingExecutor()
    image = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, BUILD_IMAGE_NAME, ENV_NAME)
    build_image(
        BuildConfigAbc(pull_base="skip", inspect_base=False, prune="skip"),
        image,
        executor=executor,
    )
    assert len(executor.calls) == 1
    assert executor.calls[0][0] == "local"
    build_call = executor.calls[0][1]
    assert isinstance(build_call, list)
    assert build_call[:3] == ["docker", "buildx", "build"]


def test_build_image_keeps_quiet_and_check_independent() -> None:
    executor = RecordingExecutor()
    image = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, BUILD_IMAGE_NAME, ENV_NAME)
    build = BuildConfigAbc(
        base_image="python:3.15-alpine",
        platform="linux/amd64",
        build_args=(("BUILD_ENV", "rex"),),
        pull_base="check",
        pull_base_quiet=True,
        prune="check",
        prune_quiet=True,
        pre_commands=("echo frontend",),
    )
    build_image(
        build,
        image,
        executor=executor,
        extra_build_args={"IMAGE_VERSION": "1.2"},
        extra_tags=(
            ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, BUILD_IMAGE_NAME, VERSION_TAG),
        ),
    )
    calls = executor.calls
    assert calls[0][0] == "local" and calls[0][2] is True and calls[0][3] is True
    assert str(calls[1][1]) == "echo frontend"
    build_call = calls[2][1]
    assert isinstance(build_call, list)
    assert "--build-arg" in build_call and "IMAGE_VERSION=1.2" in build_call
    assert "BUILD_ENV=rex" in build_call
    assert (
        "-t" in build_call
        and f"{REGISTRY_HOST}/{REGISTRY_NAMESPACE}/{BUILD_IMAGE_NAME}:{VERSION_TAG}"
        in build_call
    )
    assert calls[-1][0] == "local" and calls[-1][2] is True and calls[-1][3] is True
    assert DEFAULT_HEALTHCHECK_OPTIONS in render_run_command(
        ContainerSpec(image=IMAGE, healthcheck_cmd=HEALTHCHECK_CMD)
    )


def test_healthcheck_default_has_one_source() -> None:
    assert DEFAULT_HEALTHCHECK_OPTIONS == CONFIG_DEFAULT_HEALTHCHECK_OPTIONS
    assert EnvContainerConfigAbc().healthcheck_options == (DEFAULT_HEALTHCHECK_OPTIONS)
    assert ContainerSpec(image=IMAGE).healthcheck_options == (
        DEFAULT_HEALTHCHECK_OPTIONS
    )


def test_container_spec_from_config_maps_all_runtime_fields() -> None:
    container = EnvContainerConfigAbc(
        command=("web", "instance"),
        publish=PUBLISH,
        env_file=".env.custom",
        env_vars=REQUIRED_ENV,
        labels=(WATCHTOWER_DISABLE_LABEL,),
        volumes=("/data:/data",),
        network=NETWORK,
        platform="linux/amd64",
        healthcheck_cmd=HEALTHCHECK_CMD,
        healthcheck_options=" --health-interval 5s",
        restart_policy="always",
        ip=STATIC_IP,
        mounts=(ContainerMount(BIND_SOURCE, BIND_TARGET, True),),
    )
    spec = ContainerSpec.from_config(
        container,
        image=IMAGE,
        name=CONTAINER_NAME,
        env_file=DEFAULT_CONTAINER_ENV_FILE,
        network=DEFAULT_CONTAINER_NETWORK,
        platform=DEFAULT_CONTAINER_PLATFORM,
        restart_policy=DEFAULT_CONTAINER_RESTART_POLICY,
    )
    assert spec == ContainerSpec(
        image=IMAGE,
        name=CONTAINER_NAME,
        command=("web", "instance"),
        network=NETWORK,
        platform="linux/amd64",
        publish=PUBLISH,
        env_file=".env.custom",
        env_vars=REQUIRED_ENV,
        labels=(WATCHTOWER_DISABLE_LABEL,),
        volumes=("/data:/data",),
        mounts=(ContainerMount(BIND_SOURCE, BIND_TARGET, True),),
        healthcheck_cmd=HEALTHCHECK_CMD,
        healthcheck_options=" --health-interval 5s",
        restart_policy="always",
        ip=STATIC_IP,
    )


def test_container_spec_from_config_inherits_defaults_and_preserves_empty() -> None:
    env_defaults = {
        "image": IMAGE,
        "name": CONTAINER_NAME,
        "env_file": ".env.environment",
        "network": NETWORK,
        "platform": CUSTOM_PLATFORM,
        "restart_policy": "always",
    }
    inherited = ContainerSpec.from_config(
        EnvContainerConfigAbc(command=("web",)), **env_defaults
    )
    assert inherited == ContainerSpec(
        image=IMAGE,
        name=CONTAINER_NAME,
        command=("web",),
        env_file=".env.environment",
        network=NETWORK,
        platform=CUSTOM_PLATFORM,
        restart_policy="always",
    )
    explicit_empty = ContainerSpec.from_config(
        EnvContainerConfigAbc(
            command=("web",),
            env_file="",
            network="",
            platform="",
            restart_policy="",
        ),
        **env_defaults,
    )
    assert explicit_empty.env_file == ""
    assert explicit_empty.network == ""
    assert explicit_empty.platform == ""
    assert explicit_empty.restart_policy == ""


def test_container_mount_read_only_and_validation() -> None:
    read_write = render_run_command(
        ContainerSpec(
            image=IMAGE,
            mounts=(ContainerMount(BIND_SOURCE, BIND_TARGET),),
        )
    )
    read_only = render_run_command(
        ContainerSpec(
            image=IMAGE,
            mounts=(ContainerMount(BIND_SOURCE, BIND_TARGET, True),),
        )
    )
    assert BIND_OPTION in read_write
    assert f"{BIND_OPTION}:ro" in read_only
    with pytest.raises(ValidationError, match="invalid container mount"):
        render_run_command(
            ContainerSpec(
                image=IMAGE,
                mounts=((BIND_SOURCE, BIND_TARGET),),  # type: ignore[arg-type]
            )
        )
    with pytest.raises(ValidationError, match="read_only"):
        render_run_command(
            ContainerSpec(
                image=IMAGE,
                mounts=(ContainerMount(BIND_SOURCE, BIND_TARGET, 1),),  # type: ignore[arg-type]
            )
        )


def test_container_spec_renders_and_validates_static_ip() -> None:
    spec = ContainerSpec(image=IMAGE, network=NETWORK, ip=STATIC_IP)
    command = render_run_command(spec)
    assert f"--network {NETWORK} --ip {STATIC_IP}" in command
    one_shot = one_shot_command(spec, workdir=WORKDIR)
    assert f"--rm --network {NETWORK} --ip {STATIC_IP}" in one_shot
    assert "--ip" not in render_run_command(ContainerSpec(image=IMAGE))
    for invalid_ip in INVALID_STATIC_IPS:
        with pytest.raises(ValidationError, match="container ip"):
            render_run_command(
                ContainerSpec(image=IMAGE, network=NETWORK, ip=invalid_ip)
            )
    with pytest.raises(ValidationError, match="requires network"):
        render_run_command(ContainerSpec(image=IMAGE, network="", ip=STATIC_IP))


def test_render_command_golden_bytes() -> None:
    spec = ContainerSpec(
        image=IMAGE,
        name=CONTAINER_NAME,
        command=("web", "instance"),
        network=NETWORK,
        platform="linux/amd64",
        publish=PUBLISH,
        env_file=".env",
        env_vars=REQUIRED_ENV,
        labels=(WATCHTOWER_DISABLE_LABEL,),
        volumes=("/data:/data",),
        healthcheck_cmd=HEALTHCHECK_CMD,
    )
    expected = (
        "docker run --platform=linux/amd64 -dit --restart unless-stopped "
        f"--network {NETWORK} -p {PUBLISH} "
        f"--health-cmd '{HEALTHCHECK_CMD}'{DEFAULT_HEALTHCHECK_OPTIONS} "
        "--env-file .env -e A=1 -e B=two "
        f"--name {CONTAINER_NAME} --label {WATCHTOWER_DISABLE_LABEL} "
        f"-v /data:/data {IMAGE} web instance"
    )
    assert render_run_command(spec) == expected
    one_shot = one_shot_command(
        ContainerSpec(
            image=IMAGE,
            command=("manage.py", "migrate"),
            network=NETWORK,
            platform="linux/amd64",
        ),
        workdir=WORKDIR,
    )
    assert one_shot == (
        f"cd {WORKDIR} && docker run --rm --network {NETWORK} "
        f"--platform=linux/amd64 --env-file container.env "
        f"{IMAGE} manage.py migrate"
    )


class FakeStream(io.BytesIO):
    def __init__(self, data: bytes = b"") -> None:
        super().__init__(data)
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1
        super().close()


class FakeProcess:
    def __init__(
        self,
        argv: Sequence[str],
        *,
        rc: int = 0,
        stderr: bytes = b"",
        hanging: bool = False,
    ) -> None:
        self.argv = list(argv)
        self.stdout = FakeStream(b"output")
        self.stderr = FakeStream(stderr)
        self.returncode: int | None = None if hanging else rc
        self.hanging = hanging
        self.terminated = False
        self.killed = False
        self.waits: list[float | None] = []

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self.waits.append(timeout)
        if self.returncode is None:
            if self.hanging:
                raise subprocess.TimeoutExpired(self.argv, timeout or 0)
            self.returncode = 0
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        if self.returncode is None:
            self.returncode = -15

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


class FakeStreamSsh:
    def __init__(
        self,
        result: RunResult | None = None,
        error: BaseException | None = None,
    ) -> None:
        self.result = result or RunResult(0, "", "")
        self.error = error
        self.command: str | None = None
        self.source_was_open = False

    def stream_to(
        self, command: str, source: object, *, timeout: float | None = None
    ) -> RunResult:
        del timeout
        self.command = command
        reader = source
        self.source_was_open = bool(reader and not reader.closed)  # type: ignore[attr-defined]
        if self.error is not None:
            raise self.error
        return self.result

    def run(self, *args: object, **kwargs: object) -> RunResult:
        del args, kwargs
        raise NotImplementedError

    def put(self, *args: object, **kwargs: object) -> None:
        del args, kwargs
        raise NotImplementedError

    def get(self, *args: object, **kwargs: object) -> None:
        del args, kwargs
        raise NotImplementedError

    def run_batch(self, *args: object, **kwargs: object) -> list[RunResult]:
        del args, kwargs
        raise NotImplementedError

    def close(self) -> None:
        return None


def _install_fake_popen(
    monkeypatch: pytest.MonkeyPatch, specs: Sequence[object]
) -> tuple[list[tuple[list[str], object]], list[FakeProcess]]:
    calls: list[tuple[list[str], object]] = []
    processes: list[FakeProcess] = []
    remaining = list(specs)

    def fake_popen(
        argv: Sequence[str],
        *,
        cwd: Path,
        stdin: object = None,
        stdout: object = None,
        stderr: object = None,
    ) -> FakeProcess:
        del cwd, stdout, stderr
        calls.append((list(argv), stdin))
        spec = remaining.pop(0)
        if isinstance(spec, BaseException):
            raise spec
        options = dict(spec) if isinstance(spec, dict) else {}
        process = FakeProcess(argv, **options)  # type: ignore[arg-type]
        processes.append(process)
        return process

    monkeypatch.setattr("deploy_kit.docker.subprocess.Popen", fake_popen)
    return calls, processes


def test_stream_image_success_and_custom_remote_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls, processes = _install_fake_popen(monkeypatch, [{}, {}])
    ssh = FakeStreamSsh()
    stream_image(
        ssh,
        IMAGE_REF,
        executor=CommandExecutor(tmp_path),
        compressor=Compressor.GZIP,
        remote_load_command="custom remote load",
    )
    assert [call[0] for call in calls] == [
        ["docker", "save", IMAGE],
        ["gzip", "-c"],
    ]
    assert calls[1][1] is processes[0].stdout
    assert ssh.command == "custom remote load"
    assert ssh.source_was_open
    assert processes[0].stdout.closed
    assert processes[1].stdout.closed
    assert processes[1].stderr.closed


def test_stream_image_compressor_start_failure_cleans_save(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls, processes = _install_fake_popen(
        monkeypatch, [{"hanging": True}, OSError("no compressor")]
    )
    ssh = FakeStreamSsh()
    with pytest.raises(CommandError) as caught:
        stream_image(
            ssh,
            IMAGE_REF,
            executor=CommandExecutor(tmp_path),
        )
    assert caught.value.command == "compress"
    assert caught.value.return_code == -1
    assert len(calls) == 2
    assert len(processes) == 1
    assert processes[0].terminated
    assert processes[0].stdout.closed
    assert ssh.command is None


def test_stream_image_reports_save_compression_and_remote_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    image = IMAGE_REF
    executor = CommandExecutor(tmp_path)

    _install_fake_popen(
        monkeypatch,
        [{"rc": 1, "stderr": b"save failed"}, {"rc": 0}],
    )
    with pytest.raises(CommandError) as caught:
        stream_image(
            FakeStreamSsh(),
            image,
            executor=executor,
        )
    assert caught.value.command == "docker save"
    assert caught.value.return_code == 1

    _install_fake_popen(
        monkeypatch,
        [
            {"rc": -13, "stderr": b"broken pipe"},
            {"rc": 1, "stderr": b"compressor failed"},
        ],
    )
    with pytest.raises(CommandError) as caught:
        stream_image(
            FakeStreamSsh(),
            image,
            executor=executor,
        )
    assert caught.value.command == "compress"
    assert caught.value.return_code == 1

    _install_fake_popen(
        monkeypatch,
        [
            {"rc": -13, "stderr": b"broken pipe"},
            {"rc": -13, "stderr": b"broken pipe"},
        ],
    )
    remote = FakeStreamSsh(result=RunResult(7, "", ""))
    with pytest.raises(CommandError) as caught:
        stream_image(
            remote,
            image,
            executor=executor,
            remote_load_command="remote load failed",
        )
    assert caught.value.command == "remote load failed"
    assert caught.value.return_code == 7


def test_stream_image_preserves_remote_exception(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_fake_popen(monkeypatch, [{}, {}])
    timeout = SshTimeoutError(30.0)
    with pytest.raises(SshTimeoutError) as caught:
        stream_image(
            FakeStreamSsh(error=timeout),
            IMAGE_REF,
            executor=CommandExecutor(tmp_path),
        )
    assert caught.value is timeout


def test_stream_image_reclaims_hanging_processes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _calls, processes = _install_fake_popen(
        monkeypatch, [{"hanging": True}, {"hanging": True}]
    )
    with pytest.raises(CommandError):
        stream_image(
            FakeStreamSsh(),
            IMAGE_REF,
            executor=CommandExecutor(tmp_path),
        )
    assert len(processes) == 2
    assert all(process.terminated for process in processes)
    assert all(process.stdout.closed for process in processes)
    assert all(process.stderr.closed for process in processes)
    assert all(10 in process.waits for process in processes)


def test_shared_container_defaults_and_docker_constants() -> None:
    assert DEFAULT_CONTAINER_NETWORK == "bridge"
    assert DOCKER_PULL_CMD == f"docker pull --platform={DEFAULT_CONTAINER_PLATFORM}"
    assert DOCKER_BUILD_CMD == (
        f"docker buildx build --platform={DEFAULT_CONTAINER_PLATFORM}"
    )
    assert WATCHTOWER_DISABLE_LABEL == ("com.centurylinklabs.watchtower.enable=false")
    container = EnvContainerConfigAbc()
    assert container.env_file is None
    assert container.network is None
    assert container.platform is None
    assert container.restart_policy is None
    env = EnvConfigAbc()
    assert env.container_env_file == DEFAULT_CONTAINER_ENV_FILE
    assert env.container_network == DEFAULT_CONTAINER_NETWORK
    assert env.container_platform == DEFAULT_CONTAINER_PLATFORM
    assert env.container_restart_policy == DEFAULT_CONTAINER_RESTART_POLICY
    spec = ContainerSpec(image=IMAGE)
    assert spec.name == ""
    assert spec.network == DEFAULT_CONTAINER_NETWORK
    assert spec.platform == DEFAULT_CONTAINER_PLATFORM
    assert spec.env_file == DEFAULT_CONTAINER_ENV_FILE
    assert spec.publish == ""
    assert spec.healthcheck_cmd == ""
    assert spec.restart_policy == DEFAULT_CONTAINER_RESTART_POLICY
    mapped = ContainerSpec.from_config(
        EnvContainerConfigAbc(),
        image=IMAGE,
        name=CONTAINER_NAME,
        env_file=DEFAULT_CONTAINER_ENV_FILE,
        network=DEFAULT_CONTAINER_NETWORK,
        platform=DEFAULT_CONTAINER_PLATFORM,
        restart_policy=DEFAULT_CONTAINER_RESTART_POLICY,
    )
    assert mapped == ContainerSpec(image=IMAGE, name=CONTAINER_NAME)


@pytest.mark.parametrize("compressor", (INVALID_COMPRESSOR, STRING_COMPRESSOR))
def test_stream_image_rejects_non_enum_compressor_before_start(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    compressor: str,
) -> None:
    calls, processes = _install_fake_popen(monkeypatch, [])
    with pytest.raises(ValidationError, match="unsupported compressor"):
        stream_image(
            FakeStreamSsh(),
            IMAGE_REF,
            executor=CommandExecutor(tmp_path),
            compressor=compressor,  # type: ignore[arg-type]
        )
    assert calls == []
    assert processes == []


def test_pull_image_pulls_primary_and_extra_tags_in_order() -> None:
    executor = RecordingExecutor()
    pull_image(
        RecordingSession(),
        IMAGE_REF,
        executor=executor,
        extra_tags=(EXTRA_IMAGE_REF,),
    )
    platform = f"--platform={DEFAULT_CONTAINER_PLATFORM} "
    assert executor.calls == [
        ("remote", f"docker pull {platform}{IMAGE_REF.full_name()}", True, True),
        ("remote", f"docker pull {platform}{EXTRA_IMAGE_REF.full_name()}", True, True),
    ]
    assert executor.remote_timeouts == [None, None]


def test_pull_image_platform_and_options() -> None:
    executor = RecordingExecutor()
    pull_image(
        RecordingSession(),
        IMAGE_REF,
        executor=executor,
        platform=CUSTOM_PLATFORM,
        timeout=PULL_TIMEOUT,
        quiet=False,
    )
    assert executor.calls == [
        (
            "remote",
            f"docker pull --platform={CUSTOM_PLATFORM} {IMAGE_REF.full_name()}",
            True,
            False,
        )
    ]
    assert executor.remote_timeouts == [PULL_TIMEOUT]

    empty_platform = RecordingExecutor()
    pull_image(
        RecordingSession(),
        IMAGE_REF,
        executor=empty_platform,
        platform=EMPTY_PLATFORM,
    )
    assert empty_platform.calls == [
        ("remote", f"docker pull {IMAGE_REF.full_name()}", True, True)
    ]
    assert empty_platform.remote_timeouts == [None]


def test_pull_image_propagates_remote_failure() -> None:
    executor = RecordingExecutor(remote_results=[RunResult(1, "", "denied")])
    with pytest.raises(CommandError, match="rc=1"):
        pull_image(RecordingSession(), IMAGE_REF, executor=executor)


def test_local_image_tag_helpers() -> None:
    executor = RecordingExecutor([RunResult(0, f"{TAG_ONE}\n{TAG_TWO}\n", "")])
    assert list_local_image_tags(IMAGE_REPO, executor=executor) == (TAG_ONE, TAG_TWO)
    assert executor.calls[0] == (
        "local",
        ["docker", "image", "ls", "--format", "{{.Tag}}", IMAGE_REPO],
        True,
        True,
    )
    remove_executor = RecordingExecutor([RunResult(0, "", ""), RunResult(1, "", "")])
    assert remove_local_image_tags(
        IMAGE_REPO, (TAG_ONE, TAG_TWO), executor=remove_executor
    ) == (TAG_ONE,)
    assert remove_executor.calls[0] == (
        "local",
        ["docker", "image", "rm", f"{IMAGE_REPO}:{TAG_ONE}"],
        False,
        True,
    )
    assert remove_executor.calls[1] == (
        "local",
        ["docker", "image", "rm", f"{IMAGE_REPO}:{TAG_TWO}"],
        False,
        True,
    )
    with pytest.raises(ValidationError, match="image repository"):
        list_local_image_tags("", executor=executor)
    with pytest.raises(ValidationError, match="image tag"):
        remove_local_image_tags(IMAGE_REPO, ("bad tag",), executor=remove_executor)


def test_stop_containers_batches_stops_and_reports_failures() -> None:
    session = RecordingSession(
        batch_responses=[RunResult(0, "", ""), RunResult(1, "", "missing")]
    )
    results = stop_containers(session, (CONTAINER_NAME, TASKS_NAME), timeout=None)
    assert session.batches == [
        (
            [
                f"docker container stop {CONTAINER_NAME}",
                f"docker container stop {TASKS_NAME}",
            ],
            None,
        )
    ]
    assert [(item.name, item.ok) for item in results] == [
        (CONTAINER_NAME, True),
        (TASKS_NAME, False),
    ]
    assert stop_containers(session, ()) == ()
    with pytest.raises(ValidationError, match="container name"):
        stop_containers(session, ("bad name",))
    assert len(session.batches) == 1
