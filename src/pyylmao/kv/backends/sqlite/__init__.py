import re
import os
try:
    import jq
except ImportError:
    jq = None

import json
import sqlite3
import logging
import threading

from contextlib import contextmanager

try:
    from deepdiff import DeepDiff
except ImportError:
    DeepDiff = None
from typing import Optional, Literal, Union, Any, Type, TypeVar, overload, cast

from enum import Enum, auto

from ..common import (
    _coerce_input_value,
    _split_path,
)

from fancyjson import render_json_tree

logger = logging.getLogger(__name__)

_sentinel = object()
PathLike = Union[str, list[Any], tuple[Any, ...]]

_exports = [
    "kv_get",
    "kv_set",
    "kv_merge",
    "kv_append",
    "kv_delete",
    "kv_keys",
    "kv_query",
    "kv_backend_info",
    "KvContext",
    "KvResult",
    "KvFlag",
    "KvStats",
    "KvError",
    "KvOperationError",
]

def kv_backend_info():
    return {
        "name": "sqlite",
        "version": "1.0.0",
        "layout": "namespace-documents",
    }

def _db_path(db_path: str = "kvstore.db"):
    """Return path to the SQLite database.

    ``KVSTORE_FILE`` is the exact filename when configured. Relative paths are
    resolved from ``PYYLMAO_HOME``. For compatibility with older releases that
    automatically appended ``.db``, an existing legacy file is still used.
    """
    home = os.path.abspath(
        os.path.expanduser(os.environ.get("PYYLMAO_HOME", os.getcwd()))
    )
    base = os.environ.get("KVSTORE_FILE")
    if base:
        db_path = os.path.expanduser(base)
        if not os.path.isabs(db_path):
            db_path = os.path.join(home, db_path)
        legacy_path = db_path + ".db"
        if not os.path.exists(db_path) and os.path.exists(legacy_path):
            logger.warning(
                "Using legacy KV database path %s; set KVSTORE_FILE to that "
                "exact filename to silence this warning",
                legacy_path,
            )
            db_path = legacy_path
    else:
        data_dir = os.environ.get("PYYLMAO_DATA_DIR", home)
        data_dir = os.path.expanduser(data_dir)
        if not os.path.isabs(data_dir):
            data_dir = os.path.join(home, data_dir)
        db_path = os.path.join(data_dir, db_path)

    db_path = os.path.abspath(db_path)
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    return db_path


_SCHEMA_VERSION = "2"
_init_lock = threading.Lock()
_initialized_paths: dict[str, tuple[int, int]] = {}


def _encode_namespace(parts: list[str]) -> str:
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


def _decode_namespace(value: str) -> list[str]:
    parts = json.loads(value)
    if not isinstance(parts, list) or not parts:
        raise ValueError(f"Invalid KV namespace: {value!r}")
    return [str(part) for part in parts]


