"""Exposes the package version as a single importable string.

The authoritative version lives in pyproject.toml [project] version.
At runtime it is read from the installed package metadata so there is
no duplication. When the package is not installed (e.g. bare source
checkout) a dev sentinel is returned instead of raising an error.
"""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__: str = version("smtp2api")
except PackageNotFoundError:
    __version__ = "0.0.0.dev0"
