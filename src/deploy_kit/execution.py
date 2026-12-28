"""Local and remote command execution with redacted logging.

Repository guide: https://gitea.h.rexzhang.com:55555/rex/deploy-kit/src/branch/main/docs/ssh.md
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from deploy_kit.errors import CommandError, SshError
from deploy_kit.ssh import RunResult, SshSession

__all__ = [
    "CommandExecutor",
    "Executor",
    "redact_secrets",
    "remote_output",
    "run_checked",
    "run_local",
    "run_local_warn",
    "run_warn",
    "say_it",
]

_URI_CREDENTIALS_RE = re.compile(
    r"(?P<prefix>[A-Za-z][A-Za-z0-9+.-]*://[^/\s:@]*):[^/\s]*@"
)
_PGPASSWORD_RE = re.compile(r"(?P<prefix>PGPASSWORD=)(?:'[^']*'|\"[^\"]*\"|\S+)")


def redact_secrets(text: str, *, secrets: Iterable[str] = ()) -> str:
    """Mask configured literals, URI credentials, and `PGPASSWORD` values.

    Non-empty literal secrets are replaced longest-first with `***`. User-info
    credentials in URLs and `PGPASSWORD=` values, including quoted forms, are
    masked by fixed regular expressions; unrelated text is returned unchanged.
    """
    result = text
    for secret in sorted((value for value in secrets if value), key=len, reverse=True):
        result = result.replace(secret, "***")
    result = _URI_CREDENTIALS_RE.sub(r"\g<prefix>:***@", result)
    return _PGPASSWORD_RE.sub(r"\g<prefix>***", result)


def say_it(message: str) -> None:
    """Print a redacted milestone and attempt macOS speech outside pytest.

    Speech is invoked with an argv list and launch failures are ignored. Under
    pytest only the redacted console output is produced.
    """
    message = redact_secrets(message)
    print(message)
    if "pytest" in sys.modules:
        return
    try:
        subprocess.run(["say", message], check=False)
    except OSError:
        pass


class Executor(Protocol):
    """Execution surface accepted by shared deployment primitives."""

    @property
    def cwd(self) -> Path:
        """Return the executor's default local working directory."""
        ...

    def local(
        self,
        command: str | Sequence[str],
        *,
        check: bool = True,
        quiet: bool = False,
        cwd: Path | None = None,
    ) -> RunResult:
        """Run a local command, optionally raising on non-zero exit.

        A string command is interpreted by a shell; a sequence is executed as
        argv without a shell. `quiet=True` suppresses logs for successful
        commands. Failed commands are logged with redaction and raise
        `CommandError` when `check=True`.
        """
        ...

    def local_warn(
        self,
        command: str | Sequence[str],
        *,
        quiet: bool = False,
        cwd: Path | None = None,
    ) -> RunResult:
        """Run a local command without raising on non-zero exit."""
        ...

    def remote(
        self,
        conn: SshSession,
        command: str,
        *,
        timeout: float | None = 30.0,
        check: bool = True,
        quiet: bool = False,
        sudo: bool = False,
    ) -> RunResult:
        """Run one command through `conn` with redacted logging.

        `sudo` is forwarded to the session. SSH failures propagate as `SshError`
        subclasses; checked non-zero exits raise `CommandError`. `quiet=True`
        suppresses successful-command logs only.
        """
        ...

    def remote_output(
        self,
        conn: SshSession,
        command: str,
        *,
        timeout: float | None = 60.0,
        sudo: bool = False,
    ) -> str:
        """Return exact remote stdout without logging the command or output.

        Any failure raises `CommandError` or an `SshError` subclass.
        """
        ...


