"""Tests for remote path helpers."""

import pytest

from deploy_kit.errors import ValidationError
from deploy_kit.paths import (
    path_expr,
    static_backup_prelude,
    validate_absolute_path,
    validate_home_or_absolute_path,
    validate_path_segment,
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
PATH_SEGMENT = "emo-dev-20261228-1200.tar.gz"
INVALID_PATH_SEGMENTS = ("", ".", "..", "a/b", "a\\b", "a\nb")
INVALID_ABSOLUTE_PATHS = ("", "relative/path", "/srv//app", "/srv/../etc", "/srv\napp")
INVALID_WORKPATHS = ("relative/path", "/")
INVALID_HOME_OR_ABSOLUTE_PATHS = (
    "",
    "relative/path",
    "~/",
    "~/../escape",
    "~/apps//app",
    "~other/app",
    "/srv\napp",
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


def test_validate_absolute_path_and_segment() -> None:
    assert validate_absolute_path("/srv/app/") == REMOTE_APP_PATH
    assert validate_absolute_path("/") == "/"
    for bad in INVALID_ABSOLUTE_PATHS:
        with pytest.raises(ValidationError):
            validate_absolute_path(bad)
    assert validate_path_segment(PATH_SEGMENT) == PATH_SEGMENT
    for bad in INVALID_PATH_SEGMENTS:
        with pytest.raises(ValidationError, match="path segment"):
            validate_path_segment(bad)


def test_validate_home_or_absolute_path() -> None:
    assert validate_home_or_absolute_path("/srv/app/") == REMOTE_APP_PATH
    assert validate_home_or_absolute_path("~") == "~"
    assert validate_home_or_absolute_path("~/apps/app/") == "~/apps/app"
    for bad in INVALID_HOME_OR_ABSOLUTE_PATHS:
        with pytest.raises(ValidationError):
            validate_home_or_absolute_path(bad)


def test_static_backup_prelude_guards_directory_identity() -> None:
    prelude = static_backup_prelude(APP_PATH, STATIC_BACKUP_DIR)
    assert f"work=$(cd {path_expr(APP_PATH)} && pwd -P)" in prelude
    assert 'test "$work" != "/"' in prelude
    assert f"host={STATIC_BACKUP_DIR_NORMALIZED}" in prelude
    assert 'test -d "$host"' in prelude
    assert 'test ! -L "$host"' in prelude
    assert 'backup_dir=$(realpath -e -- "$host")' in prelude
    assert 'test "$backup_dir" = "$host"' in prelude
    assert 'test "$backup_dir" != "/"' in prelude
    assert "static backup dir escapes workpath" in prelude
    assert prelude.endswith('cd "$work"\n')
    for bad in INVALID_WORKPATHS:
        with pytest.raises(ValidationError, match="workpath"):
            static_backup_prelude(bad, STATIC_BACKUP_DIR)
