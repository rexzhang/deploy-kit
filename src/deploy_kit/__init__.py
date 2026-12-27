"""Shared deployment primitives."""

from importlib import resources

__all__ = ["__version__", "read_conventions"]

__version__ = "0.2.0"


def read_conventions() -> str:
    """Return the packaged cross-project deployment conventions."""
    return (
        resources.files(__name__).joinpath("CONVENTIONS.md").read_text(encoding="utf-8")
    )
