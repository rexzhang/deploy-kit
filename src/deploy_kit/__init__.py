"""Shared deployment primitives.

Repository guide: https://gitea.h.rexzhang.com:55555/rex/deploy-kit/src/branch/main/docs/index.md
"""

from importlib import resources

__all__ = ["__version__", "read_conventions"]

__version__ = "0.3.0"


def read_conventions() -> str:
    """Return the packaged cross-project deployment conventions.

    The result is the UTF-8 contents of ``CONVENTIONS.md`` shipped alongside
    the package. It contains mandatory rules for consumer projects and links
    to the repository guides for detailed workflows.
    """
    return (
        resources.files(__name__).joinpath("CONVENTIONS.md").read_text(encoding="utf-8")
    )
