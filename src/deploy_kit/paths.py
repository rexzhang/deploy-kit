"""Remote shell path helpers."""

import shlex
from pathlib import PurePosixPath

from deploy_kit.errors import ValidationError

__all__ = [
    "path_expr",
    "validate_static_backup_host_dir",
    "work_prelude",
]


def path_expr(raw: str) -> str:
    """Convert a configured path (supporting a leading ~) to a shell expression."""
    if raw == "~":
        return '"$HOME"'
    if raw.startswith("~/"):
        return '"$HOME"/' + shlex.quote(raw[2:])
    return shlex.quote(raw)


def work_prelude(workpath: str) -> str:
    """Emit shell commands that resolve and enter the remote work directory."""
    return f"set -e\nwork=$(cd {path_expr(workpath)} && pwd -P)\n" 'cd "$work"\n'


def validate_static_backup_host_dir(raw: str) -> str:
    """Validate and normalize a host-side static backup directory path."""
    if not raw or raw != raw.strip() or "\n" in raw or "\x00" in raw:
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
