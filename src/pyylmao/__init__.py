"""
Lightweight package initializer with lazy submodule loading.

Avoid importing heavy/optional dependencies at import time (e.g., pipreqs in utils).
Access submodules via attribute access, which loads them on demand.
"""

from importlib import import_module
from typing import List

__version__ = "0.1.0"

_SUBMODULES: List[str] = [
    "acl",
    "config",
    "utils",
    "common",
    "handlers",
    "helpers",
    "logger",
    "ircbot",
    "kv",
    "runner",
    "loader",
]

__all__ = list(_SUBMODULES)

def __getattr__(name: str):
    if name in _SUBMODULES:
        return import_module(f".{name}", __name__)
    raise AttributeError(name)

def __dir__():
    return sorted(list(globals().keys()) + _SUBMODULES)
