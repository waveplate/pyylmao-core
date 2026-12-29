import os
import importlib
from pathlib import Path

_backends_dir = Path(__file__).parent / "backends"
_current_backend = None
_current_backend_name = None

def _load_backend(backend_name):
    """Load a backend by name and return the backend module."""
    backend_name = backend_name.strip().lower()
    backend_path = _backends_dir / backend_name

    # Validate backend existence
    if not (backend_path.is_dir() and (backend_path / "__init__.py").is_file()):
        raise ImportError(f"No such KV backend: {backend_name!r} in {_backends_dir}")

    # Import dynamically
    module_path = f"{__name__}.backends.{backend_name}"
    return importlib.import_module(module_path), backend_name

def use_backend(backend_name):
    """Switch to a different backend at runtime."""
    global _current_backend, _current_backend_name
    _current_backend, _current_backend_name = _load_backend(backend_name)
    
    # Update globals with new backend functions
    for func in _current_backend._exports:
        globals()[func] = getattr(_current_backend, func)

# SQLite is the supported runtime backend. Core services and command modules
# use KvContext, which requires transactional read-modify-write behavior.
default_backend_name = os.getenv("KVSTORE_BACKEND", "sqlite")
_current_backend, _current_backend_name = _load_backend(default_backend_name)

INFO = {
    "backend": _current_backend_name
}

# Re-export backend functions
for func in _current_backend._exports:
    globals()[func] = getattr(_current_backend, func)

__all__ = _current_backend._exports + ["use_backend"]
