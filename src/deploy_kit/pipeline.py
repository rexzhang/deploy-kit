"""Composable build, delivery and container deployment stages."""

from __future__ import annotations

import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from deploy_kit.config import (
    DeliveryMode,
    ProjectConfig,
    StageConfig,
    render_command_template,
)
from deploy_kit.docker import (
    ContainerSpec,
    ImageRef,
    build_image,
    push_image,
    recreate_container,
    render_run_command,
    stream_image,
)
from deploy_kit.errors import ConfigError
from deploy_kit.execution import Executor
from deploy_kit.paths import path_expr
from deploy_kit.ssh import SshConnection, SshSession, SshTarget

__all__ = [
    "build_stage",
    "deploy_stage",
    "recreate_stage_containers",
]

Milestone = Callable[[str], None]


@dataclass(frozen=True, slots=True)
class _DeliveryBehaviour:
    mode: DeliveryMode

    @property
    def is_local(self) -> bool:
        return self.mode is DeliveryMode.LOCAL

    @property
    def push(self) -> bool:
        return self.mode is DeliveryMode.REGISTRY

    @property
    def stream(self) -> bool:
        return self.mode is DeliveryMode.STREAM

    @property
    def pull(self) -> bool:
        return self.mode is DeliveryMode.REGISTRY

    @property
    def always_remote(self) -> bool:
        return self.mode is DeliveryMode.STREAM


def _delivery_behaviour(config: StageConfig) -> _DeliveryBehaviour:
    mode = config.delivery.mode
    if not isinstance(mode, DeliveryMode):
        raise ConfigError("delivery.mode: invalid value")
    return _DeliveryBehaviour(mode)


@dataclass(frozen=True, slots=True)
class _StagePlan:
    project: ProjectConfig
    config: StageConfig
    image: ImageRef
    behaviour: _DeliveryBehaviour
    target: SshTarget | None
    pull: bool
    restart_command: str | None
    specs: tuple[ContainerSpec, ...]
    post_commands: tuple[str, ...]


def _emit(callback: Milestone | None, event: str) -> None:
    if callback is not None:
        callback(event)


def build_stage(
    project: ProjectConfig,
    stage: str,
    *,
    executor: Executor,
    extra_build_args: Mapping[str, str] | None = None,
    extra_tags: Sequence[ImageRef] = (),
    on_milestone: Milestone | None = None,
) -> ImageRef:
    project.stage(stage)
    if project.build is None:
        raise ConfigError("build: build configuration is required")
    registry = project.resolve_registry(stage)
    image = ImageRef.for_stage(registry, stage)
    build_image(
        project.build,
        image,
        executor=executor,
        extra_build_args=extra_build_args,
        extra_tags=extra_tags,
    )
    _emit(on_milestone, "build")
    return image


def _container_spec(
    config: StageConfig, image: ImageRef, container_name: str
) -> ContainerSpec:
    return ContainerSpec.from_config(
        config.containers[container_name], image=image.full_name()
    )


def _validated_container_specs(
    config: StageConfig,
    image: ImageRef,
    container_names: Sequence[str],
) -> tuple[ContainerSpec, ...]:
    missing = [name for name in container_names if name not in config.containers]
    if missing:
        raise ConfigError(f"containers.{missing[0]}: unknown container")
    specs = tuple(_container_spec(config, image, name) for name in container_names)
    for spec in specs:
        if not spec.name:
            raise ConfigError("container.name: required")
        render_run_command(spec, workdir=config.workpath or None)
    return specs


def recreate_stage_containers(
    config: StageConfig,
    image: ImageRef,
    *,
    executor: Executor,
    conn: SshSession | None = None,
    names: Sequence[str] | None = None,
) -> None:
    selected_names = list(names) if names is not None else list(config.containers)
    behaviour = _delivery_behaviour(config)
    if not behaviour.is_local and conn is None:
        raise ConfigError("delivery: SSH connection is required for remote containers")
    specs = _validated_container_specs(config, image, selected_names)
    for spec in specs:
        recreate_container(
            None if behaviour.is_local else conn,
            spec,
            executor=executor,
            workdir=config.workpath or None,
        )


