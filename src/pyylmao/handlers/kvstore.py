import os
import json
import time
import re
import logging
import traceback
from pyylmao.kv.backends.sqlite import KvContext, KvResult, KvFlag, KvStats, KvError
from pyylmao.utils import _get_connection

def mask_kv_value(path_or_query, val):
    tokens = re.split(r'[^a-zA-Z0-9_]', str(path_or_query))
    if any(t.startswith('__') for t in tokens):
        if isinstance(val, dict):
            count = len(val)
            suffix = "keys"
        elif isinstance(val, list):
            count = len(val)
            suffix = "items"
        elif isinstance(val, str):
            count = len(val)
            suffix = "chars"
        else:
            count = 1
            suffix = "entry"
        if suffix == "entry" or suffix == "entries":
            suffix = "entry" if count == 1 else "entries"
        return f"[hidden, {count} {suffix} omitted]"

    def recurse(v):
        if isinstance(v, dict):
            new_v = {}
            for k, member in v.items():
                if isinstance(k, str) and k.startswith("__"):
                    if isinstance(member, dict):
                        count = len(member)
                        suffix = "keys"
                    elif isinstance(member, list):
                        count = len(member)
                        suffix = "items"
                    elif isinstance(member, str):
                        count = len(member)
                        suffix = "chars"
                    else:
                        count = 1
                        suffix = "entry"
                    if suffix == "entry" or suffix == "entries":
                        suffix = "entry" if count == 1 else "entries"
                    new_v[k] = f"[hidden, {count} {suffix} omitted]"
                else:
                    new_v[k] = recurse(member)
            return new_v
        elif isinstance(v, list):
            return [recurse(item) for item in v]
        return v

    return recurse(val)

metadata = {
    "pattern": r'^!kv ([a-z0-9]+)(?: ([^ ]+))?(?: (.*))?$',
    "description": "Query and manipulate the key-value store",
    "usage": "!kv <get|raw|set|append|del|query|merge|info> [path] [value] [+flags]"
}

async def handle(args, connection, channel, nickname, username, hostname):
    logger = logging.getLogger(__name__)

    op = args[0].lower()

    def msg_print(*args):
        text = " ".join(str(a) for a in args)
        conn = _get_connection()
        if conn:
            for line in text.split("\n"):
                conn.privmsg(channel, line)

    def coerce_value(val):
        s = str(val).strip()
        if not s: return s
        lower = s.lower()
        if lower == "true": return True
        if lower == "false": return False
        if lower == "null": return None

        # Try to parse as JSON if it looks like a container
        if (s.startswith('{') and s.endswith('}')) or (s.startswith('[') and s.endswith(']')):
            try:
                return json.loads(s)
            except Exception:
                pass

        # Try int/float
        try:
            if '.' in s:
                return float(s)
            return int(s)
        except ValueError:
            return s

    def parse_flags(text):
        flags = set()
        tokens = []
        for part in text.split():
            if part.startswith('+'):
                flags.add(part[1:].lower())
            else:
                tokens.append(part)
        return flags, " ".join(tokens)

    # Combine all trailing args to extract flags from anywhere
    all_args_text = " ".join(filter(None, [args[1], args[2]]))
    flags, remaining_text = parse_flags(all_args_text)

    # First remaining token is the path, everything else is the value/query
    parts = remaining_text.split(None, 1)
    path = parts[0] if parts else "."
    value_str = parts[1] if len(parts) > 1 else ""
    value = coerce_value(value_str)

    store = KvContext()
    if "stats" in flags:
        store.flags(KvFlag.STATS)
    if "update" in flags:
        store.flags(KvFlag.UPDATE)

    query_path = path
    try:
        t0 = time.perf_counter()
        result = None

        if op == "info":
            from pyylmao.kv.backends.sqlite import kv_backend_info, _db_path
            info = kv_backend_info()
            msg_print(f"Backend: {info['name']} v{info['version']}")
            msg_print(f"Database: {_db_path()}")
            return


        if op == "keys":
            result = store.keys(path)

        elif op == "get" or op == "raw":
            result = store.get(path)

        elif op == "set":
            override = "override" in flags or "force" in flags
            result = store.set(path, value, allow_type_override=override)
            if result.success:
                msg_print(f"\x0303Set\x03 \x02{path}\x02 to:")
                result = store.get(path)

        elif op == "append":
            result = store.append(path, value)
            if result.success:
                msg_print(f"\x0303Appended\x03 to \x02{path}\x02. New value:")
                result = store.get(path)

        elif op == "del" or op == "rm":
            result = store.delete(path)
            if result.success:
                msg_print(f"\x0302Deleted\x03 \x02{path}\x02")

        elif op == "query":
            # For query, path + rest is the jq query
            full_query = path
            if value_str:
                full_query += " " + value_str
            query_path = full_query
            result = store.query(full_query)

        elif op == "merge":
            if not isinstance(value, dict):
                msg_print("\x0304Error:\x03 merge requires a JSON object")
                return
            result = store.merge(value, overwrite="override" in flags)
            if result.success:
                msg_print("\x0303Merged\x03 data into store")

        else:
            msg_print(f"Unknown operation: {op}")
            return

        if result:
            if result.success:
                if op not in ("del", "merge"):
                    result._value = mask_kv_value(query_path, result._value)

                if op == "raw":
                    data = result.expect()
                    msg_print(json.dumps(data))


                # Print the result value
                elif op not in ("del", "merge"):
                    msg_print(str(result))

                # Print stats if requested
                if "stats" in flags:
                    stats = result.stats()
                    if stats and str(stats).strip():
                        msg_print("\x02Stats:\x02")
                        msg_print(str(stats))
            else:
                # Handle failure using KvError
                if result.errors:
                    for err in result.errors:
                        msg_print(f"\x0304Error:\x03 {err} - {err.message}")
                else:
                    msg_print("\x0304Operation failed\x03")

        if "time" in flags:
            dt = (time.perf_counter() - t0) * 1000
            msg_print(f"(took {dt:.1f}ms)")

    except Exception as e:
        logger.error(f"KV Error: {e}", exc_info=True)
        msg_print(f"\x0304Error:\x03 {str(e)}")
