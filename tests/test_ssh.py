"""Tests for the SSH facade and jump parsing."""

import asyncio
from collections.abc import Awaitable, Callable
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy_kit.errors import SshAuthError, SshError, SshTimeoutError, ValidationError
from deploy_kit.ssh import SshConnection, SshTarget, parse_ssh_jump

SUDO_SECRET = "sudo-secret"
SUDO_COMMAND = "systemctl is-active demo.service"
SUDO_DIAGNOSTICS = (
    "sudo: a password is required\n",
    "sudo: no password was provided\n",
    "sudo: 1 incorrect password attempt\n",
)
JUMP_HOST = "jump.example.com"
JUMP_USER = "jump-user"
JUMP_PORT = 23232
APP_HOST = "app.example.com"
APP_USER = "root"
APP_PORT = 2222
DEFAULT_SSH_PORT = 22
KNOWN_HOSTS_IGNORE = "ignore"
IPV6_JUMP_HOST = "2001:db8::1"
IPV6_JUMP = f"{JUMP_USER}@[{IPV6_JUMP_HOST}]:{APP_PORT}"
INVALID_JUMPS = (
    "jump.example.com",
    "user@",
    "@jump.example.com:22",
    "user@host:abc",
    "user@host:0",
)


def test_parse_ssh_jump_variants() -> None:
    assert parse_ssh_jump(None) is None
    assert parse_ssh_jump(f"{JUMP_USER}@{JUMP_HOST}") == SshTarget(
        host=JUMP_HOST, port=DEFAULT_SSH_PORT, user=JUMP_USER
    )
    assert parse_ssh_jump(f"{JUMP_USER}@{JUMP_HOST}:{JUMP_PORT}") == SshTarget(
        host=JUMP_HOST, port=JUMP_PORT, user=JUMP_USER
    )
    assert parse_ssh_jump(IPV6_JUMP) == SshTarget(
        host=IPV6_JUMP_HOST, port=APP_PORT, user=JUMP_USER
    )
    for invalid in INVALID_JUMPS:
        with pytest.raises(ValidationError, match="invalid jump value"):
            parse_ssh_jump(invalid)


