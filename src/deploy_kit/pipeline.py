"""Composable build, delivery and container deployment environments.

Repository guide: https://github.com/rexzhang/deploy-kit/blob/main/docs/containers.md
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from deploy_kit.config import (
    ContainerDeliveryConfigAbc,
    DeliveryMode,
    DeployConfigAbc,
    EnvConfigAbc,
    render_command_template,
)
from deploy_kit.docker import (
    ContainerSpec,
    ImageRef,
    build_image,
    pull_image,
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
    "build_env",
    "deploy_env",
    "recreate_env_containers",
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


def _delivery_behaviour(delivery: ContainerDeliveryConfigAbc) -> _DeliveryBehaviour:
    mode = delivery.mode
    if not isinstance(mode, DeliveryMode):
        raise ConfigError("container.delivery.mode: invalid value")
    return _DeliveryBehaviour(mode)


@dataclass(frozen=True, slots=True)
class _EnvPlan:
    project: DeployConfigAbc[Any]
    config: EnvConfigAbc[Any]
    image: ImageRef
    delivery: ContainerDeliveryConfigAbc
    behaviour: _DeliveryBehaviour
    target: SshTarget | None
    pull: bool
    restart_command: str | None
    specs: tuple[ContainerSpec, ...]
    post_commands: tuple[str, ...]


def _emit(callback: Milestone | None, event: str) -> None:
    if callback is not None:
        callback(event)


def build_env(
    project: DeployConfigAbc[Any],
    *,
    executor: Executor,
    extra_build_args: Mapping[str, str] | None = None,
    extra_tags: Sequence[ImageRef] = (),
    on_milestone: Milestone | None = None,
) -> ImageRef:
    """Build the project image for the selected environment.

    Derives the image reference from the environment registry, delegates to
    ``build_image`` with optional extra arguments/tags, emits the ``build``
    milestone when requested, and returns the image reference. No push or
    remote connection occurs here.
    """
    image = ImageRef.for_env(project.registry, project.env.name)
    build_image(
        project.container.build,
        image,
        executor=executor,
        extra_build_args=extra_build_args,
        extra_tags=extra_tags,
    )
    _emit(on_milestone, "build")
    return image


def _container_spec(
    config: EnvConfigAbc[Any], image: ImageRef, container_name: str
) -> ContainerSpec:
    return ContainerSpec.from_config(
        config.containers[container_name], image=image.full_name()
    )


def _validated_container_specs(
    config: EnvConfigAbc[Any],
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


def recreate_env_containers(
    project: DeployConfigAbc[Any],
    image: ImageRef,
    *,
    executor: Executor,
    conn: SshSession | None = None,
    names: Sequence[str] | None = None,
) -> None:
    """Recreate selected configured containers for an environment.

    Defaults to all configured containers. Resolves delivery from
    ``project.delivery``, requires a connection for non-local delivery, verifies
    selected names exist, and renders/validates every spec before the first
    stop. Containers are recreated sequentially through ``recreate_container``.
    """
    config = project.env
    selected_names = list(names) if names is not None else list(config.containers)
    behaviour = _delivery_behaviour(project.delivery)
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
    project: DeployConfigAbc[Any],
    config: EnvConfigAbc[Any],
    image: ImageRef,
    command: str,
) -> str:
    return render_command_template(
        command,
        project=project.name,
        env=config.name,
        workpath=config.workpath,
        image=image.full_name(),
        containers=config.containers,
    )


def _build_env_plan(
    project: DeployConfigAbc[Any],
    image: ImageRef,
) -> _EnvPlan:
    config = project.env
    delivery = project.delivery
    behaviour = _delivery_behaviour(delivery)
    pull = behaviour.pull and delivery.remote_pull
    specs = (
        _validated_container_specs(config, image, list(config.containers))
        if config.containers
        else ()
    )
    restart_command = (
        _render(project, config, image, delivery.restart_command)
        if delivery.restart_command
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
        raise ConfigError(f"env.{config.name}: SSH target is required")
    return _EnvPlan(
        project=project,
        config=config,
        image=image,
        delivery=delivery,
        behaviour=behaviour,
        target=target,
        pull=pull,
        restart_command=restart_command,
        specs=specs,
        post_commands=post_commands,
    )


def _execute_env_command(
    config: EnvConfigAbc[Any],
    rendered: str,
    *,
    behaviour: _DeliveryBehaviour,
    executor: Executor,
    conn: SshSession | None,
) -> None:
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


def deploy_env(
    project: DeployConfigAbc[Any],
    image: ImageRef,
    *,
    executor: Executor,
    connect: Callable[[SshTarget], SshSession] = SshConnection,
    on_milestone: Milestone | None = None,
) -> None:
    """Deliver and deploy an image according to the environment plan.

    The complete plan is validated before any push or connection: delivery
    mode, container specs/renderability, restart template, and post-deploy
    commands. Registry mode pushes; stream mode streams; registry delivery
    pulls remotely only when enabled. The SSH connection is opened lazily and
    closed in ``finally``. A configured ``restart_command`` runs instead of
    recreating containers; otherwise configured containers are recreated.

    Milestones passed to ``on_milestone`` are ``push``, ``stream``, ``pull``,
    ``deploy`` (restart command), ``recreate``, and ``post`` as applicable.
    Configuration errors occur before side effects; command and SSH failures
    propagate.
    """
    plan = _build_env_plan(project, image)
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
                compressor=plan.delivery.compressor,
                remote_load_command=plan.delivery.remote_load_command,
            )
            _emit(on_milestone, "stream")
        elif plan.pull and connection is not None:
            pull_image(
                connection,
                image,
                executor=executor,
                platform=plan.delivery.remote_pull_platform,
            )
            _emit(on_milestone, "pull")
        if plan.restart_command is not None:
            _execute_env_command(
                plan.config,
                plan.restart_command,
                behaviour=plan.behaviour,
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
            _execute_env_command(
                plan.config,
                command,
                behaviour=plan.behaviour,
                executor=executor,
                conn=connection,
            )
        if plan.post_commands:
            _emit(on_milestone, "post")
    finally:
        if connection is not None:
            connection.close()
