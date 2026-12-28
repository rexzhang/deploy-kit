"""Blocking SSH and SFTP facade over an AsyncSSH event-loop thread.

Repository guide: https://gitea.h.rexzhang.com:55555/rex/deploy-kit/src/branch/main/docs/ssh.md
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Coroutine, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any, BinaryIO, Protocol, TypeVar

import asyncssh

from deploy_kit.errors import (
    SshAuthError,
    SshConnectError,
    SshError,
    SshTimeoutError,
    ValidationError,
)

__all__ = [
    "RunResult",
    "SshConnection",
    "SshSession",
    "SshTarget",
    "parse_ssh_jump",
]

_T = TypeVar("_T")
_INVALID_JUMP_VALUE = "invalid jump value; expected user@host[:port]"
_SUDO_AUTH_FAILURE_MARKERS = (
    "a password is required",
    "no password was provided",
    "incorrect password",
)


def _sudo_auth_failed(stderr: str) -> bool:
    for line in stderr.splitlines():
        stripped = line.strip()
        if stripped.startswith("sudo:") and any(
            marker in stripped for marker in _SUDO_AUTH_FAILURE_MARKERS
        ):
            return True
    return False


class SshSession(Protocol):
    """Connected-session interface accepted by public deployment primitives.

    Implementations are blocking from the caller's perspective. Timeouts are
    passed through as operation limits and do not include event-loop scheduling
    overhead.
    """

    def run(
        self,
        command: str,
        *,
        timeout: float | None = 30.0,
        input: str | None = None,
        sudo: bool = False,
    ) -> RunResult:
        """Run one remote command and return its exit status and captured output.

        `timeout=None` disables the command timeout. With `sudo=True`, a
        configured sudo password is supplied on stdin and cannot be combined
        with `input`; otherwise non-interactive `sudo -n` is used. Missing exit
        status, channel failure, and timeout raise `SshError` subclasses.
        """
        ...

    def put(
        self,
        local_path: Path,
        remote_path: str,
        *,
        mkdir: bool = False,
        timeout: float | None = None,
    ) -> None:
        """Upload one local regular file over SFTP.

        When `mkdir=True`, missing remote parent directories are created. SFTP
        failures map to `SshError` and timeouts to `SshTimeoutError`.
        """
        ...

    def get(
        self,
        remote_path: str,
        local_path: Path,
        *,
        timeout: float | None = None,
    ) -> None:
        """Download one remote file over SFTP without creating local parents.

        SFTP failures map to `SshError` and timeouts to `SshTimeoutError`.
        """
        ...

    def run_batch(
        self,
        commands: Sequence[str],
        *,
        timeout: float | None = 30.0,
    ) -> list[RunResult]:
        """Run commands concurrently and return results in input order.

        Stdin and sudo are not supported. If any command raises, unfinished
        siblings are cancelled and awaited before the first error propagates;
        partial results are not returned.
        """
        ...

    def stream_to(
        self,
        command: str,
        source: BinaryIO,
        *,
        timeout: float | None = None,
    ) -> RunResult:
        """Pipe binary `source` to a remote command's stdin as raw channel data.

        Returned stdout and stderr are decoded with UTF-8 replacement decoding.
        Stream failures map to `SshError`, timeouts to `SshTimeoutError`, and a
        missing exit status to `SshConnectError`.
        """
        ...

    def close(self) -> None:
        """Close the session and release its resources; repeated calls are safe."""
        ...


@dataclass(frozen=True, slots=True)
class RunResult:
    """Captured result of a local or remote command.

    `return_code` is the process exit status. `stdout` and `stderr` are decoded
    text and are excluded from repr. Use `ok` to test for exit status zero.
    """

    return_code: int
    stdout: str = field(repr=False)
    stderr: str = field(repr=False)

    @property
    def ok(self) -> bool:
        """Return whether the command exited with status zero."""
        return self.return_code == 0


@dataclass(frozen=True, slots=True)
class SshTarget:
    """SSH connection settings; credentials never appear in repr.

    `known_hosts="ignore"` disables host-key checking, `None` delegates to
    AsyncSSH defaults, and any other string selects that file. `jump` is an
    optional tunnel target. An empty `client_keys` tuple means no explicit keys,
    while `None` lets AsyncSSH use its defaults. `load_ssh_config` controls
    whether the user's SSH config is applied. password, passphrase, and sudo
    password fields are excluded from repr and equality.
    """

    host: str
    port: int = 22
    user: str = ""
    known_hosts: str | None = None
    jump: SshTarget | None = None
    client_keys: tuple[Path, ...] | None = None
    ssh_password: str | None = field(default=None, repr=False, compare=False)
    key_passphrase: str | None = field(default=None, repr=False, compare=False)
    sudo_password: str | None = field(default=None, repr=False, compare=False)
    connect_timeout: float = 10.0
    load_ssh_config: bool = True


def _parse_jump_value(value: str) -> tuple[str, str, int]:
    user, separator, hop = value.rpartition("@")
    if not separator or not user or not hop:
        raise ValidationError(_INVALID_JUMP_VALUE)
    if hop.startswith("["):
        host, close, suffix = hop[1:].partition("]")
        if not close or not host or (suffix and not suffix.startswith(":")):
            raise ValidationError(_INVALID_JUMP_VALUE)
        port_text = suffix[1:] if suffix else "22"
    else:
        host, separator, port_text = hop.partition(":")
        if not host or (separator and not port_text):
            raise ValidationError(_INVALID_JUMP_VALUE)
        if not separator:
            port_text = "22"
    if not port_text.isdigit():
        raise ValidationError(_INVALID_JUMP_VALUE)
    port = int(port_text)
    if not 0 < port < 65536:
        raise ValidationError("invalid jump value; port out of range")
    return user, host, port


def parse_ssh_jump(
    jump: str | None,
    *,
    known_hosts: str | None = None,
) -> SshTarget | None:
    """Parse a jump-host specification into an `SshTarget`.

    Accepts `user@host[:port]` and bracketed IPv6 forms, with port 22 when
    omitted. Falsy input returns `None`. Missing user/host, malformed values,
    non-numeric ports, and ports outside 1-65535 raise `ValidationError`.
    `known_hosts` is copied onto the returned target.
    """
    if not jump:
        return None
    user, host, port = _parse_jump_value(jump)
    return SshTarget(host=host, port=port, user=user, known_hosts=known_hosts)


def _known_hosts_value(raw: str | None) -> object:
    if raw is None:
        return ...
    if raw == "ignore":
        return None
    return str(Path(raw).expanduser())


def _client_keys_value(raw: tuple[Path, ...] | None) -> object:
    if raw is None:
        return ...
    if not raw:
        return None
    return [str(path.expanduser()) for path in raw]


def _decode(value: str | bytes | None) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value or ""


class SshConnection:
    """Blocking SSH connection backed by a dedicated event-loop thread.

    Connects synchronously during construction. Connection failures raise
    `SshConnectError`, authentication failures raise `SshAuthError`, and a
    failed target connection closes any jump connection. Operations on a closed
    connection raise `SshConnectError`. Supports context-manager use and an
    idempotent `close()`. Do not share one instance across threads.
    """

    def __init__(self, target: SshTarget) -> None:
        self._target = target
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run_loop, name="deploy-kit-ssh", daemon=True
        )
        self._thread.start()
        self._conn: asyncssh.SSHClientConnection | None = None
        self._jump_conn: asyncssh.SSHClientConnection | None = None
        self._closed = False
        try:
            self._conn, self._jump_conn = self._submit(
                self._connect_target(target), timeout=target.connect_timeout + 5
            )
        except BaseException:
            self._shutdown_loop()
            raise

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _submit(self, coro: Coroutine[Any, Any, _T], *, timeout: float | None) -> _T:
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout)
        except TimeoutError:
            future.cancel()
            raise SshTimeoutError(timeout) from None

    async def _connect_one(
        self,
        target: SshTarget,
        *,
        tunnel: asyncssh.SSHClientConnection | None = None,
    ) -> asyncssh.SSHClientConnection:
        kwargs: dict[str, Any] = {
            "port": target.port,
            "username": target.user,
            "connect_timeout": target.connect_timeout,
            "agent_forwarding": False,
        }
        known_hosts = _known_hosts_value(target.known_hosts)
        if known_hosts is not ...:
            kwargs["known_hosts"] = known_hosts
        client_keys = _client_keys_value(target.client_keys)
        if client_keys is not ...:
            kwargs["client_keys"] = client_keys
        if target.ssh_password is not None:
            kwargs["password"] = target.ssh_password
        if target.key_passphrase is not None:
            kwargs["passphrase"] = target.key_passphrase
        if tunnel is not None:
            kwargs["tunnel"] = tunnel
        if not target.load_ssh_config:
            kwargs["config"] = None
        try:
            return await asyncssh.connect(target.host, **kwargs)
        except asyncssh.PermissionDenied:
            raise SshAuthError(
                f"SSH authentication failed for {target.user}@{target.host}:{target.port}"
            ) from None
        except (OSError, asyncssh.Error, TimeoutError):
            raise SshConnectError(
                f"SSH connection failed for {target.user}@{target.host}:{target.port}"
            ) from None

    async def _connect_target(
        self, target: SshTarget
    ) -> tuple[asyncssh.SSHClientConnection, asyncssh.SSHClientConnection | None]:
        jump_conn: asyncssh.SSHClientConnection | None = None
        try:
            if target.jump is not None:
                jump_conn = await self._connect_one(target.jump)
            conn = await self._connect_one(target, tunnel=jump_conn)
            return conn, jump_conn
        except BaseException:
            if jump_conn is not None:
                jump_conn.close()
                try:
                    await jump_conn.wait_closed()
                except Exception:
                    pass
            raise

    def _connection(self) -> asyncssh.SSHClientConnection:
        if self._closed or self._conn is None:
            raise SshConnectError("SSH connection is closed")
        return self._conn

    async def _run_once(
        self,
        command: str,
        *,
        timeout: float | None,
        input: str | None,
        sudo: bool,
    ) -> RunResult:
        conn = self._connection()
        actual = command
        payload = input
        if sudo:
            if self._target.sudo_password:
                if input is not None:
                    raise ValidationError(
                        "sudo password input cannot be combined with command stdin"
                    )
                actual = f"sudo -S -p '' {command}"
                payload = f"{self._target.sudo_password}\n"
            else:
                actual = f"sudo -n {command}"
        kwargs: dict[str, Any] = {
            "encoding": "utf-8",
            "errors": "replace",
            "check": False,
        }
        if payload is not None:
            kwargs["input"] = payload
        try:
            if timeout is None:
                result = await conn.run(actual, **kwargs)
            else:
                result = await asyncio.wait_for(
                    conn.run(actual, **kwargs), timeout=timeout
                )
        except TimeoutError:
            raise SshTimeoutError(timeout) from None
        except asyncssh.PermissionDenied:
            raise SshAuthError("SSH authentication failed") from None
        except asyncssh.Error:
            raise SshConnectError("SSH command channel failed") from None
        except OSError:
            raise SshConnectError("SSH command channel failed") from None
        exit_status = result.exit_status
        if exit_status is None:
            raise SshConnectError("SSH command channel closed without exit status")
        run_result = RunResult(
            return_code=exit_status,
            stdout=_decode(result.stdout),
            stderr=_decode(result.stderr),
        )
        if sudo and not run_result.ok and _sudo_auth_failed(run_result.stderr):
            raise SshAuthError("sudo authentication failed")
        return run_result

    def run(
        self,
        command: str,
        *,
        timeout: float | None = 30.0,
        input: str | None = None,
        sudo: bool = False,
    ) -> RunResult:
        """Run one remote command and capture decoded stdout and stderr.

        Output is decoded with UTF-8 replacement handling. Timeout, channel,
        and missing-exit-status failures map to `SshError` subclasses. With
        `sudo=True`, a configured sudo password is sent on stdin and
        cannot be combined with `input`; otherwise non-interactive `sudo -n` is
        used. Sudo authentication failures raise `SshAuthError` without echoing
        diagnostics. Other non-zero exits are returned in the `RunResult`.
        """
        wait = None if timeout is None else timeout + 5
        return self._submit(
            self._run_once(command, timeout=timeout, input=input, sudo=sudo),
            timeout=wait,
        )

    def run_batch(
        self,
        commands: Sequence[str],
        *,
        timeout: float | None = 30.0,
    ) -> list[RunResult]:
        """Run commands concurrently and return results in input order.

        Stdin and sudo are unavailable. On the first failure, unfinished
        commands are cancelled and awaited before the error propagates; no
        partial result list is returned.
        """

        async def gather_all() -> list[RunResult]:
            tasks = [
                asyncio.create_task(
                    self._run_once(command, timeout=timeout, input=None, sudo=False)
                )
                for command in commands
            ]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
                for task in tasks:
                    if task in done and not task.cancelled():
                        error = task.exception()
                        if error is not None:
                            raise error
                return [task.result() for task in tasks]
            except BaseException:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

        wait = None if timeout is None else timeout + 5
        return self._submit(gather_all(), timeout=wait)

    async def _put(
        self,
        local_path: Path,
        remote_path: str,
        *,
        mkdir: bool,
        timeout: float | None,
    ) -> None:
        conn = self._connection()

        async def transfer() -> None:
            async with conn.start_sftp_client() as sftp:
                if mkdir:
                    parent = str(Path(remote_path).parent)
                    if parent and parent != ".":
                        await sftp.makedirs(parent, exist_ok=True)
                await sftp.put(str(local_path), remote_path)

        try:
            if timeout is None:
                await transfer()
            else:
                await asyncio.wait_for(transfer(), timeout=timeout)
        except TimeoutError:
            raise SshTimeoutError(timeout) from None
        except (OSError, asyncssh.Error):
            raise SshError("SFTP upload failed") from None

    def put(
        self,
        local_path: Path,
        remote_path: str,
        *,
        mkdir: bool = False,
        timeout: float | None = None,
    ) -> None:
        """Upload one existing local regular file over SFTP.

        `mkdir=True` creates missing remote parent directories. A missing or
        non-file source, transfer errors, and timeouts map to `SshError` or
        `SshTimeoutError`.
        """
        path = Path(local_path)
        if not path.is_file():
            raise SshError("SFTP source file does not exist")
        wait = None if timeout is None else timeout + 5
        self._submit(
            self._put(path, remote_path, mkdir=mkdir, timeout=timeout),
            timeout=wait,
        )

    async def _get(
        self,
        remote_path: str,
        local_path: Path,
        *,
        timeout: float | None,
    ) -> None:
        conn = self._connection()

        async def transfer() -> None:
            async with conn.start_sftp_client() as sftp:
                await sftp.get(remote_path, str(local_path))

        try:
            if timeout is None:
                await transfer()
            else:
                await asyncio.wait_for(transfer(), timeout=timeout)
        except TimeoutError:
            raise SshTimeoutError(timeout) from None
        except (OSError, asyncssh.Error):
            raise SshError("SFTP download failed") from None

    def get(
        self,
        remote_path: str,
        local_path: Path,
        *,
        timeout: float | None = None,
    ) -> None:
        """Download one remote file over SFTP without creating local parents.

        Transfer errors map to `SshError` and timeouts to `SshTimeoutError`.
        """
        wait = None if timeout is None else timeout + 5
        self._submit(
            self._get(remote_path, Path(local_path), timeout=timeout),
            timeout=wait,
        )

    async def _stream(
        self,
        command: str,
        source: BinaryIO,
        *,
        timeout: float | None,
    ) -> RunResult:
        conn = self._connection()

        async def transfer() -> asyncssh.SSHCompletedProcess:
            return await conn.run(command, input=source, encoding=None, check=False)

        try:
            if timeout is None:
                result = await transfer()
            else:
                result = await asyncio.wait_for(transfer(), timeout=timeout)
        except TimeoutError:
            raise SshTimeoutError(timeout) from None
        except asyncssh.PermissionDenied:
            raise SshAuthError("SSH authentication failed") from None
        except (OSError, asyncssh.Error):
            raise SshError("SSH stream transfer failed") from None
        status = result.exit_status
        if status is None:
            raise SshConnectError("SSH stream channel closed without exit status")
        return RunResult(
            return_code=status,
            stdout=_decode(result.stdout),
            stderr=_decode(result.stderr),
        )

    def stream_to(
        self,
        command: str,
        source: BinaryIO,
        *,
        timeout: float | None = None,
    ) -> RunResult:
        """Pipe binary `source` to a remote command's stdin as raw channel data.

        Remote stdout and stderr are decoded for the returned `RunResult`.
        Stream failures map to `SshError`, timeouts to `SshTimeoutError`, and a
        missing exit status to `SshConnectError`.
        """
        wait = None if timeout is None else timeout + 5
        return self._submit(
            self._stream(command, source, timeout=timeout),
            timeout=wait,
        )

    async def _close_connections(self) -> None:
        if self._conn is not None:
            self._conn.close()
            try:
                await self._conn.wait_closed()
            except Exception:
                pass
            self._conn = None
        if self._jump_conn is not None:
            self._jump_conn.close()
            try:
                await self._jump_conn.wait_closed()
            except Exception:
                pass
            self._jump_conn = None

    def close(self) -> None:
        """Close the connection and stop its worker thread; safe to repeat."""
        if self._closed:
            return
        self._closed = True
        try:
            self._submit(self._close_connections(), timeout=15)
        except BaseException:
            pass
        finally:
            self._shutdown_loop()

    def _shutdown_loop(self) -> None:
        if self._loop.is_closed():
            return
        self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=5)
        if not self._loop.is_closed():
            self._loop.close()

    def __enter__(self) -> SshConnection:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()
