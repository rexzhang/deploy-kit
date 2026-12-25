"""Blocking SSH facade over asyncio/asyncssh."""

import asyncio
from collections.abc import Coroutine
from dataclasses import dataclass
from types import TracebackType
from typing import Any, TypeVar

lazy import asyncssh

_T = TypeVar("_T")


@dataclass(frozen=True)
class RunResult:
    """Captured result of a remote command."""

    return_code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.return_code == 0


@dataclass(frozen=True)
class SshTarget:
    """SSH connection target, optionally through a jump host."""

    host: str
    port: int
    user: str
    known_hosts: str | None = None
    jump: SshTarget | None = None


def parse_ssh_jump(
    jump: str | None, *, known_hosts: str | None = None
) -> SshTarget | None:
    """Parse a ``user@host[:port]`` jump value into an SSH target."""
    if not jump:
        return None
    user, separator, hop = jump.rpartition("@")
    if not separator or not user or not hop:
        raise RuntimeError(f"invalid jump value {jump!r}; expected user@host[:port]")
    if hop.startswith("["):
        host, close, suffix = hop[1:].partition("]")
        if not close or not host or (suffix and not suffix.startswith(":")):
            raise RuntimeError(
                f"invalid jump value {jump!r}; expected user@host[:port]"
            )
        port_text = suffix[1:] if suffix else "22"
    else:
        host, separator, port_text = hop.partition(":")
        if not host or (separator and not port_text):
            raise RuntimeError(
                f"invalid jump value {jump!r}; expected user@host[:port]"
            )
        if not separator:
            port_text = "22"
    if not port_text.isdigit():
        raise RuntimeError(f"invalid jump value {jump!r}; expected user@host[:port]")
    port = int(port_text)
    if not 0 < port < 65536:
        raise RuntimeError(f"invalid jump value {jump!r}; port out of range")
    return SshTarget(
        host=host,
        port=port,
        user=user,
        known_hosts=known_hosts,
    )


class SshError(Exception):
    """SSH connect or remote command failure."""


class SshConnection:
    """Blocking facade over an asyncssh connection on a dedicated event loop.

    Sequential remote commands reuse one connection; run()/close() are plain
    blocking calls.
    """

    def __init__(self, target: SshTarget) -> None:
        self._loop = asyncio.new_event_loop()
        self._jump_conn: asyncssh.SSHClientConnection | None = None
        try:
            self._conn, self._jump_conn = self._run_coro(self._connect(target))
        except BaseException:
            self._loop.close()
            raise

    @staticmethod
    async def _connect_one(
        target: SshTarget,
        *,
        tunnel: asyncssh.SSHClientConnection | None = None,
    ) -> asyncssh.SSHClientConnection:
        # asyncssh: omitting known_hosts validates against the default
        # ~/.ssh/known_hosts; passing None disables host key validation
        kwargs: dict[str, Any] = {}
        if target.known_hosts == "ignore":
            kwargs["known_hosts"] = None
        elif target.known_hosts is not None:
            kwargs["known_hosts"] = target.known_hosts
        if tunnel is not None:
            kwargs["tunnel"] = tunnel

        try:
            return await asyncssh.connect(
                target.host, port=target.port, username=target.user, **kwargs
            )
        except (OSError, asyncssh.Error) as exc:
            raise SshError(
                f"ssh connect failed: {target.user}@{target.host}:{target.port} ({exc})"
            ) from exc

    @classmethod
    async def _connect(
        cls, target: SshTarget
    ) -> tuple[asyncssh.SSHClientConnection, asyncssh.SSHClientConnection | None]:
        jump_conn: asyncssh.SSHClientConnection | None = None
        if target.jump is not None:
            jump_conn = await cls._connect_one(target.jump)
        try:
            conn = await cls._connect_one(target, tunnel=jump_conn)
        except BaseException:
            if jump_conn is not None:
                jump_conn.close()
                await jump_conn.wait_closed()
            raise
        return conn, jump_conn

    def _run_coro(self, coro: Coroutine[Any, Any, _T]) -> _T:
        return self._loop.run_until_complete(coro)

    async def _run_cmd(self, cmd: str, timeout: float) -> RunResult:  # noqa
        try:
            result = await asyncio.wait_for(self._conn.run(cmd), timeout=timeout)
        except TimeoutError as exc:
            raise SshError(
                f"remote command timed out (>{timeout:.0f}s): {cmd}"
            ) from exc
        exit_status = result.exit_status
        stdout = result.stdout
        stderr = result.stderr
        return RunResult(
            return_code=exit_status if exit_status is not None else -1,
            stdout=stdout.decode() if isinstance(stdout, bytes) else stdout or "",
            stderr=stderr.decode() if isinstance(stderr, bytes) else stderr or "",
        )

    def run(self, cmd: str, timeout: float = 30.0) -> RunResult:
        return self._run_coro(self._run_cmd(cmd, timeout))

    def close(self) -> None:
        self._conn.close()
        self._run_coro(self._conn.wait_closed())
        if self._jump_conn is not None:
            self._jump_conn.close()
            self._run_coro(self._jump_conn.wait_closed())
            self._jump_conn = None
        self._loop.close()

    def __enter__(self) -> SshConnection:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
