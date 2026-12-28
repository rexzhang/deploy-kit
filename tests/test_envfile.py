"""Tests for remote .env manipulation helpers."""

import pytest

from deploy_kit.envfile import (
    env_set_command,
    read_remote_env_value,
    redis_location_with_db,
    validate_env_key,
    validate_env_value,
)
from deploy_kit.errors import EnvFileError, ValidationError
from deploy_kit.ssh import RunResult
from tests.fakes import RecordingSession

REDIS_HOST = "redis.example"
REDIS_PORT = 6379
SSL_PASSWORD = "pw"
REDIS_URL = f"redis://{REDIS_HOST}:{REDIS_PORT}/9"
REDIS_URL_SSL = f"rediss://:{SSL_PASSWORD}@{REDIS_HOST}:{REDIS_PORT + 1}/0?ssl=1"
REDIS_DB = 11
WORKPATH = "/srv/app"
ENV_KEY = "CACHES_AUTO_COMPLETE_LOCATION"
DEFAULT_LOCATION_KEY = "CACHES_DEFAULT_LOCATION"
READ_VALUE = f"redis://{REDIS_HOST}:{REDIS_PORT}/9"
FAILED_RUN = RunResult(1, "", "")
CUSTOM_ENV_FILE = "container.env"
QUOTED_ENV_FILE = "deploy env/container env"
INVALID_ENV_FILES = ("", "../app.env", "config/", "~", "~/../app.env")


def test_validation_and_redis_location() -> None:
    assert redis_location_with_db(REDIS_URL, REDIS_DB) == (
        f"redis://{REDIS_HOST}:{REDIS_PORT}/{REDIS_DB}"
    )
    assert redis_location_with_db(REDIS_URL_SSL, REDIS_DB) == (
        f"rediss://:{SSL_PASSWORD}@{REDIS_HOST}:{REDIS_PORT + 1}/{REDIS_DB}?ssl=1"
    )
    with pytest.raises(ValidationError, match="invalid Redis db"):
        redis_location_with_db(REDIS_URL, -1)
    with pytest.raises(ValidationError, match="not a Redis URL"):
        redis_location_with_db(f"postgresql://{REDIS_HOST}/db", REDIS_DB)
    with pytest.raises(ValidationError, match="invalid env key"):
        validate_env_key("bad-key")
    with pytest.raises(ValidationError, match="single line"):
        validate_env_value("line1\nline2")


def test_env_set_command_replaces_key_atomically() -> None:
    command = env_set_command(WORKPATH, ENV_KEY, READ_VALUE)
    assert "test -f .env" in command
    assert f"grep -v '^{ENV_KEY}=' -- .env" in command
    assert READ_VALUE in command
    assert 'mv -- "$tmp" .env' in command


def test_env_set_command_supports_custom_and_quoted_files() -> None:
    custom = env_set_command(WORKPATH, ENV_KEY, READ_VALUE, env_file=CUSTOM_ENV_FILE)
    assert f"test -f {CUSTOM_ENV_FILE}" in custom
    assert f"mktemp -- {CUSTOM_ENV_FILE}.XXXXXX" in custom
    assert f'mv -- "$tmp" {CUSTOM_ENV_FILE}' in custom
    quoted = env_set_command(WORKPATH, ENV_KEY, READ_VALUE, env_file=QUOTED_ENV_FILE)
    assert f"test -f '{QUOTED_ENV_FILE}'" in quoted
    assert f"mktemp -- '{QUOTED_ENV_FILE}'.XXXXXX" in quoted
    for bad in INVALID_ENV_FILES:
        with pytest.raises(ValidationError, match="env file"):
            env_set_command(WORKPATH, ENV_KEY, READ_VALUE, env_file=bad)


def test_read_remote_env_value() -> None:
    class FakeSsh(RecordingSession):
        def run(
            self,
            command: str,
            *,
            timeout: float | None = 30.0,
            input: str | None = None,
            sudo: bool = False,
        ) -> RunResult:
            del timeout, input, sudo
            assert f"grep -m1 '^{DEFAULT_LOCATION_KEY}=' -- .env" in command
            return RunResult(0, f"{READ_VALUE}\n", "")

    assert (
        read_remote_env_value(FakeSsh(), WORKPATH, DEFAULT_LOCATION_KEY) == READ_VALUE
    )


def test_read_remote_env_value_supports_custom_file_and_timeout() -> None:
    session = RecordingSession(responses=[RunResult(0, f"{READ_VALUE}\n", "")])
    assert (
        read_remote_env_value(
            session,
            WORKPATH,
            DEFAULT_LOCATION_KEY,
            env_file=CUSTOM_ENV_FILE,
            timeout=7.0,
        )
        == READ_VALUE
    )
    command, timeout, _sudo = session.runs[0]
    assert f"-- {CUSTOM_ENV_FILE}" in command
    assert timeout == 7.0
    with pytest.raises(ValidationError, match="env file"):
        read_remote_env_value(
            session, WORKPATH, DEFAULT_LOCATION_KEY, env_file=INVALID_ENV_FILES[0]
        )
    assert len(session.runs) == 1


def test_read_remote_env_value_errors() -> None:
    class FailingSsh(RecordingSession):
        def __init__(self, result: RunResult) -> None:
            self.result = result

        def run(
            self,
            command: str,
            *,
            timeout: float | None = 30.0,
            input: str | None = None,
            sudo: bool = False,
        ) -> RunResult:
            del command, timeout, input, sudo
            return self.result

    with pytest.raises(EnvFileError, match="failed to read"):
        read_remote_env_value(FailingSsh(FAILED_RUN), WORKPATH, DEFAULT_LOCATION_KEY)
    with pytest.raises(EnvFileError, match="has no"):
        read_remote_env_value(
            FailingSsh(RunResult(0, "\n", "")), WORKPATH, DEFAULT_LOCATION_KEY
        )
