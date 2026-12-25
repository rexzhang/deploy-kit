"""Import-boundary checks for the shared deployment package."""

import ast
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src" / "deploy_kit"
FORBIDDEN_IMPORTS = frozenset(
    {
        "emo",
        "esi_db",
        "eve_map_online",
        "deploy",
        "click",
        "dataclass_click",
        "django",
    }
)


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
    for path in sorted(PACKAGE_ROOT.glob("*.py")):
        found = _imported_roots(path) & FORBIDDEN_IMPORTS
        if found:
            violations[path.name] = found
    assert violations == {}
