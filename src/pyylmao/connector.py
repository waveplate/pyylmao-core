from typing import Callable, Any, Optional

_connection_provider: Callable[[], Optional[Any]] = lambda: None

def _register_connection_provider(conn_provider: Callable[[], Optional[Any]]):
    """Register a callable that provides the current IrcConnection."""
    global _connection_provider
    _connection_provider = conn_provider

def _get_connection():
    """Get the current IrcConnection from the registered provider."""
    try:
        return _connection_provider()
    except Exception:
        return None

class LazyConnection:
    """
    A proxy that forwards attribute access and calls to the current
    IRC connection returned by _get_connection().
    """

    def __getattr__(self, name: str) -> Any:
        conn = _get_connection()
        if conn is None:
            raise RuntimeError(f"No active connection available; attempted to access '{name}'")

        attr = getattr(conn, name)

        # If the attribute is callable (methods), wrap it so the connection is re-fetched each time.
        if callable(attr):
            def wrapper(*args, **kwargs):
                fresh_conn = _get_connection()
                if fresh_conn is None:
                    raise RuntimeError(f"No active connection available during call to '{name}'")
                result = getattr(fresh_conn, name)(*args, **kwargs)
                if name == 'privmsg':
                    try:
                        from pyylmao.config import get_config
                        config = get_config()
                        cooldown = config.get("cooldown_ms", 0)
                        if cooldown > 0:
                            import asyncio
                            import time
                            try:
                                running = asyncio.get_running_loop()
                            except RuntimeError:
                                running = None
                            # The IRC loop also drains the outbox. Sleeping on
                            # it would prevent receiving PING and query replies.
                            owner_loop = getattr(getattr(fresh_conn, 'owner', None), 'loop', None)
                            if running is None or running is not owner_loop:
                                time.sleep(cooldown / 1000.0)
                    except Exception:
                        pass
                return result
            return wrapper

        return attr

connection = LazyConnection()
