"""Tests for secret redaction and command runners."""

import pytest

from deploy_kit.runner import redact_secrets, run_checked, run_warn
from deploy_kit.ssh import RunResult

DB_HOST = "db.example.com"
DB_PORT = 5432
DB_NAME = "app"
API_USER = "user"
CREDENTIAL = "pw"
DATABASE_URI = f"postgresql://{API_USER}:{CREDENTIAL}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
REDIS_HOST = "redis.example"
REDIS_PORT = 6379
REDIS_URI = f"redis://:{CREDENTIAL}@{REDIS_HOST}:{REDIS_PORT}/0"
REDACTED_CREDENTIAL = "***"
PGPASSWORD_COMMAND = f"PGPASSWORD={CREDENTIAL} psql -h db"
SINGLE_QUOTED_PGPASSWORD = f"docker run -e PGPASSWORD='{CREDENTIAL}' image"
HTTP_URL = "http://example.com:8080/path"


def test_redact_secrets_masks_database_credentials() -> None:
    assert redact_secrets(DATABASE_URI) == (
        f"postgresql://{API_USER}:{REDACTED_CREDENTIAL}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    )
    assert redact_secrets(REDIS_URI) == (
        f"redis://:{REDACTED_CREDENTIAL}@{REDIS_HOST}:{REDIS_PORT}/0"
    )
    assert redact_secrets(PGPASSWORD_COMMAND) == (
        f"PGPASSWORD={REDACTED_CREDENTIAL} psql -h db"
    )
    assert redact_secrets(SINGLE_QUOTED_PGPASSWORD) == (
        f"docker run -e PGPASSWORD={REDACTED_CREDENTIAL} image"
    )
    assert redact_secrets(HTTP_URL) == HTTP_URL


def test_run_warn_redacts_command_and_output(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FakeSsh:
        def run(self, command: str, timeout: float) -> RunResult:
            return RunResult(0, f"{DATABASE_URI}\n", f"PGPASSWORD={CREDENTIAL} psql\n")

    run_warn(
        FakeSsh(),  # type: ignore[arg-type]
        f"{PGPASSWORD_COMMAND} {DATABASE_URI}",
        timeout=1.0,
    )
    captured = capsys.readouterr().out
    assert CREDENTIAL not in captured
    assert (
        f"postgresql://{API_USER}:{REDACTED_CREDENTIAL}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
        in captured
    )
    assert f"PGPASSWORD={REDACTED_CREDENTIAL}" in captured


def test_run_checked_raises_on_nonzero() -> None:
    class FakeSsh:
        def run(self, command: str, timeout: float) -> RunResult:
            return RunResult(1, "", "failed\n")

    with pytest.raises(RuntimeError, match="rc=1"):
        run_checked(FakeSsh(), "echo fail")  # type: ignore[arg-type]
