import os
import jq
import json
import tempfile
from ..common import (
    _coerce_input_value,
    _split_path,
    _descendant_leaf_paths,
    ensure_parent_for_set,
)

_exports = [
    "kv_get",
    "kv_set",
    "kv_merge",
    "kv_append",
    "kv_delete",
    "kv_query",
    "kv_backend_info"
]


def kv_backend_info():
    return {
        "name": "file",
        "version": "0.0.0"
    }

def _db_path():
    """Return path to the JSON key-value store from KVSTORE_FILE env var.

    The environment variable KVSTORE_FILE must be set to the absolute or
    relative path of the JSON file. If it is not set, a default file in the
    user's home directory is used.
    The parent directory of the file will be created if it does not exist.
    """
    home = os.path.abspath(
        os.path.expanduser(os.environ.get("PYYLMAO_HOME", os.getcwd()))
    )
    path = os.environ.get('KVSTORE_FILE')
    if not path:
        data_dir = os.environ.get("PYYLMAO_DATA_DIR", home)
        if not os.path.isabs(data_dir):
            data_dir = os.path.join(home, data_dir)
        path = os.path.join(data_dir, 'kvstore.json')
    elif not os.path.isabs(path):
        path = os.path.join(home, path)
    path = os.path.abspath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


def _load_store() -> dict:
    """Load the full key-value store from the JSON file.

    Returns a Python dict. If the file does not exist or is corrupt, an empty
    dict is returned.
    """
    path = _db_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
        raise Exception(f"Parsing DB file ({_db_path()}) produces {type(data).__name__} instead of dict")
    except Exception:
        raise


def _save_store(data: dict) -> None:
    """Persist the full key-value store to the JSON file atomically."""
    path = _db_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_fd, tmp_path = tempfile.mkstemp(prefix='.kvtmp.', dir=os.path.dirname(path))
    try:
        with os.fdopen(tmp_fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp_path, path)
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass



def kv_get(key: str, default=None):
    data = _load_store()
    parts = _split_path(key)
    cur = data
    for p in parts:
        if isinstance(cur, dict) and p in cur:
            cur = cur[p]
        else:
            return default
    try:
        if isinstance(cur, (dict, list)):
            return cur
        if isinstance(cur, (bool, int, float)) or cur is None:
            return cur
        if isinstance(cur, str):
            return cur
        return str(cur)
    except Exception:
        return default


def kv_set(key: str, value, allow_type_override: bool = False) -> bool:
    data = _load_store()
    parts = _split_path(key)
    if not parts:
        raise ValueError("Key path must not be empty")

    # Ensure intermediate components are dicts or missing; raise if a conflict
    parent, leaf = ensure_parent_for_set(data, parts, allow_type_override=allow_type_override)

    parent[leaf] = _coerce_input_value(value)
    _save_store(data)
    return True


def kv_merge(data: dict, overwrite: bool = True) -> bool:
    try:
        if not isinstance(data, dict):
            return False
        if overwrite:
            _save_store(data)
        else:
            current = _load_store()
            if not isinstance(current, dict):
                current = {}

            def deep_merge(a, b):
                for k, v in b.items():
                    if isinstance(v, dict) and isinstance(a.get(k), dict):
                        deep_merge(a[k], v)
                    else:
                        a[k] = v
                return a

            merged = deep_merge(current, data)
            _save_store(merged)
        return True
    except Exception:
        return False


def kv_append(key: str, value) -> bool:
    try:
        data = _load_store()
        parts = _split_path(key)
        if not parts:
            return False
        cur = data
        for p in parts[:-1]:
            if p not in cur or not isinstance(cur[p], dict):
                cur[p] = {}
            cur = cur[p]

        parsed = _coerce_input_value(value)
        if isinstance(value, str) and isinstance(parsed, str):
            s = value.strip()
            if (s.startswith('{') and s.endswith('}')) or (s.startswith('[') and s.endswith(']')):
                try:
                    import ast
                    parsed = ast.literal_eval(s)
                except Exception:
                    pass

        leaf_key = parts[-1]
        if leaf_key not in cur:
            cur[leaf_key] = parsed if isinstance(parsed, list) else [parsed]
        else:
            existing = cur[leaf_key]
            if isinstance(existing, list):
                if isinstance(parsed, list):
                    existing.extend(parsed)
                else:
                    existing.append(parsed)
            else:
                cur[leaf_key] = [existing] + (parsed if isinstance(parsed, list) else [parsed])

        _save_store(data)
        return True
    except Exception:
        return False


def kv_delete(key: str) -> bool:
    try:
        data = _load_store()
        parts = _split_path(key)
        if not parts:
            return False

        cur = data
        stack = []
        for p in parts[:-1]:
            if isinstance(cur, dict) and p in cur:
                stack.append((cur, p))
                cur = cur[p]
            else:
                return False

        last = parts[-1]
        if not (isinstance(cur, dict) and last in cur):
            return False

        del cur[last]

        for parent, name in reversed(stack):
            child = parent.get(name)
            if isinstance(child, dict) and not child:
                del parent[name]
            else:
                break

        _save_store(data)
        return True
    except Exception:
        return False


def kv_query(query: str, default=None):
    if not isinstance(query, str) or not query.strip():
        return default

    original = _load_store()

    try:
        segments = [seg.strip() for seg in query.split('|')]
        if segments and segments[-1] == 'leaf_paths':
            path_expr = '|'.join(segments[:-1]) if len(segments) > 1 else '.'
            items = jq.compile(path_expr).input(original).all()
            acc = []
            for item in items:
                if isinstance(item, dict):
                    acc.extend(_descendant_leaf_paths(item))
            if not acc:
                return default
            return acc if len(acc) > 1 else acc

        results = jq.compile(query).input(original).all()
        if not results:
            return default

        single = (len(results) == 1)
        if single and isinstance(results[0], (dict, list)):
            candidate = results[0]
            if candidate != original:
                try:
                    _save_store(candidate)
                except Exception as e:
                    raise Exception(e)
                return candidate
            return candidate

        return results[0] if single else results

    except Exception as e:
        raise Exception(e)
        return default
