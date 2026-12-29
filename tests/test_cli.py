"""Shared CLI base tests using the installed deploy-kit package."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import click
import pytest
from click.testing import CliRunner

from deploy_kit.cli import DeployCli, DeployEnvChoice
from deploy_kit.config import (
    DeployConfigAbc,
    DeployEnv,
    EnvConfigAbc,
    EnvContainerConfigAbc,
)
from deploy_kit.errors import ValidationError

CONFIG_NAME = "deploy.toml"
PROG_NAME = "deploy"
HELP_TEXT = "Test deployment tool."
DEV = DeployEnv.DEV.value
TEST = DeployEnv.TEST.value
PRD = DeployEnv.PRD.value
CHAIN_FIRST = "first"
CHAIN_SECOND = "second"
FAIL_COMMAND = "fail"
BOOM = "boom"
SECRET = "supersecret"
SECRET_MESSAGE = f"postgresql://user:{SECRET}@db.example/app"
REDACTED_FRAGMENT = "***"
EXPECTED_CHOICES = "[dev|test]"


@dataclass(frozen=True, slots=True)
class EnvConfig(EnvConfigAbc[EnvContainerConfigAbc]):
    containers: dict[str, EnvContainerConfigAbc] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Config(DeployConfigAbc[EnvConfig]):
    env: EnvConfig = field(default_factory=EnvConfig)


def _write_config(path: Path, *envs: str) -> Path:
    path.write_text(
        "\n".join(f"[env.{env_name}]" for env_name in envs) + "\n",
        encoding="utf-8",
    )
    return path


def _make_cli(
    config_path: Path,
    *,
    env_choices: tuple[DeployEnv, ...] = (DeployEnv.DEV, DeployEnv.TEST),
    default_env: DeployEnv = DeployEnv.DEV,
) -> DeployCli:
    return DeployCli(
        config_cls=Config,
        config_path=config_path,
        env_choices=env_choices,
        default_env=default_env,
        help=HELP_TEXT,
    )


def test_help_lists_only_declared_environment_subset(tmp_path: Path) -> None:
    cli = _make_cli(_write_config(tmp_path / CONFIG_NAME, DEV, TEST))
    result = CliRunner().invoke(cli, ["--help"])
    assert result.exit_code == 0
    assert f"--env {EXPECTED_CHOICES}" in result.output
    assert "local" not in result.output
    assert "uat" not in result.output
    assert PRD not in result.output


def test_deploy_env_choice_rejects_unknown_and_outside_subset() -> None:
    choice = DeployEnvChoice((DeployEnv.DEV, DeployEnv.TEST))
    assert choice.convert("dev", None, None) is DeployEnv.DEV
    assert choice.convert(DeployEnv.TEST, None, None) is DeployEnv.TEST
    with pytest.raises(click.BadParameter):
        choice.convert(PRD, None, None)
    with pytest.raises(click.BadParameter):
        choice.convert("staging", None, None)


def test_invalid_environment_choice_is_rejected_by_click(tmp_path: Path) -> None:
    cli = _make_cli(_write_config(tmp_path / CONFIG_NAME, DEV, TEST))

    @cli.command("build")
    @click.pass_obj
    def build(cfg: Config) -> None:
        del cfg

    for invalid in (PRD, "staging"):
        result = CliRunner().invoke(cli, ["--env", invalid, "build"])
        assert result.exit_code == 2
        assert "Invalid value" in result.output


def test_default_and_explicit_environment_load_config_into_ctx(tmp_path: Path) -> None:
    cli = _make_cli(_write_config(tmp_path / CONFIG_NAME, DEV, TEST))
    seen: list[tuple[str, bool]] = []

    @cli.command("inspect")
    @click.pass_obj
    def inspect(cfg: Config) -> None:
        seen.append((cfg.env.name, isinstance(cfg, Config)))

    assert CliRunner().invoke(cli, ["inspect"]).exit_code == 0
    assert seen[-1] == (DEV, True)
    assert CliRunner().invoke(cli, ["--env", TEST, "inspect"]).exit_code == 0
    assert seen[-1] == (TEST, True)
    assert isinstance(cli.params[0].type, DeployEnvChoice)


def test_no_command_and_top_level_help_do_not_load_config(tmp_path: Path) -> None:
    class NeverLoadConfig:
        @classmethod
        def from_toml(cls, *args: object, **kwargs: object) -> Any:
            raise AssertionError("config must not be loaded")

    cli = _make_cli(tmp_path / CONFIG_NAME)
    cli.config_cls = NeverLoadConfig  # type: ignore[assignment]

    no_args = CliRunner().invoke(cli, [])
    top_help = CliRunner().invoke(cli, ["--help"])
    assert no_args.exit_code == 0
    assert top_help.exit_code == 0
    assert "Usage" in no_args.output
    assert "Usage" in top_help.output


def test_subcommand_help_loads_config(tmp_path: Path) -> None:
    cli = _make_cli(_write_config(tmp_path / CONFIG_NAME, DEV, TEST))

    @cli.command("build")
    @click.pass_obj
    def build(cfg: Config) -> None:
        del cfg

    result = CliRunner().invoke(cli, ["build", "--help"])
    assert result.exit_code == 0
    assert "Usage" in result.output


def test_chain_commands_share_loaded_config(tmp_path: Path) -> None:
    cli = _make_cli(_write_config(tmp_path / CONFIG_NAME, DEV, TEST))
    seen: list[str] = []

    @cli.command(CHAIN_FIRST)
    @click.pass_obj
    def first(cfg: Config) -> None:
        seen.append(f"{CHAIN_FIRST}:{cfg.env.name}")

    @cli.command(CHAIN_SECOND)
    @click.pass_obj
    def second(cfg: Config) -> None:
        seen.append(f"{CHAIN_SECOND}:{cfg.env.name}")

    result = CliRunner().invoke(cli, ["--env", TEST, CHAIN_FIRST, CHAIN_SECOND])
    assert result.exit_code == 0
    assert seen == [f"{CHAIN_FIRST}:{TEST}", f"{CHAIN_SECOND}:{TEST}"]


def test_deploy_cli_rejects_invalid_choices() -> None:
    path = Path("deploy.toml")
    cases = [
        ((), DeployEnv.DEV),
        ((DeployEnv.DEV, DeployEnv.DEV), DeployEnv.DEV),
        (("dev",), DeployEnv.DEV),
        ((DeployEnv.DEV,), DeployEnv.TEST),
        ((DeployEnv.DEV,), "dev"),
    ]
    for choices, default_env in cases:
        with pytest.raises(ValidationError):
            DeployCli(
                config_cls=Config,
                config_path=path,
                env_choices=choices,  # type: ignore[arg-type]
                default_env=default_env,  # type: ignore[arg-type]
                help=HELP_TEXT,
            )


def test_main_redacts_errors_and_exits_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = _make_cli(_write_config(tmp_path / CONFIG_NAME, DEV, TEST))

    @cli.command(FAIL_COMMAND)
    @click.pass_obj
    def fail(cfg: Config) -> None:
        del cfg
        raise RuntimeError(SECRET_MESSAGE)

    with pytest.raises(SystemExit) as caught:
        cli.main(args=["--env", DEV, FAIL_COMMAND], prog_name=PROG_NAME)
    assert caught.value.code == 1
    captured = capsys.readouterr()
    assert "[fail] deploy aborted:" in captured.err
    assert SECRET not in captured.err
    assert REDACTED_FRAGMENT in captured.err


def test_main_keeps_click_usage_exit_code_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = _make_cli(_write_config(tmp_path / CONFIG_NAME, DEV, TEST))
    with pytest.raises(SystemExit) as caught:
        cli.main(args=["--env", PRD], prog_name=PROG_NAME)
    assert caught.value.code == 2
    captured = capsys.readouterr()
    assert "Invalid value" in captured.err


def test_main_forwards_standalone_mode_false(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = _make_cli(_write_config(tmp_path / CONFIG_NAME, DEV, TEST))

    @cli.command(FAIL_COMMAND)
    @click.pass_obj
    def fail(cfg: Config) -> None:
        del cfg
        raise OSError(BOOM)

    with pytest.raises(SystemExit) as caught:
        cli.main(
            args=["--env", DEV, FAIL_COMMAND],
            prog_name=PROG_NAME,
            standalone_mode=False,
        )
    assert caught.value.code == 1
    captured = capsys.readouterr()
    assert f"[fail] deploy aborted: {BOOM}" in captured.err
