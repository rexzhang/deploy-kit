"""Remote .env manipulation helpers."""

import re
import shlex
from urllib.parse import urlsplit, urlunsplit

from deploy_kit.errors import EnvFileError, ValidationError
from deploy_kit.paths import path_expr
from deploy_kit.ssh import SshSession

__all__ = [
    "env_set_command",
    "read_remote_env_value",
    "redis_location_with_db",
    "validate_env_key",
    "validate_env_value",
]


def validate_env_key(key: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        raise ValidationError(f"invalid env key: {key!r}")
    return key


def validate_env_value(value: str) -> str:
    if any(char in value for char in ("\n", "\r", "\x00")):
        raise ValidationError("env value must be a single line without NUL")
    return value


def redis_location_with_db(location: str, db: int) -> str:
    if db < 0:
        raise ValidationError(f"invalid Redis db: {db}")
    parsed = urlsplit(location)
    if parsed.scheme not in ("redis", "rediss") or not parsed.netloc:
        raise ValidationError("env value is not a Redis URL")
    return urlunsplit(
        (parsed.scheme, parsed.netloc, f"/{db}", parsed.query, parsed.fragment)
    )


def read_remote_env_value(conn: SshSession, workpath: str, key: str) -> str:
    safe_key = validate_env_key(key)
    command = (
        f"cd {path_expr(workpath)} && " f"grep -m1 '^{safe_key}=' .env | cut -d= -f2-"
    )
    result = conn.run(command, timeout=30.0)
    if not result.ok:
        raise EnvFileError(f"failed to read {safe_key} from remote .env")
    value = result.stdout.rstrip("\r\n")
    if not value:
        raise EnvFileError(f"remote .env has no {safe_key}")
    return value


def env_set_command(workpath: str, key: str, value: str) -> str:
    safe_key = validate_env_key(key)
    safe_value = validate_env_value(value)
    return (
        "set -eu\n"
        f"work=$(cd {path_expr(workpath)} && pwd -P)\n"
        'cd "$work"\n'
        "test -f .env\n"
        "tmp=$(mktemp .env.XXXXXX)\n"
        "trap 'rm -f \"$tmp\"' EXIT\n"
        'cp -p .env "$tmp"\n'
        f"grep -v '^{safe_key}=' .env > \"$tmp\" || true\n"
        f"printf '%s=%s\\n' {shlex.quote(safe_key)} {shlex.quote(safe_value)} >> \"$tmp\"\n"
        'mv "$tmp" .env\n'
        "trap - EXIT\n"
    )
