"""Unified quota monitoring with internal provider backends."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("rota")
except PackageNotFoundError:
    __version__ = "0.5.0"

