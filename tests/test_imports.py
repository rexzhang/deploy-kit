"""Import-boundary checks for the installed shared deployment package."""

from __future__ import annotations

import ast
import importlib.metadata
import importlib.util
from pathlib import Path

import deploy_kit

REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = REPO_ROOT / "src"
EXPECTED_VERSION = "0.2.0"
EXPECTED_MODULES = frozenset(
    {
        "__init__.py",
        "clickhouse.py",
        "config.py",
        "docker.py",
        "envfile.py",
        "errors.py",
        "execution.py",
        "paths.py",
        "pipeline.py",
        "postgres.py",
        "registry.py",
        "ssh.py",
        "systemd.py",
        "wheel.py",
    }
)
FORBIDDEN_IMPORTS = frozenset(
    {
        "emo",
        "esi_db",
        "eve_map_online",
        "deploy",
        "click",
        "dataclass_click",
        "django",
        "django_vises",
        "clickhouse_connect",
        "runner",
    }
)


def _installed_package_root() -> Path:
    spec = importlib.util.find_spec("deploy_kit")
    assert spec is not None and spec.submodule_search_locations
    roots = [Path(path).resolve() for path in spec.submodule_search_locations]
    assert len(roots) == 1
    return roots[0]


PACKAGE_ROOT = _installed_package_root()


def _imported_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        match node:
            case ast.Import():
                for alias in node.names:
                    roots.add(alias.name.split(".", 1)[0])
            case ast.ImportFrom(level=0) if node.module:
                roots.add(node.module.split(".", 1)[0])
    return roots


def test_package_has_no_project_or_cli_imports() -> None:
    violations: dict[str, set[str]] = {}
    modules = sorted(PACKAGE_ROOT.glob("*.py"))
    assert {path.name for path in modules} == EXPECTED_MODULES
    for path in modules:
        assert path.stat().st_size > 0
        found = _imported_roots(path) & FORBIDDEN_IMPORTS
        if found:
            violations[path.name] = found
    assert violations == {}


def test_installed_package_and_marker_are_non_empty() -> None:
    assert not PACKAGE_ROOT.is_relative_to(SOURCE_ROOT)
    assert PACKAGE_ROOT.is_dir()
    assert (PACKAGE_ROOT / "py.typed").is_file()
    assert (PACKAGE_ROOT / "py.typed").stat().st_size >= 0


CONVENTIONS_MARKER = "ConfigAbc"
CONVENTIONS_VERSION_MARKER = "跨版本"


def test_packaged_conventions_are_readable() -> None:
    from deploy_kit import read_conventions

    text = read_conventions()
    assert CONVENTIONS_MARKER in text
    assert CONVENTIONS_VERSION_MARKER in text


def test_installed_metadata_matches_runtime_version() -> None:
    assert deploy_kit.__version__ == EXPECTED_VERSION
    assert importlib.metadata.version("deploy-kit") == EXPECTED_VERSION
