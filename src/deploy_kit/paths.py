"""Remote shell path helpers.

Repository guide: https://github.com/rexzhang/deploy-kit/blob/main/docs/ssh.md
"""

import shlex
from pathlib import PurePosixPath

from deploy_kit.errors import ValidationError

__all__ = [
    "path_expr",
    "static_backup_prelude",
    "validate_absolute_path",
    "validate_home_or_absolute_path",
    "validate_path_segment",
    "validate_static_backup_host_dir",
    "work_prelude",
]


def _validate_path_text(raw: str, *, name: str) -> str:
    if (
        not isinstance(raw, str)
        or not raw
        or raw != raw.strip()
        or any(ord(char) < 32 or ord(char) == 127 for char in raw)
    ):
        raise ValidationError(f"{name} must be a non-empty single-line path")
    return raw


def validate_absolute_path(raw: str) -> str:
    """Validate and normalize a POSIX absolute path.

    Rejects non-strings, empty/whitespace-padded values, control characters
    (including DEL), relative paths, `//` empty segments, and `..` segments.
    Returns the normalized path; `/` is allowed and trailing slashes are
    removed. Raises `ValidationError` on invalid input.
    """
    value = _validate_path_text(raw, name="path")
    if not value.startswith("/"):
        raise ValidationError("path must be an absolute path")
    if "//" in value:
        raise ValidationError("path must not contain empty segments")
    if ".." in value.split("/"):
        raise ValidationError("path cannot contain '..'")
    return str(PurePosixPath(value))


def validate_home_or_absolute_path(raw: str) -> str:
    """Validate a POSIX absolute or home-relative (`~`, `~/...`) path.

    Applies the single-line/text rules of `_validate_path_text`; `~` alone is
    allowed, `~/` prefixes a normalized relative path without empty or `..`
    segments, and absolute paths follow `validate_absolute_path`. Returns the
    normalized path or raises `ValidationError`.
    """
    value = _validate_path_text(raw, name="path")
    if value == "~":
        return value
    if value.startswith("~/"):
        suffix = value[2:]
        if (
            not suffix
            or suffix.startswith("/")
            or "//" in suffix
            or ".." in suffix.split("/")
        ):
            raise ValidationError("invalid home-relative path")
        normalized = str(PurePosixPath(suffix))
        if normalized == ".":
            raise ValidationError("invalid home-relative path")
        return f"~/{normalized}"
    return validate_absolute_path(value)


def validate_path_segment(raw: str) -> str:
    """Validate one safe path segment without separators or traversal.

    Applies the single-line/text rules of `_validate_path_text`, then rejects
    `.`, `..`, `/`, and `\\`. Returns the unchanged segment or raises
    `ValidationError`.
    """
    value = _validate_path_text(raw, name="path segment")
    if value in (".", "..") or "/" in value or "\\" in value:
        raise ValidationError("invalid path segment")
    return value


def path_expr(raw: str) -> str:
    """Convert a configured path (supporting a leading `~`) to a shell expression.

    `~` becomes `"$HOME"`, `~/suffix` becomes `"$HOME"/` plus a shell-quoted
    suffix, and every other value is shell-quoted literally. This function
    performs no path validation; validate input paths before calling it when
    inputs are untrusted.
    """
    if raw == "~":
        return '"$HOME"'
    if raw.startswith("~/"):
        return '"$HOME"/' + shlex.quote(raw[2:])
    return shlex.quote(raw)


def work_prelude(workpath: str) -> str:
    """Emit shell commands that resolve and enter the remote work directory.

    Runs under `set -e`, resolves the physical path with `cd ... && pwd -P`
    into shell variable `work`, and changes into it. The path is not validated
    here; callers must validate it before interpolation.
    """
    return f"set -e\nwork=$(cd {path_expr(workpath)} && pwd -P)\n" 'cd "$work"\n'


def validate_static_backup_host_dir(raw: str) -> str:
    """Validate and normalize a host-side static backup directory path.

    Requires a non-empty, trimmed, single-line absolute path without control
    characters or `..` segments. Rejects root and normalized double-slash
    paths because the directory must be a controlled non-root location.
    Returns the normalized path or raises `ValidationError`.
    """
    if (
        not raw
        or raw != raw.strip()
        or any(ord(char) < 32 or ord(char) == 127 for char in raw)
    ):
        raise ValidationError(
            "static_backup_host_dir must be a non-empty single-line path"
        )
    if not raw.startswith("/"):
        raise ValidationError("static_backup_host_dir must be an absolute path")
    if ".." in raw.split("/"):
        raise ValidationError(f"static_backup_host_dir cannot contain '..': {raw!r}")
    normalized = str(PurePosixPath(raw))
    if normalized == "/" or normalized.startswith("//"):
        raise ValidationError(
            f"static_backup_host_dir is not a controlled directory: {raw!r}"
        )
    return normalized


def static_backup_prelude(workpath: str, host_dir: str) -> str:
    """Validate that a static backup directory is inside `workpath` before use.

    `workpath` must be a single-line absolute or `~`/`~/...` path that is not
    root; `host_dir` must pass `validate_static_backup_host_dir`. The returned
    shell guard resolves `work`, requires it not to be `/`, requires `host` to
    be an existing non-symlink directory whose `realpath -e` equals the
    configured literal path and is not `/`, ensures `backup_dir` is strictly
    beneath `$work/`, and finally changes into `$work`. It creates no
    directories and exits non-zero when a guard fails. Raises
    `ValidationError` while constructing invalid inputs.
    """
    work = _validate_path_text(workpath, name="workpath")
    if not (work.startswith("/") or work == "~" or work.startswith("~/")):
        raise ValidationError("workpath must be an absolute or home-relative path")
    if work.startswith("/") and str(PurePosixPath(work)) == "/":
        raise ValidationError("workpath must not be the root directory")
    host = validate_static_backup_host_dir(host_dir)
    return (
        "set -e\n"
        f"work=$(cd {path_expr(work)} && pwd -P)\n"
        'test "$work" != "/"\n'
        f"host={shlex.quote(host)}\n"
        'test -d "$host"\n'
        'test ! -L "$host"\n'
        'backup_dir=$(realpath -e -- "$host")\n'
        'test "$backup_dir" = "$host"\n'
        'test "$backup_dir" != "/"\n'
        'case "$backup_dir" in "$work"/*) ;; *) '
        'echo "static backup dir escapes workpath" >&2; exit 1;; esac\n'
        'cd "$work"\n'
    )
