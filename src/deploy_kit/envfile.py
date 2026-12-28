"""Remote .env manipulation helpers.

Repository guide: https://gitea.h.rexzhang.com:55555/rex/deploy-kit/src/branch/main/docs/ssh.md
"""

import re
import shlex
from urllib.parse import urlsplit, urlunsplit

from deploy_kit.errors import EnvFileError, ValidationError
from deploy_kit.paths import path_expr, validate_absolute_path
from deploy_kit.ssh import SshSession

__all__ = [
    "env_set_command",
    "read_remote_env_value",
    "redis_location_with_db",
    "validate_env_key",
    "validate_env_value",
]

DEFAULT_ENV_FILE = ".env"


def validate_env_key(key: str) -> str:
    """Validate and return a shell-compatible environment variable key.

    Keys must match `[A-Za-z_][A-Za-z0-9_]*`; anything else raises
    `ValidationError`.
    """
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        raise ValidationError(f"invalid env key: {key!r}")
    return key


def validate_env_value(value: str) -> str:
    """Validate and return one environment value.

    Rejects CR, LF, and NUL characters. Empty strings and shell
    metacharacters are permitted because callers quote values when building
    shell commands. Raises `ValidationError` for forbidden characters.
    """
    if any(char in value for char in ("\n", "\r", "\x00")):
        raise ValidationError("env value must be a single line without NUL")
    return value


def redis_location_with_db(location: str, db: int) -> str:
    """Return a Redis URL with its database path set to `db`.

    Requires a non-negative integer database and a `redis` or `rediss` URL
    with a non-empty network location. Preserves the netloc, query, and
    fragment while replacing the path with `/<db>`. Raises `ValidationError`
    for an invalid database or URL.
    """
    if db < 0:
        raise ValidationError(f"invalid Redis db: {db}")
    parsed = urlsplit(location)
    if parsed.scheme not in ("redis", "rediss") or not parsed.netloc:
        raise ValidationError("env value is not a Redis URL")
    return urlunsplit(
        (parsed.scheme, parsed.netloc, f"/{db}", parsed.query, parsed.fragment)
    )


def _validate_env_file(env_file: str) -> str:
    if (
        not isinstance(env_file, str)
        or not env_file
        or env_file != env_file.strip()
        or any(ord(char) < 32 or ord(char) == 127 for char in env_file)
    ):
        raise ValidationError("env file must be a non-empty single-line path")
    if env_file.endswith("/"):
        raise ValidationError("env file must not be a directory path")
    if ".." in env_file.split("/"):
        raise ValidationError("env file cannot contain '..'")
    if env_file.startswith("/"):
        return validate_absolute_path(env_file)
    if env_file == "~" or env_file.startswith("~") and not env_file.startswith("~/"):
        raise ValidationError("env file must be absolute, relative or under ~/")
    return env_file


def read_remote_env_value(
    conn: SshSession,
    workpath: str,
    key: str,
    *,
    env_file: str = DEFAULT_ENV_FILE,
    timeout: float | None = 30.0,
) -> str:
    """Read the first matching `key` value from a remote env file.

    Validates `key` and `env_file` locally before running a quoted `grep -m1`
    command in the resolved `workpath`. `env_file` may be relative to
    `workpath`, absolute, or `~`/`~/...`; paths with controls, surrounding
    whitespace, `..`, trailing slashes, or malformed `~` prefixes raise
    `ValidationError` before SSH is called. `--` terminates file options.

    Only the text after the first `=` is returned, with trailing CR/LF
    stripped. A failed command or missing/empty value raises `EnvFileError`.
    `timeout` is passed to the session run.
    """
    safe_key = validate_env_key(key)
    file_expr = path_expr(_validate_env_file(env_file))
    command = (
        f"cd {path_expr(workpath)} && "
        f"grep -m1 '^{safe_key}=' -- {file_expr} | cut -d= -f2-"
    )
    result = conn.run(command, timeout=timeout)
    if not result.ok:
        raise EnvFileError(f"failed to read {safe_key} from remote env file")
    value = result.stdout.rstrip("\r\n")
    if not value:
        raise EnvFileError(f"remote env file has no {safe_key}")
    return value


def env_set_command(
    workpath: str,
    key: str,
    value: str,
    *,
    env_file: str = DEFAULT_ENV_FILE,
) -> str:
    """Build a shell command that atomically sets one key in a remote env file.

    Validates key, value, and `env_file` immediately (same path rules as
    `read_remote_env_value`) and returns a command without executing it. The
    command requires the target file to exist, resolves `workpath`, creates a
    same-directory temporary file preserving its mode, removes all exact-key
    lines, appends `KEY=VALUE`, and atomically replaces the target with `mv`.
    A trap removes the temporary file on failure. Missing target files cause
    the shell script to fail; the command does not create them. Shell entry
    handling prevents values or file names starting with `-` from being
    interpreted as options.
    """
    safe_key = validate_env_key(key)
    safe_value = validate_env_value(value)
    file_expr = path_expr(_validate_env_file(env_file))
    return (
        "set -eu\n"
        f"work=$(cd {path_expr(workpath)} && pwd -P)\n"
        'cd "$work"\n'
        f"test -f {file_expr}\n"
        f"tmp=$(mktemp -- {file_expr}.XXXXXX)\n"
        "trap 'rm -f -- \"$tmp\"' EXIT\n"
        f'cp -p -- {file_expr} "$tmp"\n'
        f"grep -v '^{safe_key}=' -- {file_expr} > \"$tmp\" || true\n"
        f"printf '%s=%s\\n' {shlex.quote(safe_key)} {shlex.quote(safe_value)} >> \"$tmp\"\n"
        f'mv -- "$tmp" {file_expr}\n'
        "trap - EXIT\n"
    )