def _render(
    project: ProjectConfig,
    config: StageConfig,
    image: ImageRef,
    command: str,
) -> str:
    return render_command_template(
        command,
        project=project.name,
        stage=config.name,
        workpath=config.workpath,
        image=image.full_name(),
        containers=config.containers,
    )


def _build_stage_plan(
    project: ProjectConfig,
    stage: str,
    image: ImageRef,
) -> _StagePlan:
    config = project.stage(stage)
    behaviour = _delivery_behaviour(config)
    pull = behaviour.pull and config.delivery.remote_pull
    specs = (
        _validated_container_specs(config, image, list(config.containers))
        if config.containers
        else ()
    )
    restart_command = (
        _render(project, config, image, config.delivery.restart_command)
        if config.delivery.restart_command
        else None
    )
    post_commands = tuple(
        _render(project, config, image, command)
        for command in config.post_deploy_commands
    )
    needs_remote = (
        behaviour.always_remote
        or pull
        or (
            not behaviour.is_local
            and (restart_command is not None or bool(specs) or bool(post_commands))
        )
    )
    target = config.to_ssh_target() if needs_remote else None
    if needs_remote and target is None:
        raise ConfigError(f"env.{stage}: SSH target is required")
    return _StagePlan(
        project=project,
        config=config,
        image=image,
        behaviour=behaviour,
        target=target,
        pull=pull,
        restart_command=restart_command,
        specs=specs,
        post_commands=post_commands,
    )


def _execute_stage_command(
    config: StageConfig,
    rendered: str,
    *,
    executor: Executor,
    conn: SshSession | None,
) -> None:
    behaviour = _delivery_behaviour(config)
    if behaviour.is_local:
        local_cwd = executor.cwd
        if config.workpath:
            local_cwd = Path(config.workpath).expanduser()
        executor.local(rendered, cwd=local_cwd)
        return
    if conn is None:
        raise ConfigError("delivery: SSH connection is required")
    full = rendered
    if config.workpath:
        full = f"cd {path_expr(config.workpath)} && {rendered}"
    executor.remote(conn, full, timeout=None)


def deploy_stage(
    project: ProjectConfig,
    stage: str,
    image: ImageRef,
    *,
    executor: Executor,
    connect: Callable[[SshTarget], SshSession] = SshConnection,
    on_milestone: Milestone | None = None,
) -> None:
    plan = _build_stage_plan(project, stage, image)
    if plan.behaviour.push:
        push_image(image, executor=executor)
        _emit(on_milestone, "push")
    connection: SshSession | None = None
    if plan.target is not None:
        connection = connect(plan.target)
    try:
        if plan.behaviour.stream and connection is not None:
            stream_image(
                connection,
                image,
                executor=executor,
                compressor=plan.config.delivery.compressor,
                remote_load_command=plan.config.delivery.remote_load_command,
            )
            _emit(on_milestone, "stream")
        elif plan.pull and connection is not None:
            pull_tokens = ["docker", "pull"]
            if plan.config.delivery.remote_pull_platform:
                pull_tokens.append(
                    f"--platform={plan.config.delivery.remote_pull_platform}"
                )
            pull_tokens.append(image.full_name())
            executor.remote(connection, shlex.join(pull_tokens), timeout=None)
            _emit(on_milestone, "pull")
        if plan.restart_command is not None:
            _execute_stage_command(
                plan.config,
                plan.restart_command,
                executor=executor,
                conn=connection,
            )
            _emit(on_milestone, "deploy")
        elif plan.specs:
            for spec in plan.specs:
                recreate_container(
                    None if plan.behaviour.is_local else connection,
                    spec,
                    executor=executor,
                    workdir=plan.config.workpath or None,
                )
            _emit(on_milestone, "recreate")
        for command in plan.post_commands:
            _execute_stage_command(
                plan.config,
                command,
                executor=executor,
                conn=connection,
            )
        if plan.post_commands:
            _emit(on_milestone, "post")
    finally:
        if connection is not None:
            connection.close()