def _encode_value(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def _partition_store(data: dict) -> list[tuple[list[str], Any]]:
    """Split the logical root into independently writable documents."""
    documents: list[tuple[list[str], Any]] = []
    for root_key, root_value in data.items():
        root = str(root_key)
        if isinstance(root_value, dict) and root_value:
            for child_key, child_value in root_value.items():
                documents.append(([root, str(child_key)], child_value))
        else:
            documents.append(([root], root_value))
    return documents


def _write_document(conn: sqlite3.Connection, namespace: list[str], value: Any) -> None:
    conn.execute(
        """
        INSERT INTO kv_documents(namespace, data, revision)
        VALUES (?, ?, 0)
        ON CONFLICT(namespace) DO UPDATE SET
            data = excluded.data,
            revision = kv_documents.revision + 1
        """,
        (_encode_namespace(namespace), _encode_value(value)),
    )


def _replace_store(conn: sqlite3.Connection, data: dict) -> None:
    if not isinstance(data, dict):
        raise ValueError("The root KV value must be a JSON object")
    conn.execute("DELETE FROM kv_documents")
    conn.executemany(
        "INSERT INTO kv_documents(namespace, data, revision) VALUES (?, ?, 0)",
        [
            (_encode_namespace(namespace), _encode_value(value))
            for namespace, value in _partition_store(data)
        ],
    )


def _assemble_documents(rows) -> dict:
    root: dict[str, Any] = {}
    decoded = [(_decode_namespace(namespace), json.loads(data)) for namespace, data in rows]
    for parts, value in sorted(decoded, key=lambda item: len(item[0])):
        if len(parts) == 1:
            root[parts[0]] = value
            continue
        parent = root.setdefault(parts[0], {})
        if not isinstance(parent, dict):
            raise ValueError(f"Conflicting KV documents below {parts[0]!r}")
        parent[parts[1]] = value
    return root


def _ensure_schema(conn: sqlite3.Connection, path: str) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS kv_documents (
            namespace TEXT PRIMARY KEY,
            data TEXT NOT NULL CHECK (json_valid(data)),
            revision INTEGER NOT NULL DEFAULT 0
        ) WITHOUT ROWID
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS kv_metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        ) WITHOUT ROWID
        """
    )

    # Migrate the original one-row JSON document transactionally. The legacy
    # table is dropped only after the reconstructed namespace rows compare
    # equal to the source document.
    conn.execute("BEGIN IMMEDIATE")
    try:
        legacy_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kv_store'"
        ).fetchone()
        if legacy_exists:
            document_count = conn.execute("SELECT COUNT(*) FROM kv_documents").fetchone()[0]
            legacy_row = conn.execute("SELECT data FROM kv_store WHERE id=1").fetchone()
            legacy_data = json.loads(legacy_row[0]) if legacy_row else {}
            if not isinstance(legacy_data, dict):
                raise ValueError("Legacy KV root is not a JSON object")
            if document_count:
                raise RuntimeError(
                    "Both legacy kv_store and kv_documents contain data; refusing an ambiguous migration"
                )
            _replace_store(conn, legacy_data)
            reconstructed = _assemble_documents(
                conn.execute("SELECT namespace, data FROM kv_documents").fetchall()
            )
            if reconstructed != legacy_data:
                raise RuntimeError("KV namespace migration verification failed")
            conn.execute("DROP TABLE kv_store")
            logger.info(
                "Migrated legacy KV database at %s into %d namespace document(s)",
                path,
                len(_partition_store(legacy_data)),
            )
        conn.execute(
            "INSERT OR REPLACE INTO kv_metadata(key, value) VALUES ('schema_version', ?)",
            (_SCHEMA_VERSION,),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _connect(timeout: float = 30.0):
    path = _db_path()
    conn = sqlite3.connect(path, timeout=timeout, isolation_level=None)
    conn.execute("PRAGMA busy_timeout=30000")
    with _init_lock:
        stat = os.stat(path)
        identity = (stat.st_dev, stat.st_ino)
        if _initialized_paths.get(path) != identity:
            _ensure_schema(conn, path)
            stat = os.stat(path)
            _initialized_paths[path] = (stat.st_dev, stat.st_ino)
    return conn

@contextmanager
def _atomic_transaction():
    """Run a write while allowing WAL readers to retain their snapshots."""
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

def _load_store(conn: Optional[sqlite3.Connection] = None) -> dict:
    close_after = False
    if conn is None:
        conn = _connect()
        close_after = True
        conn.execute("BEGIN")
    try:
        rows = conn.execute("SELECT namespace, data FROM kv_documents").fetchall()
        return _assemble_documents(rows)
    finally:
        if close_after:
            conn.execute("COMMIT")
            conn.close()

def _save_store(data: dict, conn: Optional[sqlite3.Connection] = None) -> None:
    close_after = False
    if conn is None:
        conn = _connect()
        close_after = True
        conn.execute("BEGIN IMMEDIATE")
    try:
        _replace_store(conn, data)
        if close_after:
            conn.execute("COMMIT")
    except Exception:
        if close_after:
            conn.execute("ROLLBACK")
        raise
    finally:
        if close_after:
            conn.close()


def _read_document(conn: sqlite3.Connection, namespace: list[str]):
    row = conn.execute(
        "SELECT data FROM kv_documents WHERE namespace=?",
        (_encode_namespace(namespace),),
    ).fetchone()
    return json.loads(row[0]) if row else _sentinel


def _locate_document(conn: sqlite3.Connection, parts: list[str]):
    for length in (min(2, len(parts)), 1):
        namespace = parts[:length]
        value = _read_document(conn, namespace)
        if value is not _sentinel:
            return namespace, value
    return None, _sentinel


def _traverse(value: Any, parts: list[str], display_path: str) -> Any:
    current = value
    for part in parts:
        if isinstance(current, dict):
            if part not in current:
                raise KvOperationError(KvError.NOT_FOUND, f"Key '{part}' not found at '{display_path}'")
            current = current[part]
        elif isinstance(current, list):
            try:
                current = current[int(part)]
            except ValueError:
                raise KvOperationError(KvError.INVALID_KEY, f"Cannot use non-integer key '{part}' on a list")
            except IndexError:
                raise KvOperationError(KvError.INVALID_INDEX, f"List index {part} is out of bounds")
        else:
            raise KvOperationError(
                KvError.NOT_TRAVERSABLE,
                f"Path component '{part}' is below a non-container value at '{display_path}'",
            )
    return current


def _top_level_value(conn: sqlite3.Connection, root_key: str):
    matching = []
    for encoded_namespace, data in conn.execute("SELECT namespace, data FROM kv_documents"):
        namespace = _decode_namespace(encoded_namespace)
        if namespace[0] == root_key:
            matching.append((encoded_namespace, data))
    if not matching:
        return _sentinel
    return _assemble_documents(matching)[root_key]


def _set_nested(current: Any, parts: list[str], value: Any, allow_type_override: bool) -> Any:
    if not parts:
        return value
    if current is _sentinel:
        current = [] if parts[0].isdigit() else {}
    elif not isinstance(current, (dict, list)):
        if not allow_type_override:
            raise KvOperationError(KvError.NOT_TRAVERSABLE, "Cannot traverse through a scalar value")
        current = [] if parts[0].isdigit() else {}

    parent = current
    for index, part in enumerate(parts[:-1]):
        next_is_index = parts[index + 1].isdigit()
        if isinstance(parent, dict):
            child = parent.get(part, _sentinel)
            if child is _sentinel:
                child = [] if next_is_index else {}
                parent[part] = child
            elif not isinstance(child, (dict, list)):
                if not allow_type_override:
                    raise KvOperationError(
                        KvError.NOT_TRAVERSABLE,
                        f"Cannot traverse through non-container at '{part}'",
                    )
                child = [] if next_is_index else {}
                parent[part] = child
            parent = child
        elif isinstance(parent, list):
            try:
                item_index = int(part)
            except ValueError:
                raise KvOperationError(KvError.INVALID_KEY, f"Cannot use '{part}' on a list")
            while item_index >= len(parent):
                parent.append({})
            child = parent[item_index]
            if not isinstance(child, (dict, list)):
                if not allow_type_override:
                    raise KvOperationError(KvError.NOT_TRAVERSABLE, f"List item {part} is not a container")
                child = [] if next_is_index else {}
                parent[item_index] = child
            parent = child
        else:
            raise KvOperationError(KvError.NOT_TRAVERSABLE, f"Cannot traverse through '{part}'")

    leaf = parts[-1]
    if isinstance(parent, dict):
        parent[leaf] = value
    elif isinstance(parent, list):
        try:
            item_index = int(leaf)
        except ValueError:
            raise KvOperationError(KvError.INVALID_KEY, f"Cannot use '{leaf}' on a list")
        while item_index >= len(parent):
            parent.append({})
        parent[item_index] = value
    else:
        raise KvOperationError(KvError.NOT_TRAVERSABLE, f"Cannot set '{leaf}'")
    return current


def _delete_nested(current: Any, parts: list[str]) -> Any:
    if not parts:
        return _sentinel
    node = current
    stack: list[tuple[Any, Any]] = []
    for part in parts[:-1]:
        if isinstance(node, dict):
            if part not in node:
                raise KvOperationError(KvError.NOT_FOUND, f"Key '{part}' not found")
            stack.append((node, part))
            node = node[part]
        elif isinstance(node, list):
            try:
                item_index = int(part)
                stack.append((node, item_index))
                node = node[item_index]
            except ValueError:
                raise KvOperationError(KvError.INVALID_KEY, f"Cannot use '{part}' on a list")
            except IndexError:
                raise KvOperationError(KvError.INVALID_INDEX, f"List index {part} is out of bounds")
        else:
            raise KvOperationError(KvError.NOT_TRAVERSABLE, f"Cannot traverse through '{part}'")

    leaf = parts[-1]
    if isinstance(node, dict):
        if leaf not in node:
            raise KvOperationError(KvError.NOT_FOUND, f"Key '{leaf}' not found")
        del node[leaf]
    elif isinstance(node, list):
        try:
            del node[int(leaf)]
        except ValueError:
            raise KvOperationError(KvError.INVALID_KEY, f"Cannot use '{leaf}' on a list")
        except IndexError:
            raise KvOperationError(KvError.INVALID_INDEX, f"List index {leaf} is out of bounds")
    else:
        raise KvOperationError(KvError.NOT_TRAVERSABLE, f"Cannot delete '{leaf}'")

    for parent, key in reversed(stack):
        child = parent[key]
        if isinstance(child, dict) and not child:
            if isinstance(parent, dict):
                del parent[key]
            else:
                del parent[key]
        else:
            break
    return current


def _append_nested(current: Any, parts: list[str], value: Any, maxlen: Optional[int]) -> Any:
    if not parts:
        if current is _sentinel:
            target = value if isinstance(value, list) else [value]
        elif isinstance(current, list):
            target = current
            target.extend(value if isinstance(value, list) else [value])
        else:
            raise KvOperationError(KvError.KEY_EXISTS, "Target exists and is not a list")
        if maxlen is not None and len(target) > maxlen:
            del target[: len(target) - maxlen]
        return target

    if current is _sentinel:
        current = {}
    if not isinstance(current, (dict, list)):
        raise KvOperationError(KvError.NOT_TRAVERSABLE, "Cannot append below a scalar value")
    parent = current
    for part in parts[:-1]:
        if isinstance(parent, dict):
            if part not in parent:
                parent[part] = {}
            if not isinstance(parent[part], (dict, list)):
                raise KvOperationError(KvError.NOT_TRAVERSABLE, f"Cannot traverse through '{part}'")
            parent = parent[part]
        elif isinstance(parent, list):
            try:
                parent = parent[int(part)]
            except ValueError:
                raise KvOperationError(KvError.INVALID_KEY, f"Cannot use '{part}' on a list")
            except IndexError:
                raise KvOperationError(KvError.INVALID_INDEX, f"List index {part} is out of bounds")
        else:
            raise KvOperationError(KvError.NOT_TRAVERSABLE, f"Cannot traverse through '{part}'")

    leaf = parts[-1]
    if not isinstance(parent, dict):
        raise KvOperationError(KvError.NOT_TRAVERSABLE, "Append target must be a dictionary key")
    if leaf not in parent:
        parent[leaf] = value if isinstance(value, list) else [value]
    elif isinstance(parent[leaf], list):
        parent[leaf].extend(value if isinstance(value, list) else [value])
    else:
        raise KvOperationError(KvError.KEY_EXISTS, f"Key '{leaf}' exists and is not a list")
    target = parent[leaf]
    if maxlen is not None and len(target) > maxlen:
        del target[: len(target) - maxlen]
    return current


def _path_parts(path: PathLike) -> list[str]:
    if isinstance(path, (list, tuple)):
        return [str(part) for part in path if str(part)]
    return _split_path(path)


def _display_path(path: PathLike) -> str:
    if isinstance(path, (list, tuple)):
        return ".".join(str(part) for part in path)
    return str(path)


T = TypeVar("T")

def kv_get(path: PathLike, *, default: Optional[T] = _sentinel, expect: Optional[Type[T]] = None) -> T:
    parts = _path_parts(path)
    display_path = _display_path(path)
    conn = _connect()
    try:
        conn.execute("BEGIN")
        if not parts:
            value = _load_store(conn)
        elif len(parts) == 1:
            value = _top_level_value(conn, parts[0])
        else:
            namespace, document = _locate_document(conn, parts)
            if document is _sentinel:
                value = _sentinel
            else:
                value = _traverse(document, parts[len(namespace):], display_path)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        if default is not _sentinel:
            return cast(T, default)
        raise
    finally:
        conn.close()

    if value is _sentinel:
        if default is not _sentinel:
            return cast(T, default)
        raise KvOperationError(KvError.NOT_FOUND, f"Key '{display_path}' not found")
    if expect is not None and not isinstance(value, expect):
        if default is not _sentinel:
            return cast(T, default)
        raise KvOperationError(
            KvError.TYPE_MISMATCH,
            f"Value at '{display_path}' is not of expected type {expect.__name__}",
        )
    return cast(T, value)


def kv_set(path: PathLike, value: Any, allow_type_override: bool = False) -> bool:
    parts = _path_parts(path)
    if not parts:
        raise KvOperationError(KvError.INVALID_KEY, "Key path must not be empty")
    coerced_value = _coerce_input_value(value)
    with _atomic_transaction() as conn:
        if len(parts) == 1:
            data = _load_store(conn)
            data = _set_nested(data, parts, coerced_value, allow_type_override)
            _replace_store(conn, data)
        else:
            namespace, document = _locate_document(conn, parts)
            if namespace is None:
                namespace = parts[:2]
                document = _sentinel
            document = _set_nested(
                document,
                parts[len(namespace):],
                coerced_value,
                allow_type_override,
            )
            _write_document(conn, namespace, document)
    return True


def kv_delete(path: PathLike) -> bool:
    parts = _path_parts(path)
    if not parts:
        return False
    with _atomic_transaction() as conn:
        if len(parts) == 1:
            data = _load_store(conn)
            updated = _delete_nested(data, parts)
            _replace_store(conn, updated)
        else:
            namespace, document = _locate_document(conn, parts)
            if namespace is None:
                raise KvOperationError(KvError.NOT_FOUND, f"Key '{_display_path(path)}' not found")
            local_parts = parts[len(namespace):]
            updated = _delete_nested(document, local_parts)
            if updated is _sentinel or (local_parts and isinstance(updated, dict) and not updated):
                conn.execute(
                    "DELETE FROM kv_documents WHERE namespace=?",
                    (_encode_namespace(namespace),),
                )
            else:
                _write_document(conn, namespace, updated)
    return True

def kv_append(path: PathLike, value, maxlen: Optional[int] = None) -> bool:
    if maxlen is not None and maxlen < 0:
        raise KvOperationError(KvError.INVALID_INDEX, "maxlen must be zero or greater")
    parts = _path_parts(path)
    if not parts:
        return False
    parsed = _coerce_input_value(value)
    with _atomic_transaction() as conn:
        if len(parts) == 1:
            data = _load_store(conn)
            updated = _append_nested(data, parts, parsed, maxlen)
            _replace_store(conn, updated)
        else:
            namespace, document = _locate_document(conn, parts)
            if namespace is None:
                namespace = parts[:2]
                document = _sentinel
            updated = _append_nested(document, parts[len(namespace):], parsed, maxlen)
            _write_document(conn, namespace, updated)
    return True

def kv_keys(path: PathLike = ".") -> list[Union[str, int]]:
    value = kv_get(path)
    if isinstance(value, dict):
        return list(value.keys())
    if isinstance(value, list):
        return list(range(len(value)))
    raise KvOperationError(KvError.NOT_TRAVERSABLE, f"Value at '{_display_path(path)}' does not have child keys")

def kv_merge(data: dict, overwrite: bool = True) -> bool:
    if not isinstance(data, dict):
        return False
    with _atomic_transaction() as conn:
        if overwrite:
            _replace_store(conn, data)
        else:
            current = _load_store(conn)

            def deep_merge(target, incoming):
                for key, value in incoming.items():
                    if isinstance(value, dict) and isinstance(target.get(key), dict):
                        deep_merge(target[key], value)
                    else:
                        target[key] = value
                return target

            _replace_store(conn, deep_merge(current, data))
    return True

class KvFlag(Enum):
    UPDATE = auto()
    STATS = auto()

    # Helper to convert flag to string
    def __str__(self):
        return self.name.lower()

class KvError(Enum):
    TYPE_MISMATCH = auto()
    NOT_FOUND = auto()
    NOT_TRAVERSABLE = auto()
    INVALID_INDEX = auto()
    INVALID_KEY = auto()
    KEY_EXISTS = auto()
    UNKNOWN = auto()

    def __str__(self):
        return self.name.lower().replace("_", " ")

    @property
    def message(self) -> str:
        messages = {
            KvError.TYPE_MISMATCH: "Value did not match the expected type",
            KvError.NOT_FOUND: "The specified path does not exist",
            KvError.NOT_TRAVERSABLE: "The path exists but is not traversable (e.g., intermediate node is not a container)",
            KvError.INVALID_INDEX: "The list index is out of bounds",
            KvError.INVALID_KEY: "The key is invalid for the container type",
            KvError.KEY_EXISTS: "The key already exists and cannot be modified as requested",
            KvError.UNKNOWN: "An unknown error occurred"
        }
        return messages.get(self, "An error occurred")

    def is_traversal_error(self) -> bool:
        return self in (KvError.NOT_TRAVERSABLE, KvError.INVALID_INDEX, KvError.INVALID_KEY)

    def is_not_found(self) -> bool:
        return self == KvError.NOT_FOUND

class KvOperationError(Exception):
    def __init__(self, error: KvError, message: str = ""):
        self.error = error
        self.message = message or error.message
        super().__init__(self.message)

class KvStats:
    def __init__(self, obj):
        original = _load_store()
        self._diff =  DeepDiff(original, obj, verbose_level=2)
        self.added = len(self._diff.get("dictionary_item_added", {}))
        self.removed = len(self._diff.get("dictionary_item_removed", {}))
        self.changed = len(self._diff.get("values_changed", {}))
        self.cast = len(self._diff.get("type_changes", {}))

    def diff(self):
        return self._diff

    def __str__(self):
        def path_to_dot(path):
            # Convert DeepDiff path like "root['a']['b']['c']" to "a.b.c"
            path = re.sub(r"root\[", "", path)
            path = re.sub(r"\]\[", ".", path)
            path = re.sub(r"['\"]", "", path)
            path = path.replace("]", "")
            return path
        
        lines = []
        if self.cast > 0:
            lines.append("\x02\x1f\x0304type changes:\x03\x1f\x02")  # Bold, underline, red
            for path, info in self._diff.get("type_changes", {}).items():
                dot_path = path_to_dot(path)
                old_type = info['old_type'].__name__
                new_type = info['new_type'].__name__
                lines.append(f"- {dot_path}: {old_type} -> {new_type}")
        
        if self.added > 0:
            lines.append("\x02\x1f\x0303added:\x03\x1f\x02")  # Bold, underline, green
            for path, value in self._diff.get("dictionary_item_added", {}).items():
                dot_path = path_to_dot(path)
                lines.append(f"- {dot_path}: {value}")
        
        if self.changed > 0:
            lines.append("\x02\x1f\x0308updated:\x03\x1f\x02")  # Bold, underline, yellow
            for path, info in self._diff.get("values_changed", {}).items():
                dot_path = path_to_dot(path)
                old_value = info['old_value']
                new_value = info['new_value']
                lines.append(f"- {dot_path}: {old_value} -> {new_value}")
        
        if self.removed > 0:
            lines.append("\x02\x1f\x0302deleted:\x03\x1f\x02")  # Bold, underline, blue
            for path in self._diff.get("dictionary_item_removed", {}):
                dot_path = path_to_dot(path)
                lines.append(f"- {dot_path}")
        
        return "\n".join(lines)

class KvResult():
    def __init__(self, value, success: bool = True, include_stats: bool = False, errors: list[KvError] | None = None, exception: Exception | None = None, is_default: bool = False):
        self._value = value
        self._success = success
        self._include_stats = include_stats
        self._stats: Optional[KvStats] = None
        self._internal_errors = errors or []
        self._exception = exception
        self._is_default = is_default

    def __bool__(self):
        return self._success

    @property
    def success(self) -> bool:
        return self._success

    @property
    def failed(self) -> bool:
        return not self._success

    @property
    def errors(self) -> list[KvError]:
        return self._internal_errors

    def stats(self):
        if not self._include_stats or not isinstance(self._value, dict):
            return None
        if self._stats is None:
            self._stats = KvStats(self._value)
        return self._stats

    def json(self):
        return self._value


    @overload
    def expect(self) -> Any: ...
    @overload
    def expect(self, _type: Type[T]) -> T: ...

    def expect(self, _type: Type[T] | None = None):
        if self._is_default:
            if _type is not None and not isinstance(self._value, _type):
                raise TypeError(f"Default value of type {type(self._value).__name__} does not match expected type {_type.__name__}")
            return cast(T, self._value)

        if not self._success and self._exception:
            raise self._exception

        if _type is None:
            return self._value

        if not isinstance(self._value, _type):
            if KvError.TYPE_MISMATCH not in self._internal_errors:
                self._internal_errors.append(KvError.TYPE_MISMATCH)
            self._success = False
            raise TypeError(f"Value is not of expected type {_type.__name__}")
        return cast(T, self._value)

    def unwrap(self) -> Any|None:
        if self._is_default:
            return self._value
        if not self._success and self._exception:
            raise self._exception
        return self._value

    def to_dict(self):
        return self._value if isinstance(self._value, dict) else {"result": self._value}

    def __iter__(self):
        if isinstance(self._value, list):
            return iter(self._value)
        return iter([self._value])

    def __str__(self, **kwargs):
        return render_json_tree(self._value, irc=True, **kwargs)

class KvContext:
    def __init__(self, prefix: Optional[str] = None):
        self._prefix = prefix
        self._flags: dict[KvFlag, bool] = {flag: False for flag in KvFlag}

    def _get_full_path(self, path: PathLike) -> PathLike:
        effective_parts = [] if path == "." else _path_parts(path)
        if self._prefix:
            return _path_parts(self._prefix) + effective_parts
        if isinstance(path, (list, tuple)):
            return effective_parts
        return "" if path == "." else path

    def flags(self, *flags):
        for candidate in flags:
            resolved = self._resolve_flag(candidate)
            if resolved:
                self._flags[resolved] = True
        return self

    def _resolve_flag(self, candidate) -> Optional[KvFlag]:
        if isinstance(candidate, KvFlag):
            return candidate
        if isinstance(candidate, str):
            try:
                return KvFlag[candidate.upper()]
            except PathError:
                return None
        return None

    def _flag_enabled(self, flag: KvFlag) -> bool:
        return self._flags.get(flag, False)

    def query(self, query: str, default=_sentinel, expect=None):
        include_stats = self._flag_enabled(KvFlag.STATS)
        kwargs = {}
        if self._flag_enabled(KvFlag.UPDATE):
            kwargs["update"] = True
        try:
            _result = kv_query(
                query,
                default=default,
                expect=expect,
                **kwargs
            )
            return KvResult(_result, include_stats=include_stats)
        except Exception as e:
            errs = [e.error] if isinstance(e, KvOperationError) else [KvError.UNKNOWN]
            return KvResult(None, success=False, include_stats=include_stats, errors=errs, exception=e)

    def get(self, path: PathLike, *, default: Optional[T] = _sentinel) -> KvResult:
        include_stats = self._flag_enabled(KvFlag.STATS)
        try:
            val = kv_get(self._get_full_path(path), default=_sentinel)
            return KvResult(val, include_stats=include_stats)
        except Exception as e:
            errs = [e.error] if isinstance(e, KvOperationError) else [KvError.UNKNOWN]
            if default is not _sentinel:
                return KvResult(default, success=False, include_stats=include_stats, errors=errs, exception=e, is_default=True)
            return KvResult(None, success=False, include_stats=include_stats, errors=errs, exception=e)

    def set(self, path: PathLike, value, allow_type_override: bool = False) -> KvResult:
        try:
            success = kv_set(self._get_full_path(path), value, allow_type_override)
            return KvResult(None, success=success)
        except Exception as e:
            errs = [e.error] if isinstance(e, KvOperationError) else [KvError.UNKNOWN]
            return KvResult(None, success=False, errors=errs, exception=e)

    def delete(self, path: PathLike):
        try:
            success = kv_delete(self._get_full_path(path))
            return KvResult(None, success=success)
        except Exception as e:
            errs = [e.error] if isinstance(e, KvOperationError) else [KvError.UNKNOWN]
            return KvResult(None, success=False, errors=errs, exception=e)

    def append(self, path: PathLike, value, maxlen: Optional[int] = None):
        try:
            success = kv_append(self._get_full_path(path), value, maxlen=maxlen)
            return KvResult(None, success=success)
        except Exception as e:
            errs = [e.error] if isinstance(e, KvOperationError) else [KvError.UNKNOWN]
            return KvResult(None, success=False, errors=errs, exception=e)

    def keys(self, path: PathLike = "."):
        try:
            keys = kv_keys(self._get_full_path(path))
            return KvResult(keys)
        except Exception as e:
            errs = [e.error] if isinstance(e, KvOperationError) else [KvError.UNKNOWN]
            return KvResult(None, success=False, errors=errs, exception=e)

    def merge(self, data: dict, overwrite: bool = True):
        try:
            success = kv_merge(data, overwrite)
            return KvResult(None, success=success)
        except Exception as e:
            return KvResult(None, success=False, exception=e)


# @overload
# def kv_query(query: str) -> Any: ...
# @overload
# def kv_query(query: str, *, default: None) -> Any: ...
# @overload
# def kv_query(query: str, *, default: Any[T], update: Literal[True] = True) -> Any: ...
# def kv_query(
#     query: str,
#     *,
#     default: Optional[T] = _sentinel,
#     **kwargs
# ) -> T:
#     original = _load_store()
#     results = jq.compile(query).input(original).all()

#     if results is None:
#         if default == _sentinel:
#             raise ValueError("Query returned no results and no default value specified")
#         return cast(T, default)

#     if (len(results) == 1
#      and isinstance(results[0], dict)
#      and (default == _sentinel or isinstance(default, dict))):
#         value = results[0]
#         if kwargs.get("update", False):
#             logger.info("Missing update flag; not applying changes")
#             return value

#         _save_store(value)
#         logger.info(f"KV store was updated via query: {query}")
#         return value
#     else:
#         value = results  # Return list if multiple or not a single dict

#     # check if the return value type is the same as the default type
#     if default != _sentinel and not isinstance(value, type(default)):


#     return cast(T, value)

def kv_query(
    query: str,
    *,
    default: Optional[T] = _sentinel,
    **kwargs
) -> Any:
    try:
        original = _load_store()
        results = jq.compile(query).input(original).all()

        if not results:
            if default == _sentinel:
                raise KvOperationError(KvError.NOT_FOUND, "Query returned no results")
            return default

        if not isinstance(results, list):
            return results

        if len(results) > 1:
            return results

        value = results[0]
        if isinstance(value, dict) and kwargs.get("update", False):
            _save_store(value)
            logger.info(f"KV store was updated via query: {query}")

        return value
    except KvOperationError:
        raise
    except Exception as e:
        raise KvOperationError(KvError.UNKNOWN, str(e))
