import json

__all__ = [
    "_coerce_input_value",
    "_split_path",
    "_descendant_leaf_paths",
    "ensure_parent_for_set",
]


def coerce_value(val, types):
    """Coerce a value to one of the specified types, if possible.

    - `types` is a list/tuple of types to try, in order.
    - If `val` is already an instance of one of the types, it is returned as-is.
    - If `val` is a string, attempts to coerce it to each type in order.
    - Supports dict, list, float, int, bool, str.
    - If coercion fails for all types, returns the original value.
    """

    if isinstance(val, str):
        s = val.strip()
        for t in types:
            try:
                if t is dict:
                    return json.loads(s)
                elif t is list:
                    return json.loads(s)
                elif t is float:
                    if not s.isnumeric():
                        return float(s)
                elif t is int:
                    return int(s)
                elif t is bool:
                    tf_map = {"true": True, "false": False}
                    _bool_val = tf_map.get(s.lower(), None)
                    if _bool_val is not None:
                        return _bool_val
                elif t is str:
                    return str(s)
            except Exception:
                pass

    return val

def _coerce_input_value(val):
    """Best-effort coercion of string inputs into JSON-like Python values.

    - Tries json.loads, then numeric conversions, otherwise returns the value as-is
      (or a string representation if it is not JSON-serializable).
    """
    if isinstance(val, str):
        s = val.strip()
        try:
            return json.loads(s)
        except Exception:
            pass
        try:
            return float(s)
        except Exception:
            pass
        try:
            return int(s, 10)
        except Exception:
            pass
        return val

    if isinstance(val, (dict, list, bool, int, float)) or val is None:
        return val

    try:
        json.dumps(val)
        return val
    except Exception:
        try:
            return str(val)
        except Exception:
            return ""


def _split_path(path: str):
    if path is None:
        return []
    path = str(path).strip()
    if not path:
        return []
    return [seg for seg in path.split('.') if seg]


def _descendant_leaf_paths(node, prefix=None):
    if prefix is None:
        prefix = []
    results = []
    if isinstance(node, dict):
        for k in sorted(node.keys()):
            sub = node[k]
            sub_paths = _descendant_leaf_paths(sub, prefix + [k])
            for sp in sub_paths:
                if sp == "":
                    results.append(".".join([k]))
                else:
                    results.append(".".join([k, sp]))
    else:
        results.append("")
    return results


def ensure_parent_for_set(root: dict, parts, allow_type_override: bool = False):
    """Ensure that all intermediate path components exist as dicts.

    - Creates missing intermediate dicts.
    - If an existing intermediate component is present but is not a dict,
      raises ValueError describing the conflict (to avoid clobbering types).

    Returns a tuple (parent_dict, leaf_key).
    """
    if not isinstance(root, dict):
        raise ValueError("Root of the store must be an object/dict")

    if not parts:
        raise ValueError("Path must not be empty")

    cur = root
    for p in parts[:-1]:
        if p in cur:
            if not isinstance(cur[p], dict):
                if allow_type_override:
                    cur[p] = {}
                else:
                    joined = ".".join(parts)
                    actual = type(cur[p]).__name__
                    raise ValueError(
                        f"Cannot set '{joined}': path element '{p}' exists with type {actual}, "
                        f"expected object/dict to traverse"
                    )
        else:
            cur[p] = {}
        cur = cur[p]

    return cur, parts[-1]