def test_ssh_connection_uses_jump_tunnel(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncssh

    calls: list[tuple[str, int, str, dict[str, object]]] = []

    class FakeConn:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

        async def wait_closed(self) -> None:
            return None

    jump_conn = FakeConn()
    target_conn = FakeConn()

    async def fake_connect(
        host: str, *, port: int, username: str, **kwargs: object
    ) -> FakeConn:
        calls.append((host, port, username, kwargs))
        return jump_conn if host == JUMP_HOST else target_conn

    monkeypatch.setattr(asyncssh, "connect", fake_connect)
    target = SshTarget(
        host=APP_HOST,
        port=APP_PORT,
        user=APP_USER,
        known_hosts=KNOWN_HOSTS_IGNORE,
        jump=SshTarget(
            host=JUMP_HOST,
            port=JUMP_PORT,
            user=JUMP_USER,
            known_hosts=KNOWN_HOSTS_IGNORE,
        ),
    )

    connection = SshConnection(target)
    try:
        assert calls == [
            (
                JUMP_HOST,
                JUMP_PORT,
                JUMP_USER,
                {
                    "known_hosts": None,
                    "connect_timeout": 10.0,
                    "agent_forwarding": False,
                },
            ),
            (
                APP_HOST,
                APP_PORT,
                APP_USER,
                {
                    "known_hosts": None,
                    "connect_timeout": 10.0,
                    "agent_forwarding": False,
                    "tunnel": jump_conn,
                },
            ),
        ]
    finally:
        connection.close()
    assert target_conn.closed
    assert jump_conn.closed


def test_ssh_connection_closes_jump_when_target_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncssh

    class FakeConn:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

        async def wait_closed(self) -> None:
            return None

    jump_conn = FakeConn()

    async def fake_connect(
        host: str, *, port: int, username: str, **kwargs: object
    ) -> FakeConn:
        if host == JUMP_HOST:
            return jump_conn
        raise asyncssh.Error(1, "target unreachable")

    monkeypatch.setattr(asyncssh, "connect", fake_connect)
    target = SshTarget(
        host=APP_HOST,
        port=APP_PORT,
        user=APP_USER,
        jump=SshTarget(host=JUMP_HOST, port=JUMP_PORT, user=JUMP_USER),
    )
    with pytest.raises(SshError, match=APP_HOST):
        SshConnection(target)
    assert jump_conn.closed


class FakeChannelConnection:
    def __init__(
        self,
        handler: Callable[[str, dict[str, object]], Awaitable[object]],
    ) -> None:
        self.handler = handler
        self.closed = False
        self.closed_calls = 0
        self.calls: list[str] = []

    async def run(self, command: str, **kwargs: object) -> object:
        self.calls.append(command)
        return await self.handler(command, kwargs)

    def close(self) -> None:
        self.closed = True
        self.closed_calls += 1

    async def wait_closed(self) -> None:
        return None


def _open_fake_connection(
    monkeypatch: pytest.MonkeyPatch, fake: FakeChannelConnection
) -> SshConnection:
    import asyncssh

    async def fake_connect(*args: object, **kwargs: object) -> FakeChannelConnection:
        del args, kwargs
        return fake

    monkeypatch.setattr(asyncssh, "connect", fake_connect)
    return SshConnection(
        SshTarget(
            host=APP_HOST,
            port=APP_PORT,
            user=APP_USER,
            known_hosts=KNOWN_HOSTS_IGNORE,
        )
    )


def _exit_result(exit_status: int | None, stdout: str = "", stderr: str = "") -> object:
    return SimpleNamespace(exit_status=exit_status, stdout=stdout, stderr=stderr)


def test_ssh_command_timeout_and_close_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    async def handler(command: str, kwargs: dict[str, object]) -> object:
        del command, kwargs
        await asyncio.sleep(1.0)
        return _exit_result(0)

    fake = FakeChannelConnection(handler)
    connection = _open_fake_connection(monkeypatch, fake)
    try:
        with pytest.raises(SshTimeoutError) as caught:
            connection.run("slow", timeout=0.01)
        assert caught.value.timeout == 0.01
    finally:
        connection.close()
        connection.close()
    assert fake.closed
    assert fake.closed_calls == 1
    assert not connection._thread.is_alive()


def test_ssh_timeout_none_and_missing_exit_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def handler(command: str, kwargs: dict[str, object]) -> object:
        del kwargs
        await asyncio.sleep(0.01)
        if command == "missing":
            return _exit_result(None, "out", "err")
        return _exit_result(0, "ok", "")

    fake = FakeChannelConnection(handler)
    connection = _open_fake_connection(monkeypatch, fake)
    try:
        result = connection.run("ok", timeout=None)
        assert result.return_code == 0
        assert result.stdout == "ok"
        with pytest.raises(SshError):
            connection.run("missing", timeout=None)
        with pytest.raises(SshError):
            connection.stream_to("missing", BytesIO(b"data"), timeout=None)
    finally:
        connection.close()


class BatchConnection(FakeChannelConnection):
    def __init__(self) -> None:
        super().__init__(self._handle)
        self.cancelled: list[str] = []

    async def _handle(self, command: str, kwargs: dict[str, object]) -> object:
        del kwargs
        if command == "fail":
            await asyncio.sleep(0.01)
            raise OSError("transport lost")
        if command == "slow":
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                self.cancelled.append(command)
                raise
            return _exit_result(0, "slow", "")
        return _exit_result(0, command, "")


def test_ssh_run_batch_failure_cancels_remaining_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = BatchConnection()
    connection = _open_fake_connection(monkeypatch, fake)
    try:
        with pytest.raises(SshError):
            connection.run_batch(["slow", "fail", "ok"], timeout=None)
        assert fake.cancelled == ["slow"]
    finally:
        connection.close()


def test_ssh_sftp_download_and_error_mapping(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import asyncssh

    remote = "remote/data.bin"
    local = tmp_path / "local.bin"
    calls: list[tuple[str, str]] = []

    class FakeSftp:
        async def __aenter__(self) -> object:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        async def get(self, remote_path: str, local_path: str) -> None:
            calls.append((remote_path, local_path))
            if remote_path == "missing":
                raise asyncssh.SFTPNoSuchFile("missing")
            Path(local_path).write_bytes(b"payload")

    class FakeConn:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

        async def wait_closed(self) -> None:
            return None

        def start_sftp_client(self) -> object:
            return FakeSftp()

    fake = FakeConn()

    async def fake_connect(*_args: object, **_kwargs: object) -> FakeConn:
        return fake

    monkeypatch.setattr(asyncssh, "connect", fake_connect)
    connection = SshConnection(
        SshTarget(host=APP_HOST, port=APP_PORT, user=APP_USER, known_hosts="ignore")
    )
    try:
        connection.get(remote, local)
        assert local.read_bytes() == b"payload"
        assert calls == [(remote, str(local))]
        with pytest.raises(SshError, match="download failed"):
            connection.get("missing", local)
    finally:
        connection.close()
    assert fake.closed


def _open_connection_with_target(
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeChannelConnection,
    target: SshTarget,
) -> SshConnection:
    import asyncssh

    async def fake_connect(*args: object, **kwargs: object) -> FakeChannelConnection:
        del args, kwargs
        return fake

    monkeypatch.setattr(asyncssh, "connect", fake_connect)
    return SshConnection(target)


@pytest.mark.parametrize("with_sudo_secret", [False, True])
@pytest.mark.parametrize("diagnostic", SUDO_DIAGNOSTICS)
def test_ssh_sudo_auth_failures_raise(
    monkeypatch: pytest.MonkeyPatch,
    with_sudo_secret: bool,
    diagnostic: str,
) -> None:
    async def handler(command: str, kwargs: dict[str, object]) -> object:
        del command, kwargs
        return _exit_result(1, "", diagnostic)

    fake = FakeChannelConnection(handler)
    target = SshTarget(
        host=APP_HOST,
        port=APP_PORT,
        user=APP_USER,
        known_hosts=KNOWN_HOSTS_IGNORE,
        sudo_password=SUDO_SECRET if with_sudo_secret else None,
    )
    connection = _open_connection_with_target(monkeypatch, fake, target)
    try:
        with pytest.raises(SshAuthError) as caught:
            connection.run(SUDO_COMMAND, sudo=True)
        assert diagnostic.strip() not in str(caught.value)
    finally:
        connection.close()
    expected_prefix = "sudo -S -p '' " if with_sudo_secret else "sudo -n "
    assert fake.calls == [expected_prefix + SUDO_COMMAND]


@pytest.mark.parametrize(
    "stderr",
    (
        "",
        "error: a password is required\n",
        "sudo: command not found\n",
    ),
)
def test_ssh_sudo_non_auth_failures_return_result(
    monkeypatch: pytest.MonkeyPatch,
    stderr: str,
) -> None:
    async def handler(command: str, kwargs: dict[str, object]) -> object:
        del command, kwargs
        return _exit_result(1, "out", stderr)

    fake = FakeChannelConnection(handler)
    connection = _open_fake_connection(monkeypatch, fake)
    try:
        result = connection.run(SUDO_COMMAND, sudo=True)
        assert result.return_code == 1
        assert result.stdout == "out"
        assert result.stderr == stderr
    finally:
        connection.close()


def test_ssh_non_sudo_diagnostic_line_is_not_auth_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    diagnostic = SUDO_DIAGNOSTICS[0]

    async def handler(command: str, kwargs: dict[str, object]) -> object:
        del command, kwargs
        return _exit_result(1, "", diagnostic)

    fake = FakeChannelConnection(handler)
    connection = _open_fake_connection(monkeypatch, fake)
    try:
        result = connection.run(SUDO_COMMAND)
        assert result.return_code == 1
    finally:
        connection.close()


def test_ssh_sudo_success_returns_result(monkeypatch: pytest.MonkeyPatch) -> None:
    async def handler(command: str, kwargs: dict[str, object]) -> object:
        del command, kwargs
        return _exit_result(0, "active\n", "")

    fake = FakeChannelConnection(handler)
    target = SshTarget(
        host=APP_HOST,
        port=APP_PORT,
        user=APP_USER,
        known_hosts=KNOWN_HOSTS_IGNORE,
        sudo_password=SUDO_SECRET,
    )
    connection = _open_connection_with_target(monkeypatch, fake, target)
    try:
        result = connection.run(SUDO_COMMAND, sudo=True)
        assert result.ok
        assert result.stdout == "active\n"
    finally:
        connection.close()
