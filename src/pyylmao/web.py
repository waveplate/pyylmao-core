import os
import json
import logging
import ipaddress
from typing import Optional, Any
from fastapi import FastAPI, Query, HTTPException, Body, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.middleware.cors import CORSMiddleware
from pyylmao.kv.backends.sqlite import _load_store, _split_path, kv_set, kv_delete

logger = logging.getLogger("pyylmao.web")

app = FastAPI(title="PyyLmao KV Explorer")

# Enable CORS for local dev
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

def _load_whitelist():
    entries = [
        # Loopbacks
        ipaddress.ip_address("127.0.0.1"),
        ipaddress.ip_address("::1"),
        # Private networks for docker/internal communication
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("172.16.0.0/12"),
        ipaddress.ip_network("192.168.0.0/16"),
        ipaddress.ip_network("fd00::/8"),
    ]
    extra = os.environ.get("PYYLMAO_WEB_ALLOWLIST", "")
    for raw in extra.split(","):
        item = raw.strip()
        if not item:
            continue
        try:
            entries.append(ipaddress.ip_network(item, strict=False) if "/" in item else ipaddress.ip_address(item))
        except ValueError:
            logger.warning("Ignoring invalid PYYLMAO_WEB_ALLOWLIST entry: %s", item)
    return entries

WHITELIST = _load_whitelist()

def is_ip_whitelisted(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    
    for item in WHITELIST:
        if isinstance(item, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
            if ip == item:
                return True
        elif isinstance(item, (ipaddress.IPv4Network, ipaddress.IPv6Network)):
            if ip in item:
                return True
    return False

@app.middleware("http")
async def ip_whitelist_middleware(request: Request, call_next):
    client_host = request.client.host if request.client else None
    if not client_host or not is_ip_whitelisted(client_host):
        logger.warning(f"Blocked request from non-whitelisted IP: {client_host}")
        return PlainTextResponse("Forbidden: IP not whitelisted", status_code=403)
    return await call_next(request)


def get_preview(val) -> str:
    if val is None:
        return 'null'
    if isinstance(val, bool):
        return 'true' if val else 'false'
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, str):
        if len(val) > 80:
            return val[:77] + '...'
        return val
    if isinstance(val, dict):
        return f"{{...}} ({len(val)} keys)"
    if isinstance(val, list):
        return f"[...] ({len(val)} items)"
    return str(val)

def resolve_path(store: dict, path_str: str) -> Any:
    parts = _split_path(path_str)
    cur = store
    for p in parts:
        if isinstance(cur, dict):
            if p in cur:
                cur = cur[p]
            else:
                raise KeyError(f"Key '{p}' not found")
        elif isinstance(cur, list):
            try:
                idx = int(p)
                cur = cur[idx]
            except (ValueError, IndexError):
                raise KeyError(f"Index '{p}' out of bounds or invalid")
        else:
            raise KeyError("Cannot traverse primitive value")
    return cur

def sanitize_floats(val: Any) -> Any:
    import math
    if isinstance(val, dict):
        return {k: sanitize_floats(v) for k, v in val.items()}
    elif isinstance(val, list):
        return [sanitize_floats(v) for v in val]
    elif isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            return None
    return val

@app.get("/api/kv")
def get_kv(
    path: str = Query("", description="Dot-separated path to the key"),
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=1000)
):
    try:
        store = _load_store()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database error: {str(e)}")

    try:
        val = resolve_path(store, path)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))

    val = sanitize_floats(val)

    val_type = type(val).__name__
    response = {
        "path": path,
        "type": val_type,
        "size": len(val) if isinstance(val, (dict, list, str, bytes)) else None,
    }

    if isinstance(val, dict):
        keys = sorted(list(val.keys()))
        children = []
        for k in keys:
            child_val = val[k]
            children.append({
                "key": k,
                "type": type(child_val).__name__,
                "size": len(child_val) if isinstance(child_val, (dict, list, str, bytes)) else None,
                "preview": get_preview(child_val)
            })
        response["children"] = children
    elif isinstance(val, list):
        total_items = len(val)
        response["total_items"] = total_items
        children = []
        paginated_val = val[offset:offset+limit]
        for i, child_val in enumerate(paginated_val):
            children.append({
                "index": offset + i,
                "type": type(child_val).__name__,
                "size": len(child_val) if isinstance(child_val, (dict, list, str, bytes)) else None,
                "preview": get_preview(child_val)
            })
        response["children"] = children
        response["offset"] = offset
        response["limit"] = limit
    else:
        response["value"] = val

    return response

ALLOW_WRITE = os.environ.get("KVSTORE_WEB_WRITE", "1") == "1"

@app.get("/api/kv/raw")
def get_kv_raw(path: str = Query("", description="Dot-separated path to the key")):
    try:
        store = _load_store()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database error: {str(e)}")

    try:
        val = resolve_path(store, path)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))

    val = sanitize_floats(val)
    return JSONResponse(content={"path": path, "value": val})

@app.put("/api/kv")
def put_kv(
    path: str = Query("", description="Dot-separated path to the key"),
    value: Any = Body(..., description="JSON value to write")
):
    if not ALLOW_WRITE:
        raise HTTPException(status_code=403, detail="Write operations are disabled (Read-Only mode)")
    try:
        kv_set(path, value, allow_type_override=True)
        return {"status": "ok", "message": f"Successfully updated path: {path}"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/api/kv")
def delete_kv(
    path: str = Query("", description="Dot-separated path to the key")
):
    if not ALLOW_WRITE:
        raise HTTPException(status_code=403, detail="Write operations are disabled (Read-Only mode)")
    try:
        kv_delete(path)
        return {"status": "ok", "message": f"Successfully deleted path: {path}"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/", response_class=HTMLResponse)
def get_index():
    import os
    static_dir = os.path.dirname(os.path.abspath(__file__))
    html_path = os.path.join(static_dir, "static", "index.html")
    with open(html_path, "r", encoding="utf-8") as f:
        content = f.read()
    return HTMLResponse(content=content.replace("{allow_write}", "true" if ALLOW_WRITE else "false"))


# ─── Server Lifecycle ────────────────────────────────────────────────────────

import threading
import uvicorn

_server: uvicorn.Server | None = None
_thread: threading.Thread | None = None

def start(host: str = "0.0.0.0", port: int | None = None) -> bool:
    global _server, _thread
    if port is None:
        port = int(os.environ.get("PYYLMAO_WEB_PORT", "8080"))
    if _server is not None and _thread is not None and _thread.is_alive():
        logger.warning("Web server is already running")
        return False
    config = uvicorn.Config(app, host=host, port=port, log_level="warning")
    _server = uvicorn.Server(config)
    _thread = threading.Thread(target=_server.run, daemon=True, name="web-server")
    _thread.start()
    logger.info(f"Web server started on {host}:{port}")
    return True

def stop() -> bool:
    global _server, _thread
    if _server is None:
        return False
    _server.should_exit = True
    if _thread is not None:
        _thread.join(timeout=5)
    _server = None
    _thread = None
    logger.info("Web server stopped")
    return True

def is_running() -> bool:
    return _server is not None and _thread is not None and _thread.is_alive()

