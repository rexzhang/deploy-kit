"""Shared Click CLI base for deploy-kit consumer deployment tools.

Repository guide: https://github.com/rexzhang/deploy-kit/blob/main/docs/cli.md
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from dataclasses import field, make_dataclass
from pathlib import Path
from typing import Annotated, Any, TypeVar

import click
from dataclass_click import dataclass_click, option

from deploy_kit.config import DeployConfigAbc, DeployEnv
from deploy_kit.errors import DeployError, ValidationError
from deploy_kit.execution import redact_secrets

__all__ = ["DeployCli", "DeployEnvChoice"]

_TConfig = TypeVar("_TConfig", bound=DeployConfigAbc[Any])


def _validate_env_choices(choices: Sequence[DeployEnv]) -> tuple[DeployEnv, ...]:
    envs = tuple(choices)
    if not envs:
        raise ValidationError("env_choices: required")
    if any(not isinstance(item, DeployEnv) for item in envs):
        raise ValidationError("env_choices: invalid value")
    if len(set(envs)) != len(envs):
        raise ValidationError("env_choices: duplicate value")
    return envs


class DeployEnvChoice(click.Choice[str]):
    """Click choice type limited to a subset of ``DeployEnv`` values."""

    def __init__(self, choices: Sequence[DeployEnv]) -> None:
        self.env_choices = _validate_env_choices(choices)
        super().__init__([item.value for item in self.env_choices])

    def convert(
        self,
        value: Any,
        param: click.Parameter | None,
        ctx: click.Context | None,
    ) -> DeployEnv:
        if isinstance(value, DeployEnv):
            selected = value.value
        else:
            selected = value
        converted = super().convert(selected, param, ctx)
        return DeployEnv(converted)


class DeployCli(click.Group):
    """Shared chainable deployment CLI group.

    The group owns the common ``--env`` option, config loading into
    ``ctx.obj``, help-without-config behavior, and the single error boundary
    used by consumer deployment tools.
    """

    def __init__(
        self,
        *,
        config_cls: type[_TConfig],
        config_path: Path,
        env_choices: Sequence[DeployEnv],
        default_env: DeployEnv,
        help: str,
        name: str = "deploy",
    ) -> None:
        choices = _validate_env_choices(env_choices)
        if not isinstance(default_env, DeployEnv):
            raise ValidationError("default_env: invalid value")
        if default_env not in choices:
            raise ValidationError("default_env: not in env_choices")
        self.config_cls = config_cls
        self.config_path = config_path

        env_args_type = make_dataclass(
            "EnvArgs",
            [
                (
                    "env",
                    Annotated[
                        DeployEnv,
                        option(
                            type=DeployEnvChoice(choices),
                            default=default_env.value,
                            show_default=True,
                            help="Deployment environment from deploy.toml.",
                        ),
                    ],
                    field(default=default_env),
                )
            ],
        )

        def _callback(ctx: click.Context, args: Any) -> None:
            if ctx.invoked_subcommand is None:
                click.echo(ctx.get_help())
                return
            ctx.obj = self.config_cls.from_toml(
                self.config_path,
                env=args.env.value,
            )

        callback: Any = dataclass_click(env_args_type, kw_name="args")(
            click.pass_context(_callback)
        )
        params = list(getattr(callback, "__click_params__", ()))
        super().__init__(
            name=name,
            callback=callback,
            params=list(reversed(params)),
            chain=True,
            invoke_without_command=True,
            help=help,
        )

    def main(
        self,
        args: Sequence[str] | None = None,
        prog_name: str | None = None,
        complete_var: str | None = None,
        standalone_mode: bool = True,
        **extra: Any,
    ) -> Any:
        """Run Click with the shared deployment error boundary."""
        try:
            return super().main(
                args=args,
                prog_name=prog_name,
                complete_var=complete_var,
                standalone_mode=standalone_mode,
                **extra,
            )
        except (
            DeployError,
            RuntimeError,
            OSError,
            subprocess.CalledProcessError,
        ) as exc:
            print(
                f"[fail] deploy aborted: {redact_secrets(str(exc))}",
                file=sys.stderr,
            )
            raise SystemExit(1) from exc
