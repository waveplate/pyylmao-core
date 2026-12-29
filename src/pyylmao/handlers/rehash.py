import re
import logging
from pyylmao.config import load_config
from pyylmao.routing import _get_rate_limiter

logger = logging.getLogger(__name__)

metadata = {
    "pattern": r"!rehash$",
    "description": "Reload main configuration",
    "usage": "!rehash"
}

async def handle(args, connection, channel, nickname, username, hostname):
    global _RATE_LIMITS
    try:
        _CONFIG = load_config(force=True)
        rate_limiter = _get_rate_limiter()
        if rate_limiter:
            rate_limiter.reset_limits()
            
        logger.info(f"Configuration reloaded successfully")
        return f"\x0303Configuration reloaded successfully"
    except Exception as e:
        logger.error(f"Error reloading configuration: {e}")
        return f"\x0304Error reloading configuration: {e}"
