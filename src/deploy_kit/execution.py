"""Local and remote command execution with redacted logging."""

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
    """Mask configured literals plus URI credentials and PGPASSWORD values."""
    result = text
    for secret in sorted((value for value in secrets if value), key=len, reverse=True):
        result = result.replace(secret, "***")
    result = _URI_CREDENTIALS_RE.sub(r"\g<prefix>:***@", result)
    return _PGPASSWORD_RE.sub(r"\g<prefix>***", result)


def say_it(message: str) -> None:
    """Print a redacted milestone and speak it outside pytest."""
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
    def cwd(self) -> Path: ...

    def local(
        self,
        command: str | Sequence[str],
        *,
        check: bool = True,
        quiet: bool = False,
        cwd: Path | None = None,
    ) -> RunResult: ...

    def local_warn(
        self,
        command: str | Sequence[str],
        *,
        quiet: bool = False,
        cwd: Path | None = None,
    ) -> RunResult: ...

    def remote(
        self,
        conn: SshSession,
        command: str,
        *,
        timeout: float | None = 30.0,
        check: bool = True,
        quiet: bool = False,
        sudo: bool = False,
    ) -> RunResult: ...

    def remote_output(
        self,
        conn: SshSession,
        command: str,
        *,
        timeout: float | None = 60.0,
        sudo: bool = False,
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class CommandExecutor:
    """Execute commands and keep raw values out of logs and exception text."""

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
        return self._local_command(command, check=check, quiet=quiet, cwd=cwd)

    def local_warn(
        self,
        command: str | Sequence[str],
        *,
        quiet: bool = False,
        cwd: Path | None = None,
    ) -> RunResult:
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
    """Run a local command through a shared project runner."""
    return executor.local(command, check=check, quiet=quiet, cwd=cwd)


def run_local_warn(
    command: str | Sequence[str],
    *,
    executor: Executor,
    quiet: bool = False,
    cwd: Path | None = None,
) -> RunResult:
    """Run a local command without raising on non-zero exit."""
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
    """Run a remote command and raise on non-zero exit."""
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
    """Run a remote command without raising on non-zero exit."""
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
    """Return remote command stdout, raising on failure."""
    return executor.remote_output(conn, command, timeout=timeout, sudo=sudo)
