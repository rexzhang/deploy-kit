"""Tests for Docker command rendering and observability parsing."""

import json

import pytest

from deploy_kit.docker import (
    ContainerRunSpec,
    container_run_command,
    format_container_stats,
    format_container_statuses,
    parse_container_stats,
    parse_container_statuses,
    recreate_container,
)
from deploy_kit.runner import Runner
from deploy_kit.ssh import RunResult

CONTAINER_NAME = "demo-dev-web"
TASKS_NAME = "demo-dev-tasks"
DB_CONTAINER_NAME = "demo-dev-db"
IMAGE = "registry.example.com/example/demo:dev"
NETWORK = "server"
WATCHTOWER_LABEL = "com.centurylinklabs.watchtower.enable=false"
WORKDIR = "/srv/app"
PUBLISH = "0.0.0.0:20101:8000"
HEALTHCHECK_CMD = "python -m scripts.healthcheck_web"
OTHER_CONTAINER_NAME = "other"
INVALID_OUTPUT = "not-json\n"
REQUIRED_ENV = (("A", "1"), ("B", "two"))


def test_container_run_command_renders_spec() -> None:
    spec = ContainerRunSpec(
        name=CONTAINER_NAME,
        image=IMAGE,
        network=NETWORK,
        command="web",
        publish=PUBLISH,
        env_vars=REQUIRED_ENV,
        healthcheck_cmd=HEALTHCHECK_CMD,
        labels=(WATCHTOWER_LABEL,),
    )
    command = container_run_command(spec)
    assert command.startswith(
        "docker run --platform=linux/amd64 -dit --restart unless-stopped --network server"
    )
    assert f"-p {PUBLISH}" in command
    assert f"--health-cmd '{HEALTHCHECK_CMD}'" in command
    assert "--env-file .env -e A=1 -e B=two" in command
    assert f"--name {CONTAINER_NAME} --label {WATCHTOWER_LABEL}" in command
    assert command.endswith(f" {IMAGE} web")


def test_parse_and_format_container_statuses() -> None:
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
    assert statuses[0].ports == "0.0.0.0:20101->8000/tcp"
    assert statuses[1].state == "missing"
    rendered = format_container_statuses(statuses)
    assert "ROLE" in rendered and TASKS_NAME in rendered

    with pytest.raises(RuntimeError, match="invalid docker ps output"):
        parse_container_statuses(INVALID_OUTPUT, {"web": CONTAINER_NAME})


def test_parse_and_format_container_stats() -> None:
    output = json.dumps(
        {
            "Name": DB_CONTAINER_NAME,
            "CPUPerc": "45.00%",
            "MemUsage": "2GiB / 4GiB",
            "MemPerc": "50.00%",
            "NetIO": "3MB / 4MB",
            "BlockIO": "5MB / 6MB",
            "PIDs": "12",
        }
    )
    stats = parse_container_stats(output)
    assert stats[0].name == DB_CONTAINER_NAME
    assert "CPU %" in format_container_stats(stats)

    with pytest.raises(RuntimeError, match="invalid docker stats output"):
        parse_container_stats(INVALID_OUTPUT)


def test_recreate_container_runs_stop_rm_run() -> None:
    commands: list[str] = []

    class FakeSsh:
        def run(self, command: str, timeout: float) -> RunResult:
            commands.append(command)
            return RunResult(0, "", "")

    spec = ContainerRunSpec(
        name=CONTAINER_NAME,
        image=IMAGE,
        network=NETWORK,
        command="web",
    )
    recreate_container(FakeSsh(), spec, workdir=WORKDIR)  # type: ignore[arg-type]
    assert commands == [
        f"docker container stop {CONTAINER_NAME}",
        f"docker container rm {CONTAINER_NAME}",
        f"cd {WORKDIR} && docker run --platform=linux/amd64 -dit --restart unless-stopped --network {NETWORK} --env-file .env --name {CONTAINER_NAME} {IMAGE} web",
    ]


def test_recreate_container_uses_injected_runner() -> None:
    commands: list[str] = []

    def fake_warn(conn: object, command: str, *, timeout: float = 30.0) -> RunResult:
        del conn, timeout
        commands.append(f"warn:{command}")
        return RunResult(0, "", "")

    def fake_checked(conn: object, command: str, *, timeout: float = 30.0) -> RunResult:
        del conn, timeout
        commands.append(f"checked:{command}")
        return RunResult(0, "", "")

    def fake_output(conn: object, command: str, *, timeout: float = 60.0) -> str:
        del conn, command, timeout
        return ""

    runner = Runner(
        run_warn=fake_warn,
        run_checked=fake_checked,
        remote_output=fake_output,
    )
    spec = ContainerRunSpec(
        name=CONTAINER_NAME,
        image=IMAGE,
        network=NETWORK,
        command="web",
    )
    recreate_container(object(), spec, runner=runner)  # type: ignore[arg-type]
    assert commands == [
        f"warn:docker container stop {CONTAINER_NAME}",
        f"warn:docker container rm {CONTAINER_NAME}",
        f"checked:docker run --platform=linux/amd64 -dit --restart unless-stopped --network {NETWORK} --env-file .env --name {CONTAINER_NAME} {IMAGE} web",
    ]
