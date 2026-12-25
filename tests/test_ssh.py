"""Tests for the SSH facade and jump parsing."""

import pytest

from deploy_kit.ssh import (
    SshConnection,
    SshError,
    SshTarget,
    parse_ssh_jump,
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
        with pytest.raises(RuntimeError, match="invalid jump value"):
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
            (JUMP_HOST, JUMP_PORT, JUMP_USER, {"known_hosts": None}),
            (
                APP_HOST,
                APP_PORT,
                APP_USER,
                {"known_hosts": None, "tunnel": jump_conn},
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
