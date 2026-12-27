"""Tests for remote path helpers."""

import pytest

from deploy_kit.errors import ValidationError
from deploy_kit.paths import (
    path_expr,
    validate_static_backup_host_dir,
    work_prelude,
)

APP_PATH = "~/apps/app"
REMOTE_APP_PATH = "/srv/app"
STATIC_BACKUP_DIR = "/srv/app/backups/static-data/"
STATIC_BACKUP_DIR_NORMALIZED = "/srv/app/backups/static-data"
INVALID_STATIC_BACKUP_DIRS = (
    "",
    "backups/static-data",
    "/",
    "/tmp/../etc",
    "/tmp\n",
)


def test_path_expr() -> None:
    assert path_expr("~") == '"$HOME"'
    assert path_expr(APP_PATH) == '"$HOME"/apps/app'
    assert path_expr(REMOTE_APP_PATH) == REMOTE_APP_PATH
    assert path_expr("/srv/my app") == "'/srv/my app'"


def test_work_prelude_changes_directory() -> None:
    assert work_prelude(APP_PATH) == (
        'set -e\nwork=$(cd "$HOME"/apps/app && pwd -P)\ncd "$work"\n'
    )


def test_validate_static_backup_host_dir() -> None:
    assert (
        validate_static_backup_host_dir(STATIC_BACKUP_DIR)
        == STATIC_BACKUP_DIR_NORMALIZED
    )
    for bad in INVALID_STATIC_BACKUP_DIRS:
        with pytest.raises(ValidationError, match="static_backup_host_dir"):
            validate_static_backup_host_dir(bad)