@dataclass(frozen=True, slots=True)
class CommandExecutor:
    """Execute commands while keeping secrets and raw output out of normal logs.

    `cwd` is the default local working directory. `local_prefix` and
    `remote_prefix` label log lines. Literal `secrets` are redacted from logs
    and exception messages and are hidden from repr. Other URI credentials and
    `PGPASSWORD` values are redacted automatically.
    """

    cwd: Path
    local_prefix: str = "[local]"
    remote_prefix: str = "[remote]"
    secrets: tuple[str, ...] = field(default=(), repr=False)

    def _clean(self, text: str) -> str:
        return redact_secrets(text, secrets=self.secrets)

    def _echo_result(self, result: RunResult) -> None:
        if result.stdout:
            print(self._clean(result.stdout.rstrip()))
        if result.stderr:
            print(self._clean(result.stderr.rstrip()))

    def _local_command(
        self,
        command: str | Sequence[str],
        *,
        check: bool,
        quiet: bool,
        cwd: Path | None,
    ) -> RunResult:
        display = (
            command
            if isinstance(command, str)
            else " ".join(str(part) for part in command)
        )
        run_cwd = cwd or self.cwd
        try:
            completed = subprocess.run(
                command,
                shell=isinstance(command, str),
                cwd=run_cwd,
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
            )
        except OSError:
            cleaned = self._clean(display)
            print(f"{self.local_prefix} {cleaned} (launch failed)")
            raise CommandError(cleaned, -1, detail="launch failed") from None
        result = RunResult(
            completed.returncode,
            completed.stdout or "",
            completed.stderr or "",
        )
        if not result.ok or not quiet:
            print(f"{self.local_prefix} {self._clean(display)}")
            self._echo_result(result)
        if check and not result.ok:
            raise CommandError(self._clean(display), result.return_code)
        return result

    def local(
        self,
        command: str | Sequence[str],
        *,
        check: bool = True,
        quiet: bool = False,
        cwd: Path | None = None,
    ) -> RunResult:
        """Run a local command and return its captured result.

        A string command runs through a shell; a sequence is passed directly as
        argv. Launch failures and checked non-zero exits raise `CommandError`
        with redacted command text. `quiet=True` suppresses logs only when the
        exit status is zero; output remains raw in the returned `RunResult`.
        """
        return self._local_command(command, check=check, quiet=quiet, cwd=cwd)

    def local_warn(
        self,
        command: str | Sequence[str],
        *,
        quiet: bool = False,
        cwd: Path | None = None,
    ) -> RunResult:
        """Run a local command without raising on non-zero exit.

        Logging, quoting, and launch-failure behavior match `local` with
        `check=False`.
        """
        return self._local_command(command, check=False, quiet=quiet, cwd=cwd)

    def remote(
        self,
        conn: SshSession,
        command: str,
        *,
        timeout: float | None = 30.0,
        check: bool = True,
        quiet: bool = False,
        sudo: bool = False,
    ) -> RunResult:
        """Run a remote command with redacted command and output logs.

        SSH failures propagate unchanged and are logged unless `quiet=True`.
        Non-zero results are always logged and raise `CommandError` when
        `check=True`; `sudo=True` adds sudo to the session call and log label.
        The returned `RunResult` contains raw output.
        """
        cleaned = self._clean(command)
        try:
            if sudo:
                result = conn.run(command, timeout=timeout, sudo=True)
            else:
                result = conn.run(command, timeout=timeout)
        except SshError:
            if not quiet:
                print(f"{self.remote_prefix} {cleaned} (ssh failure)")
            raise
        if not result.ok or not quiet:
            prefix = f"{self.remote_prefix} {cleaned}"
            if sudo:
                prefix = f"{self.remote_prefix} sudo {cleaned}"
            print(prefix)
            self._echo_result(result)
        if check and not result.ok:
            raise CommandError(cleaned, result.return_code)
        return result

    def remote_output(
        self,
        conn: SshSession,
        command: str,
        *,
        timeout: float | None = 60.0,
        sudo: bool = False,
    ) -> str:
        """Return exact remote stdout without logging the command or output.

        Any non-zero exit raises `CommandError` with a redacted command and
        fixed detail; SSH failures propagate as `SshError` subclasses.
        """
        if sudo:
            result = conn.run(command, timeout=timeout, sudo=True)
        else:
            result = conn.run(command, timeout=timeout)
        if not result.ok:
            raise CommandError(
                "[redacted command]", result.return_code, detail="operation failed"
            )
        return result.stdout


def run_local(
    command: str | Sequence[str],
    *,
    executor: Executor,
    check: bool = True,
    quiet: bool = False,
    cwd: Path | None = None,
) -> RunResult:
    """Run a local command through a shared project runner.

    Delegates to `executor.local`. String commands use a shell; sequences use
    direct argv. `quiet` suppresses only successful-command logs. Checked
    failures raise `CommandError`.
    """
    return executor.local(command, check=check, quiet=quiet, cwd=cwd)


def run_local_warn(
    command: str | Sequence[str],
    *,
    executor: Executor,
    quiet: bool = False,
    cwd: Path | None = None,
) -> RunResult:
    """Run a local command through `executor` without raising on non-zero exit."""
    return executor.local_warn(command, quiet=quiet, cwd=cwd)


def run_checked(
    conn: SshSession,
    command: str,
    *,
    executor: Executor,
    timeout: float | None = 30.0,
    quiet: bool = False,
    sudo: bool = False,
) -> RunResult:
    """Run a remote command whose non-zero exit raises `CommandError`.

    Delegates to `executor.remote` with `check=True`; `quiet` suppresses only
    successful logs. SSH failures propagate as `SshError` subclasses.
    """
    return executor.remote(
        conn,
        command,
        timeout=timeout,
        check=True,
        quiet=quiet,
        sudo=sudo,
    )


def run_warn(
    conn: SshSession,
    command: str,
    *,
    executor: Executor,
    timeout: float | None = 30.0,
    quiet: bool = False,
    sudo: bool = False,
) -> RunResult:
    """Run a remote command and return a non-zero result instead of raising it.

    Delegates to `executor.remote` with `check=False`; SSH failures still
    propagate. Logging and sudo behavior match `run_checked`.
    """
    return executor.remote(
        conn,
        command,
        timeout=timeout,
        check=False,
        quiet=quiet,
        sudo=sudo,
    )


def remote_output(
    conn: SshSession,
    command: str,
    *,
    executor: Executor,
    timeout: float | None = 60.0,
    sudo: bool = False,
) -> str:
    """Return exact remote stdout through `executor`, raising on any failure."""
    return executor.remote_output(conn, command, timeout=timeout, sudo=sudo)
