"""
pyylmao.handlers package

This package contains the bot's built-in handler modules.
A handler must have:
    - metadata: dict with at least a 'pattern' (regex string)
    - handle:   async function called by the bot

We expose __all__ so other code can enumerate available handlers without
touching the filesystem paths directly.
"""

import os
import pkgutil

_pkg_dir = os.path.dirname(__file__)

__all__ = [
    name
    for _, name, ispkg in pkgutil.iter_modules([_pkg_dir])
    if not ispkg and not name.startswith('_')
]

def iter_fqns(base_package: str):
    for name in __all__:
        # Defer importing heavy handlers (like 'codegen') to avoid circular imports
        yield f"{base_package}.handlers.{name}"
