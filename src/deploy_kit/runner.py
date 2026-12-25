"""Local and remote command runners with credential redaction."""

import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from deploy_kit.ssh import RunResult, SshConnection

_URI_CREDENTIALS_RE = re.compile(
    r"(?P<prefix>[A-Za-z][A-Za-z0-9+.-]*://[^/\s:@]*):[^/\s]*@"
)
_PGPASSWORD_RE = re.compile(r"(?P<prefix>PGPASSWORD=)(?:'[^']*'|\"[^\"]*\"|\S+)")


def redact_secrets(text: str) -> str:
    """Mask credentials in URLs and PGPASSWORD assignments before printing."""
    text = _URI_CREDENTIALS_RE.sub(r"\g<prefix>:***@", text)
    return _PGPASSWORD_RE.sub(r"\g<prefix>***", text)


def run_local(cmd: str, *, cwd: Path) -> None:
    """Run a local shell command; non-zero exit aborts (CalledProcessError)."""
    print(f"[local] {redact_secrets(cmd)}")
    subprocess.run(cmd, shell=True, check=True, cwd=cwd)


def run_local_warn(cmd: str, *, cwd: Path) -> None:
    """Run a local command whose failure is tolerated (non-zero exit ignored)."""
    print(f"[local] {redact_secrets(cmd)}")
    subprocess.run(cmd, shell=True, check=False, cwd=cwd)


def run_warn(conn: SshConnection, cmd: str, *, timeout: float = 30.0) -> RunResult:
    """Run a remote command whose failure is tolerated, output echoed."""
    print(f"[remote] {redact_secrets(cmd)}")
    result = conn.run(cmd, timeout=timeout)
    if result.stdout:
        print(redact_secrets(result.stdout.rstrip()))
    if result.stderr:
        print(redact_secrets(result.stderr.rstrip()))
    return result


def run_checked(conn: SshConnection, cmd: str, *, timeout: float = 30.0) -> RunResult:
    """Run a remote command; non-zero exit aborts (RuntimeError), output echoed."""
    result = run_warn(conn, cmd, timeout=timeout)
    if not result.ok:
        raise RuntimeError(
            f"remote command failed (rc={result.return_code}): {redact_secrets(cmd)}"
        )
    return result


def remote_output(conn: SshConnection, command: str, *, timeout: float = 60.0) -> str:
    """Run a remote command and return stdout, aborting on non-zero exit."""
    result = conn.run(command, timeout=timeout)
    if not result.ok:
        raise RuntimeError(
            f"remote command failed (rc={result.return_code}): "
            f"{redact_secrets(result.stderr.strip())}"
        )
    return result.stdout


@dataclass(frozen=True, slots=True)
class Runner:
    """Remote command helpers injected into higher-level deployment flows."""

    run_warn: Callable[..., RunResult] = run_warn
    run_checked: Callable[..., RunResult] = run_checked
    remote_output: Callable[..., str] = remote_output


DEFAULT_RUNNER = Runner()
